#!/usr/bin/env python3

# test_commerce_place.py -- covers commerce_place.py, which decides which
# fincosys entity repository a fincosys-commerce-sync/v1 document belongs to,
# writes it at that repository's canonical path, and seals it by SHA-256 in
# the repository's own manifest.
#
# The tests that matter most here are the refusals, because each of them is a
# way a document has gone wrong in this corpus before: placed where nothing
# reads it, sealed under a hash of bytes that were then rewritten, or
# committed without being booked. Pure Python; no built GnuCash needed.

import hashlib
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import commerce_place as cp  # noqa: E402


def _order(**overrides):
    record = {
        "record_id": "SHOPIFY_RZL_ORDER_10696",
        "record_type": "sales_order",
        "external_id": "13874246287734",
        "document_number": "#10696",
        "issued_at": "2026-12-07T12:55:50Z",
        "financial_status": "PAID",
        "currency": "GBP",
        "counterparty": {"external_id": "649252077676", "name": "A Buyer"},
        "amounts": {
            "subtotal": "149.35",
            "discounts": "0.0",
            "shipping": "6.3",
            "shipping_gross": "6.3",
            "shipping_discounts": "0.0",
            "tax": "29.87",
            "total": "185.52",
            "refunded": "0.0",
            "net_payment": "185.52",
        },
        "tax_basis": "exclusive",
    }
    record.update(overrides)
    return record


def _document(records=None, repository="fincosys/entity-rzl",
              source="shopify", code="RZL",
              generated_at="2026-12-14T00:00:00Z"):
    return {
        "schema": "fincosys-commerce-sync/v1",
        "source": source,
        "generated_at": generated_at,
        "entity": {
            "code": code,
            "legal_name": "Regima Zone Ltd",
            "repository": repository,
        },
        "provider": {
            "name": "shopify",
            "shop_domain": "regima-zone.myshopify.com",
        },
        "window": {
            "from": "2026-12-07",
            "to": "2026-12-14",
            "records_from": "2026-12-07",
            "records_to": "2026-12-09",
            "basis": "created_at",
            "complete": True,
        },
        "record_count": 1 if records is None else len(records),
        "records": [_order()] if records is None else records,
    }


def _write(tmp_path, document, name="2026-12-14_orders.json"):
    path = tmp_path / name
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    return str(path)


def _checkout(tmp_path, slug="entity-rzl"):
    root = tmp_path / "repos" / slug
    root.mkdir(parents=True)
    return str(tmp_path / "repos")


def _master_entities(tmp_path, code="RZL", canonical_repo="entity-rzl"):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "MASTER_ENTITIES.json").write_text(
        json.dumps({
            "entities": [
                {"code": code, "canonical_repo": canonical_repo},
            ]
        }),
        encoding="utf-8",
    )
    return str(data_dir)


# -- destination resolution -------------------------------------------------


def test_the_document_names_its_own_repository():
    slug, findings, refusal = cp.resolve_destination(
        _document(), "doc.json", {})
    assert slug == "entity-rzl"
    assert findings == []
    assert refusal is None


def test_an_owner_prefix_is_not_part_of_the_checkout_name():
    assert cp.repo_slug("fincosys/entity-rzl") == "entity-rzl"
    assert cp.repo_slug("entity-rzl") == "entity-rzl"
    assert cp.repo_slug(None) is None


def test_a_document_naming_no_repository_is_refused():
    document = _document(repository=None)
    slug, _findings, refusal = cp.resolve_destination(document, "doc.json", {})
    assert slug is None
    assert "no entity.repository" in refusal


def test_registry_disagreement_is_refused_until_told_which_repository():
    # The real case: MASTER_ENTITIES gives RZL entity-regima-zone-uk while
    # every one of its documents declares entity-rzl, which is the repository
    # that holds them. Either choice writes into a tree the other side does
    # not read, so this asks rather than guessing.
    canonical = {"RZL": "entity-regima-zone-uk"}
    slug, _findings, refusal = cp.resolve_destination(
        _document(), "doc.json", canonical)
    assert slug is None
    assert "entity-rzl" in refusal and "entity-regima-zone-uk" in refusal
    assert "--repo-name" in refusal


def test_naming_the_repository_records_the_disagreement_as_a_finding():
    canonical = {"RZL": "entity-regima-zone-uk"}
    slug, findings, refusal = cp.resolve_destination(
        _document(), "doc.json", canonical, repo_name="entity-rzl")
    assert refusal is None
    assert slug == "entity-rzl"
    assert len(findings) == 1
    assert "canonical_repo entity-regima-zone-uk" in findings[0]
    assert "not resolved here" in findings[0]


