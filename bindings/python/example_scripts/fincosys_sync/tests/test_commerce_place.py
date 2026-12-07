"""Tests for commerce_place.py.

The point of this script is that it refuses more than it does. Most of what
follows tests a refusal, because every one of them is a question about the
evidence that a placement would otherwise answer silently: a document that
does not book, a repository two sources name differently, a path the
destination's own contract does not allow.
"""

import importlib.util
import json
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(
        "fincosys_{}".format(name), _HERE.parent / "{}.py".format(name)
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


place = _load("commerce_place")


ENTITY_YAML = """\
schema_version: "1.0"
entity:
  legal_name: "Regima Zone Ltd"
  repository_slug: "{slug}"
  organization: "fincosys"

shopify:
  enabled: true
  canonical_paths:
    root: "accounting/shopify"
    raw_json: "accounting/shopify/raw-json"
    csv: "accounting/shopify/csv"
    reports: "accounting/shopify/reports"

canonical_paths:
  integration_manifests: "integrations/manifests"
  integration_sync_logs: "integrations/sync-logs"

integration_contract:
  path_policy: "Pipelines must write only to canonical paths declared in this file."
"""


def _document(record_total="120.00", subtotal="100.00", tax="20.00",
              repository="fincosys/entity-rzl", code="RZL", records=None):
    if records is None:
        records = [{
            "record_id": "SHOPIFY_{}_ORDER_1001".format(code),
            "record_type": "sales_order",
            "document_number": "#1001",
            "issued_at": "2026-12-01T10:00:00Z",
            "currency": "GBP",
            "counterparty": {"name": "A Customer"},
            "amounts": {
                "subtotal": subtotal,
                "shipping": "0.00",
                "tax": tax,
                "total": record_total,
            },
            "tax_basis": "exclusive",
        }]
    return {
        "schema": "fincosys-commerce-sync/v1",
        "source": "shopify",
        "generated_at": "2026-12-07T00:00:00Z",
        "entity": {
            "code": code,
            "legal_name": "Regima Zone Ltd",
            "repository": repository,
        },
        "provider": {"name": "shopify"},
        "window": {
            "from": "2026-11-30",
            "to": "2026-12-07",
            "basis": "created_at",
            "complete": True,
        },
        "records": records,
        "record_count": len(records),
    }


def _corpus(tmp_path, slug="entity-rzl", master_code="RZL",
            master_repo="entity-rzl", with_entity_yaml=True):
    """A repos-root holding one entity checkout and fincosys master data."""
    root = tmp_path / "repos"
    repo = root / "entity-rzl"
    (repo / "accounting" / "shopify" / "raw-json").mkdir(parents=True)
    if with_entity_yaml:
        (repo / "entity.yaml").write_text(
            ENTITY_YAML.format(slug=slug), encoding="utf-8"
        )
    core = root / "fincosys-core" / "data"
    core.mkdir(parents=True)
    (core / "MASTER_ENTITIES.json").write_text(
        json.dumps({"entities": [{
            "code": master_code,
            "legal_name": "Regima Zone Ltd",
            "canonical_repo": master_repo,
        }]}),
        encoding="utf-8",
    )
    return root, repo


def _write_document(tmp_path, document, name="2026-12-07_orders.json"):
    path = tmp_path / name
    path.write_bytes(place.document_bytes(document))
    return path


# -- it places ---------------------------------------------------------------


def test_a_document_that_books_is_placed_with_its_manifest(tmp_path):
    root, repo = _corpus(tmp_path)
    document = _write_document(tmp_path, _document())

    code = place.main([
        str(document), "--repos-root", str(root), "--date", "2026-12-07",
        "--apply",
    ])

    assert code == 0
    placed = repo / "accounting/shopify/raw-json/2026-12-07_orders.json"
    assert placed.read_bytes() == document.read_bytes()

    manifest = json.loads(
        (repo / "integrations/manifests/2026-12-07_shopify_sync.json")
        .read_text(encoding="utf-8")
    )
    assert manifest["schema"] == place.MANIFEST_SCHEMA
    assert manifest["entity_code"] == "RZL"
    assert manifest["booking_verification"] == {
        "tool": "commerce_import.py (convert) in this repository",
        "records": 1,
        "booked": 1,
        "rejected": 0,
        "all_records_booked": True,
    }
    assert manifest["artifacts"][0]["sha256"] == place.sha256_bytes(
        placed.read_bytes()
    )
    assert manifest["artifacts"][0]["path"] == (
        "accounting/shopify/raw-json/2026-12-07_orders.json"
    )


def test_the_producers_own_bytes_are_placed_not_a_re_serialization(tmp_path):
    """No single serialization is right for all three producers.

    accospace's Shopify normalizer writes `indent=1` and its two QuickBooks
    ones `indent=2`. Re-serializing the parsed document placed a file whose
    content was identical and whose bytes were not, so the sha256 the
    manifest seals it with was a hash of this script's output rather than of
    the capture -- and "rebuild it and compare" against the producer, which
    is what makes a staged document liftable, failed.
    """
    root, repo = _corpus(tmp_path)
    document = tmp_path / "2026-12-07_orders.json"
    # One space of indent, as the Shopify normalizer writes.
    odd = json.dumps(_document(), indent=1, ensure_ascii=False) + "\n"
    document.write_text(odd, encoding="utf-8")

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--apply"]) == 0

    placed = repo / "accounting/shopify/raw-json/2026-12-07_orders.json"
    assert placed.read_text(encoding="utf-8") == odd

    manifest = json.loads(
        (repo / "integrations/manifests/2026-12-07_shopify_sync.json")
        .read_text(encoding="utf-8")
    )
    assert manifest["artifacts"][0]["sha256"] == place.sha256_bytes(
        odd.encode("utf-8")
    )


def test_a_dry_run_writes_nothing(tmp_path):
    root, repo = _corpus(tmp_path)
    document = _write_document(tmp_path, _document())

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07"]) == 0
    assert not (repo / "accounting/shopify/raw-json/2026-12-07_orders.json").exists()
    assert not (repo / "integrations").exists()


def test_a_second_apply_changes_nothing(tmp_path):
    root, repo = _corpus(tmp_path)
    document = _write_document(tmp_path, _document())
    argv = [str(document), "--repos-root", str(root), "--date", "2026-12-07",
            "--apply"]

    assert place.main(argv) == 0
    placed = repo / "accounting/shopify/raw-json/2026-12-07_orders.json"
    before = placed.read_bytes()
    manifest_before = (
        repo / "integrations/manifests/2026-12-07_shopify_sync.json"
    ).read_bytes()

    assert place.main(argv) == 0
    assert placed.read_bytes() == before
    assert (
        repo / "integrations/manifests/2026-12-07_shopify_sync.json"
    ).read_bytes() == manifest_before


# -- it refuses --------------------------------------------------------------


def test_a_document_that_does_not_book_is_not_placed(tmp_path):
    """The runbook's bar is rejected: 0. A record whose components do not
    reconcile to its total is a data problem to record, not to file away."""
    root, repo = _corpus(tmp_path)
    document = _write_document(
        tmp_path, _document(record_total="999.00", subtotal="100.00", tax="20.00")
    )

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--apply"]) == 1
    assert not (repo / "accounting/shopify/raw-json/2026-12-07_orders.json").exists()


def test_a_repository_the_destination_does_not_claim_is_refused(tmp_path):
    """The producer and the destination cannot both be right."""
    root, repo = _corpus(tmp_path, slug="entity-regima-zone-uk")
    document = _write_document(tmp_path, _document())

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--apply"]) == 1
    assert not (repo / "accounting/shopify/raw-json/2026-12-07_orders.json").exists()


def test_the_command_line_answers_that_disagreement(tmp_path):
    root, repo = _corpus(tmp_path, slug="entity-regima-zone-uk")
    document = _write_document(tmp_path, _document())

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--repository", "entity-rzl",
                       "--apply"]) == 0
    assert (repo / "accounting/shopify/raw-json/2026-12-07_orders.json").is_file()