def test_an_agreeing_registry_adds_no_finding():
    canonical = {"RZL": "entity-rzl"}
    slug, findings, refusal = cp.resolve_destination(
        _document(), "doc.json", canonical)
    assert (slug, findings, refusal) == ("entity-rzl", [], None)


def test_each_source_has_its_own_canonical_directory():
    assert cp.destination_path(_document())[0] == "accounting/shopify/raw-json"
    assert cp.destination_path(
        _document(source="quickbooks"))[0] == "accounting/qbo/reports"


def test_an_unknown_source_is_refused_rather_than_placed_somewhere():
    subdir, refusal = cp.destination_path(_document(source="woocommerce"))
    assert subdir is None
    assert "--dest-subdir" in refusal


# -- verification -----------------------------------------------------------


def test_a_record_that_does_not_reconcile_is_not_placed(tmp_path):
    broken = _order(amounts=dict(_order()["amounts"], total="999.99"))
    path = _write(tmp_path, _document(records=[broken]))
    placements, manifests, refusals = cp.plan_placement([path], {})
    assert placements == []
    assert manifests == []
    assert len(refusals) == 1
    assert "do not reconcile" in refusals[0]
    assert "SHOPIFY_RZL_ORDER_10696" in refusals[0]


def test_the_manifest_records_what_the_importer_made_of_it(tmp_path):
    path = _write(tmp_path, _document())
    _placements, manifests, refusals = cp.plan_placement([path], {})
    assert refusals == []
    booking = manifests[0]["manifest"]["booking_verification"]
    assert booking["records"] == 1
    assert booking["booked"] == 1
    assert booking["rejected"] == 0
    assert booking["all_records_booked"] is True


def test_aggregates_are_counted_as_skipped_not_lost(tmp_path):
    # sales_period restates the order records' own revenue; booking it would
    # double-count. The manifest says it was skipped so the gap between
    # records and booked is not read as data loss.
    period = {
        "record_id": "SHOPIFY_RZL_PERIOD_2026_12",
        "record_type": "sales_period",
        "currency": "GBP",
        "amounts": {"total": "185.52"},
    }
    path = _write(tmp_path, _document(records=[_order(), period]))
    _placements, manifests, _refusals = cp.plan_placement([path], {})
    booking = manifests[0]["manifest"]["booking_verification"]
    assert booking["records"] == 2
    assert booking["booked"] == 1
    assert booking["skipped_not_booked"] == 1
    assert booking["all_records_booked"] is True


# -- the plan ---------------------------------------------------------------


def test_the_artifact_seals_the_producers_own_bytes(tmp_path):
    path = _write(tmp_path, _document())
    placements, manifests, _refusals = cp.plan_placement([path], {})
    with open(path, "rb") as fh:
        expected = hashlib.sha256(fh.read()).hexdigest()
    assert placements[0]["sha256"] == expected
    artifact = manifests[0]["manifest"]["artifacts"][0]
    assert artifact["sha256"] == expected
    assert artifact["path"] == (
        "accounting/shopify/raw-json/2026-12-14_orders.json")
    assert artifact["record_count"] == 1


def test_totals_sum_every_money_key_the_records_state(tmp_path):
    second = _order(record_id="SHOPIFY_RZL_ORDER_10697", amounts={
        "subtotal": "234.0", "discounts": "96.0", "shipping": "0.0",
        "shipping_gross": "0.0", "shipping_discounts": "0.0",
        "tax": "46.8", "total": "280.8", "refunded": "0.0",
        "net_payment": "280.8",
    })
    path = _write(tmp_path, _document(records=[_order(), second]))
    _placements, manifests, _refusals = cp.plan_placement([path], {})
    totals = manifests[0]["manifest"]["artifacts"][0]["totals"]
    assert totals["subtotal"] == "383.35"
    assert totals["total"] == "466.32"
    assert totals["tax"] == "76.67"
    assert totals["refunded"] == "0.0"


def test_a_window_that_came_back_empty_totals_nothing(tmp_path):
    # An empty window is a statement about the ledger, not an absent capture
    # -- so it is placed, with no totals rather than nine zeroes.
    path = _write(tmp_path, _document(records=[]))
    placements, manifests, refusals = cp.plan_placement([path], {})
    assert refusals == []
    assert placements[0]["record_count"] == 0
    artifact = manifests[0]["manifest"]["artifacts"][0]
    assert artifact["record_count"] == 0
    assert artifact["totals"] is None


def test_the_manifest_carries_the_window_that_was_asked_for(tmp_path):
    path = _write(tmp_path, _document())
    _placements, manifests, _refusals = cp.plan_placement([path], {})
    window = manifests[0]["manifest"]["run"]["windows"][0]
    assert window == {
        "from": "2026-12-07", "to": "2026-12-14", "basis": "created_at",
        "complete": True, "records_from": "2026-12-07",
        "records_to": "2026-12-09",
    }


def test_two_documents_of_one_entity_and_day_share_one_manifest(tmp_path):
    first = _write(tmp_path, _document(), name="2026-12-14_orders_a.json")
    second = _write(tmp_path, _document(records=[_order(
        record_id="SHOPIFY_RZL_ORDER_10697")]),
        name="2026-12-14_orders_b.json")
    placements, manifests, refusals = cp.plan_placement([first, second], {})
    assert refusals == []
    assert len(placements) == 2
    assert len(manifests) == 1
    assert manifests[0]["repo_path"] == (
        "integrations/manifests/2026-12-14_shopify_sync.json")
    assert len(manifests[0]["manifest"]["artifacts"]) == 2
    assert manifests[0]["manifest"]["booking_verification"]["records"] == 2


def test_two_sources_get_a_manifest_each(tmp_path):
    shopify = _write(tmp_path, _document(), name="2026-12-14_orders.json")
    quickbooks = _write(
        tmp_path,
        _document(records=[], source="quickbooks", code="RDH",
                  repository="fincosys/entity-regima-dr-h-uk"),
        name="2026-12-14_qbo_invoices.json")
    _placements, manifests, refusals = cp.plan_placement(
        [shopify, quickbooks], {})
    assert refusals == []
    assert sorted(m["repo_path"] for m in manifests) == [
        "integrations/manifests/2026-12-14_quickbooks_sync.json",
        "integrations/manifests/2026-12-14_shopify_sync.json",
    ]


def test_the_manifest_date_comes_from_generated_at_unless_overridden(tmp_path):
    path = _write(tmp_path, _document())
    _p, manifests, _r = cp.plan_placement([path], {})
    assert manifests[0]["repo_path"].endswith("2026-12-14_shopify_sync.json")
    _p, manifests, _r = cp.plan_placement(
        [path], {}, manifest_date="2026-12-15")
    assert manifests[0]["repo_path"].endswith("2026-12-15_shopify_sync.json")


def test_a_document_that_is_not_a_commerce_document_is_refused(tmp_path):
    path = tmp_path / "not-a-document.json"
    path.write_text(
        json.dumps({"schema": "something-else/v1"}), encoding="utf-8")
    placements, _manifests, refusals = cp.plan_placement([str(path)], {})
    assert placements == []
    assert "expected schema" in refusals[0]


# -- writing ----------------------------------------------------------------


def test_a_dry_run_writes_nothing(tmp_path, capsys):
    path = _write(tmp_path, _document())
    repos = _checkout(tmp_path)
    assert cp.main([path, "--repos-root", repos]) == 0
    assert capsys.readouterr().out.count("Dry run") == 1
    assert not os.path.exists(os.path.join(
        repos, "entity-rzl", "accounting"))


def test_apply_writes_the_document_and_its_manifest(tmp_path):
    path = _write(tmp_path, _document())
    repos = _checkout(tmp_path)
    assert cp.main([path, "--repos-root", repos, "--apply",
                    "--note", "Scheduled run."]) == 0

    placed = os.path.join(
        repos, "entity-rzl",
        "accounting/shopify/raw-json/2026-12-14_orders.json")
    manifest_path = os.path.join(
        repos, "entity-rzl",
        "integrations/manifests/2026-12-14_shopify_sync.json")
    assert os.path.exists(placed)

    with open(placed, "rb") as fh:
        placed_bytes = fh.read()
    with open(path, "rb") as fh:
        assert placed_bytes == fh.read()

    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
    assert manifest["schema"] == "fincosys-commerce-sync-manifest/v1"
    assert manifest["entity_code"] == "RZL"
    assert manifest["source"] == "shopify"
    assert manifest["run"]["placed_by"] == cp.PLACED_BY
    assert manifest["run"]["repository"] == "entity-rzl"
    assert manifest["run"]["staged"] is False
    assert manifest["run"]["note"] == "Scheduled run."
    assert manifest["provider"]["shop_domain"] == "regima-zone.myshopify.com"
    assert manifest["artifacts"][0]["sha256"] == hashlib.sha256(
        placed_bytes).hexdigest()