def test_a_document_naming_no_repository_falls_back_to_the_master_data(tmp_path):
    root, repo = _corpus(tmp_path)
    document = _write_document(tmp_path, _document(repository=None))

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--apply"]) == 0
    assert (repo / "accounting/shopify/raw-json/2026-12-07_orders.json").is_file()


def test_different_bytes_at_the_destination_are_not_overwritten(tmp_path):
    root, repo = _corpus(tmp_path)
    document = _write_document(tmp_path, _document())
    target = repo / "accounting/shopify/raw-json/2026-12-07_orders.json"
    target.write_text("{}\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="refusing to overwrite"):
        place.main([str(document), "--repos-root", str(root),
                    "--date", "2026-12-07", "--apply"])
    assert target.read_text(encoding="utf-8") == "{}\n"


def test_replace_allows_it(tmp_path):
    root, repo = _corpus(tmp_path)
    document = _write_document(tmp_path, _document())
    target = repo / "accounting/shopify/raw-json/2026-12-07_orders.json"
    target.write_text("{}\n", encoding="utf-8")

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--apply", "--replace"]) == 0
    assert target.read_bytes() == document.read_bytes()


def test_a_missing_checkout_is_reported_not_created(tmp_path):
    root, _ = _corpus(tmp_path)
    document = _write_document(tmp_path, _document(code="DRHW",
                                                   repository="fincosys/entity-drhw"))

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--apply"]) == 1
    assert not (root / "entity-drhw").exists()


# -- the registry disagreement is a finding, not a refusal -------------------


def test_a_registry_disagreement_is_recorded_and_the_document_still_placed(tmp_path):
    """RZL's master entry names a repository that holds none of its records.

    Refusing would stop the sync over a registry field; resolving it quietly
    would answer a question about fincosys's master data. It is placed where
    the producer and the destination agree, and the disagreement is carried
    on the manifest.
    """
    root, repo = _corpus(tmp_path, master_repo="entity-regima-zone-uk")
    document = _write_document(tmp_path, _document())

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--apply"]) == 0

    manifest = json.loads(
        (repo / "integrations/manifests/2026-12-07_shopify_sync.json")
        .read_text(encoding="utf-8")
    )
    assert len(manifest["findings"]) == 1
    assert "entity-regima-zone-uk" in manifest["findings"][0]


# -- the path --------------------------------------------------------------


def test_the_path_must_be_one_the_destination_declares(tmp_path):
    """entity.yaml's path policy, honoured as a check on the chosen path."""
    root, repo = _corpus(tmp_path)
    (repo / "entity.yaml").write_text(
        ENTITY_YAML.format(slug="entity-rzl").replace(
            'raw_json: "accounting/shopify/raw-json"',
            'raw_json: "accounting/shopify/elsewhere"',
        ).replace('reports: "accounting/shopify/reports"', ""),
        encoding="utf-8",
    )
    document = _write_document(tmp_path, _document())

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--apply"]) == 1
    assert not (repo / "accounting/shopify/raw-json/2026-12-07_orders.json").exists()


def test_two_directories_hold_documents_so_the_stated_default_decides(tmp_path):
    """DRH keeps QuickBooks documents in both raw-json/ and reports/.

    Which is the corpus's own inconsistency, not something to resolve here,
    so the stated default wins over whichever directory sorted first.
    """
    root, repo = _corpus(tmp_path)
    for directory in ("accounting/shopify/raw-json", "accounting/shopify/reports"):
        held = repo / directory
        held.mkdir(parents=True, exist_ok=True)
        (held / "2026-09-06_orders.json").write_bytes(
            place.document_bytes(_document())
        )
    document = _write_document(tmp_path, _document())

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--apply"]) == 0
    assert (repo / "accounting/shopify/raw-json/2026-12-07_orders.json").is_file()


def test_a_repository_holding_documents_only_in_reports_keeps_them_there(tmp_path):
    root, repo = _corpus(tmp_path)
    (repo / "accounting/shopify/raw-json").rmdir()
    held = repo / "accounting/shopify/reports"
    held.mkdir(parents=True)
    (held / "2026-09-06_orders.json").write_bytes(
        place.document_bytes(_document())
    )
    document = _write_document(tmp_path, _document())

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--apply"]) == 0
    assert (repo / "accounting/shopify/reports/2026-12-07_orders.json").is_file()


# -- staging ---------------------------------------------------------------


def test_a_staged_repository_gets_the_destinations_own_layout(tmp_path):
    """So the tree lifts across unchanged when the grant arrives."""
    root, repo = _corpus(tmp_path)
    staging = tmp_path / "staging"
    document = _write_document(tmp_path, _document())

    assert place.main([
        str(document), "--repos-root", str(root), "--date", "2026-12-07",
        "--staged-repo", "entity-rzl", "--staging-root", str(staging),
        "--apply",
    ]) == 0

    staged = staging / "entity-rzl/accounting/shopify/raw-json/2026-12-07_orders.json"
    assert staged.read_bytes() == document.read_bytes()
    assert not (repo / "accounting/shopify/raw-json/2026-12-07_orders.json").exists()

    manifest = json.loads(
        (staging / "entity-rzl/integrations/manifests/2026-12-07_shopify_sync.json")
        .read_text(encoding="utf-8")
    )
    assert manifest["run"]["staged"] is True
    # The relative path is the destination's, not the staging root's, so the
    # sha256 still verifies after the tree is moved.
    assert manifest["artifacts"][0]["path"] == (
        "accounting/shopify/raw-json/2026-12-07_orders.json"
    )
    assert manifest["artifacts"][0]["sha256"] == place.sha256_bytes(
        staged.read_bytes()
    )


def test_staging_without_a_staging_root_is_refused(tmp_path):
    root, _ = _corpus(tmp_path)
    document = _write_document(tmp_path, _document())

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--staged-repo", "entity-rzl",
                       "--apply"]) == 1