def test_the_sync_log_is_not_written(tmp_path):
    # Deliberate: the log carries judgement about what a capture means, which
    # is not derivable from the document.
    path = _write(tmp_path, _document())
    repos = _checkout(tmp_path)
    cp.main([path, "--repos-root", repos, "--apply"])
    assert not os.path.exists(
        os.path.join(repos, "entity-rzl", "integrations/sync-logs"))


def test_staging_writes_the_same_paths_under_a_staging_root(tmp_path):
    path = _write(tmp_path, _document())
    staging = str(tmp_path / "staging")
    assert cp.main([path, "--staged-repo", staging, "--apply"]) == 0
    placed = os.path.join(
        staging, "entity-rzl",
        "accounting/shopify/raw-json/2026-12-14_orders.json")
    assert os.path.exists(placed)
    with open(os.path.join(
            staging, "entity-rzl",
            "integrations/manifests/2026-12-14_shopify_sync.json"),
            "r", encoding="utf-8") as fh:
        assert json.load(fh)["run"]["staged"] is True


def test_a_missing_checkout_is_refused_rather_than_created(tmp_path):
    path = _write(tmp_path, _document())
    repos = str(tmp_path / "repos")
    os.makedirs(repos)
    assert cp.main([path, "--repos-root", repos, "--apply"]) == 1
    assert not os.path.exists(os.path.join(repos, "entity-rzl"))


def test_re_placing_the_same_document_changes_nothing(tmp_path, capsys):
    path = _write(tmp_path, _document())
    repos = _checkout(tmp_path)
    assert cp.main([path, "--repos-root", repos, "--apply"]) == 0
    capsys.readouterr()
    assert cp.main([path, "--repos-root", repos, "--apply"]) == 0
    out = capsys.readouterr().out
    assert "2 file(s) written" not in out
    assert "0 file(s) written, 2 already identical" in out


def test_different_bytes_at_a_sealed_path_are_refused(tmp_path):
    path = _write(tmp_path, _document())
    repos = _checkout(tmp_path)
    assert cp.main([path, "--repos-root", repos, "--apply"]) == 0

    placed = os.path.join(
        repos, "entity-rzl",
        "accounting/shopify/raw-json/2026-12-14_orders.json")
    original = open(placed, "rb").read()

    # A second capture of the same window, differing (here) in its records.
    changed = _write(tmp_path, _document(records=[_order(
        record_id="SHOPIFY_RZL_ORDER_10697")]), name="changed.json")
    os.replace(changed, path)

    assert cp.main([path, "--repos-root", repos, "--apply"]) == 1
    assert open(placed, "rb").read() == original
    assert cp.main([path, "--repos-root", repos, "--apply", "--force"]) == 0
    assert open(placed, "rb").read() != original


def test_one_of_repos_root_and_staged_repo_is_required(tmp_path):
    path = _write(tmp_path, _document())
    assert cp.main([path]) == 2
    assert cp.main([path, "--repos-root", "a", "--staged-repo", "b"]) == 2


def test_staged_repo_pointed_at_the_repository_directory_is_refused(tmp_path):
    # --staged-repo takes the staging *root*; the tree goes under <slug>/ so
    # that it lifts across to the real checkout byte-for-byte. Pointed at the
    # per-repository directory it writes entity-rzl/entity-rzl/..., which no
    # consumer reads -- the first failure this script exists to stop, and the
    # flag's own name invites it. Refused at parse time, not at write time:
    # a dry run reading clean and the apply then refusing is the worst order
    # to learn it in, and the dry run is what a scheduled run reviews.
    path = _write(tmp_path, _document())
    staging = os.path.join(str(tmp_path), "staging")
    os.makedirs(os.path.join(staging, "entity-rzl"))

    nested = os.path.join(staging, "entity-rzl")
    assert cp.main([path, "--staged-repo", nested,
                    "--repo-name", "entity-rzl"]) == 2
    assert cp.main([path, "--staged-repo", nested + os.sep,
                    "--repo-name", "entity-rzl"]) == 2
    assert not os.path.exists(os.path.join(nested, "entity-rzl"))

    # The root is what works, and it still writes under the slug.
    assert cp.main([path, "--staged-repo", staging,
                    "--repo-name", "entity-rzl", "--apply"]) == 0
    assert os.path.exists(os.path.join(
        staging, "entity-rzl", "accounting", "shopify", "raw-json"))
    assert not os.path.exists(os.path.join(staging, "entity-rzl", "entity-rzl"))