# -- master data -----------------------------------------------------------


def test_the_master_data_is_found_inside_the_repos_root(tmp_path):
    """A run that resolves no alias because nobody passed the path books one
    entity under two codes -- which is what the alias handling prevents."""
    root, _ = _corpus(tmp_path)
    found, basis = place.find_master_entities(str(root))
    assert found == root / "fincosys-core/data/MASTER_ENTITIES.json"
    assert basis == "found under --repos-root"


def test_a_named_master_entities_path_wins(tmp_path):
    root, _ = _corpus(tmp_path)
    found, basis = place.find_master_entities(
        str(root), str(root / "fincosys-core" / "data")
    )
    assert found.name == "MASTER_ENTITIES.json"
    assert basis == "named"


def test_an_absent_master_entities_is_reported_not_invented(tmp_path):
    found, basis = place.find_master_entities(str(tmp_path))
    assert found is None
    assert "not found" in basis


def test_an_aliased_entity_code_resolves_to_the_canonical_one(tmp_path):
    root, repo = _corpus(tmp_path)
    core = root / "fincosys-core" / "data" / "MASTER_ENTITIES.json"
    core.write_text(json.dumps({"entities": [{
        "code": "RZL",
        "legal_name": "Regima Zone Ltd",
        "canonical_repo": "entity-rzl",
        "qbo_aliases": ["ZONEUK"],
    }]}), encoding="utf-8")
    document = _write_document(tmp_path, _document(code="ZONEUK"))

    assert place.main([str(document), "--repos-root", str(root),
                       "--date", "2026-12-07", "--apply"]) == 0

    manifest = json.loads(
        (repo / "integrations/manifests/2026-12-07_shopify_sync.json")
        .read_text(encoding="utf-8")
    )
    assert manifest["entity_code"] == "RZL"