def test_repo_root_refuses_a_staging_root_that_ends_in_the_slug(tmp_path):
    root, staged, error = cp.repo_root(
        "entity-rzl", staged_repo=os.path.join(str(tmp_path), "staging"))
    assert root.endswith(os.path.join("staging", "entity-rzl"))
    assert staged is True and error is None

    root, staged, error = cp.repo_root(
        "entity-rzl",
        staged_repo=os.path.join(str(tmp_path), "staging", "entity-rzl"))
    assert root is None
    assert staged is True
    assert "staging root, not the repository directory" in error


def test_the_registry_cross_check_runs_from_master_entities(tmp_path):
    path = _write(tmp_path, _document())
    repos = _checkout(tmp_path)
    disagreeing = _master_entities(
        tmp_path, canonical_repo="entity-regima-zone-uk")

    assert cp.main([path, "--repos-root", repos, "--master-entities",
                    disagreeing, "--apply"]) == 1
    assert not os.path.exists(os.path.join(repos, "entity-rzl", "accounting"))

    assert cp.main([path, "--repos-root", repos, "--master-entities",
                    disagreeing, "--repo-name", "entity-rzl", "--apply"]) == 0
    with open(os.path.join(
            repos, "entity-rzl",
            "integrations/manifests/2026-12-14_shopify_sync.json"),
            "r", encoding="utf-8") as fh:
        findings = json.load(fh)["findings"]
    assert len(findings) == 1
    assert "entity-regima-zone-uk" in findings[0]


def test_a_refusal_in_a_batch_does_not_stop_the_rest(tmp_path):
    good = _write(tmp_path, _document(), name="good.json")
    broken = _write(
        tmp_path,
        _document(records=[_order(amounts=dict(
            _order()["amounts"], total="999.99"))]),
        name="broken.json")
    repos = _checkout(tmp_path)
    # Non-zero, because something was refused -- and the good one still lands.
    assert cp.main([good, broken, "--repos-root", repos, "--apply"]) == 1
    assert os.path.exists(os.path.join(
        repos, "entity-rzl", "accounting/shopify/raw-json/good.json"))
    assert not os.path.exists(os.path.join(
        repos, "entity-rzl", "accounting/shopify/raw-json/broken.json"))


# -- cross-repo contract ----------------------------------------------------


def test_a_real_captured_document_places_clean(tmp_path):
    # The same fixture the importer's contract test books, run through the
    # placement path: a document that books must also place, or the two
    # halves of this repo's commerce surface disagree about what is valid.
    fixture = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "fixtures", "commerce_shopify_rzl.json")
    if not os.path.exists(fixture):
        pytest.skip("fixture not present")
    with open(fixture, "r", encoding="utf-8") as fh:
        document = json.load(fh)
    path = _write(tmp_path, document, name="2026-09-06_orders.json")
    placements, manifests, refusals = cp.plan_placement(
        [path], {}, repo_name="entity-rzl")
    assert refusals == []
    assert len(placements) == 1
    booking = manifests[0]["manifest"]["booking_verification"]
    assert booking["rejected"] == 0
    assert booking["all_records_booked"] is True


def test_a_run_can_record_a_finding_the_document_cannot_state(tmp_path):
    # The case this exists for: an invoice posted after an earlier window was
    # taken, back-dated into the span that window called complete. Nothing in
    # the document says that; the run knows it.
    path = _write(tmp_path, _document())
    _placements, manifests, refusals = cp.plan_placement(
        [path], {}, extra_findings=["RG2611PZ was posted after 2026-12-07."])
    assert refusals == []
    assert manifests[0]["manifest"]["findings"] == [
        "RG2611PZ was posted after 2026-12-07."]


def test_a_finding_from_the_run_and_one_from_the_registry_both_land(tmp_path):
    path = _write(tmp_path, _document())
    repos = _checkout(tmp_path)
    disagreeing = _master_entities(
        tmp_path, canonical_repo="entity-regima-zone-uk")
    assert cp.main([path, "--repos-root", repos, "--master-entities",
                    disagreeing, "--repo-name", "entity-rzl",
                    "--finding", "something the run knows", "--apply"]) == 0
    with open(os.path.join(
            repos, "entity-rzl",
            "integrations/manifests/2026-12-14_shopify_sync.json"),
            "r", encoding="utf-8") as fh:
        findings = json.load(fh)["findings"]
    assert findings[0] == "something the run knows"
    assert "entity-regima-zone-uk" in findings[1]
