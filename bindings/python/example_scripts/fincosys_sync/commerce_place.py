#!/usr/bin/env python3
"""Place a verified commerce document in the fincosys repository that owns it.

``commerce_import.py`` is the *consumer* end of the commerce schema: it reads
a ``fincosys-commerce-sync/v1`` document and books it. accospace's three
normalizers are the *producer* end: they turn a QuickBooks or Shopify capture
into such a document. Between the two there was nothing, and the step was
done by hand each time -- resolve which entity repository the document belongs
in, put it at that repository's own canonical path, and write the manifest
that seals it by SHA-256.

Doing it by hand cost something measurable. accospace's commerce runbook
records three runs (2026-09-08, 2026-10-05, 2026-10-20); the 2026-10-05
documents for six repositories were refused by the GitHub App grant, lived
only on a session container's disk, and were gone when it was re-provisioned.
A tool that places them makes the step repeatable, and -- with
``--staging-root`` -- gives a document whose repository refuses writes a
committed home laid out exactly as the destination, so it lifts across
unchanged when the grant arrives.

What it will not do
-------------------

**It will not place a document that does not book.** The runbook's bar is
``rejected: 0`` through ``commerce_import.py``; a document failing the
schema's reconciling identity on any record is a data problem to record, not
to file away. The verification runs first and a rejection refuses the
placement.

**It will not guess which repository a document belongs in.** Three sources
state it and they do not all agree:

* the document's own ``entity.repository``, written by the producer;
* the destination repository's ``entity.yaml``, which declares its own
  ``entity.repository_slug`` -- the repository speaking about itself;
* fincosys's ``MASTER_ENTITIES.json`` ``canonical_repo``.

For RZL the first two say ``entity-rzl``, which is the repository holding all
seventeen of its commerce documents, and the third says
``entity-regima-zone-uk`` (so do ``ENTITY_REPO_REGISTRY.json`` and
``ENTITY_IDENTITY_MAP.json``). So a registry disagreement is **reported** --
on the run and in the manifest -- and the document is placed where the
producer and the destination agree. Where *those two* disagree the placement
is refused: the producer and the destination cannot both be right about where
the document goes, and a near-name repository is not a recoverable place to
put evidence. ``--repository`` answers either case explicitly.

**It will not invent the path.** Each entity repository's ``entity.yaml``
declares its canonical paths per source, under an explicit contract --
*"Pipelines must write only to canonical paths declared in this file unless
the schema is intentionally extended"* -- so the destination is read from
there. Failing that it is read from where the repository already keeps
documents of that source, which is not uniform across the corpus: RZL's
Shopify documents are under ``accounting/shopify/raw-json/``, DRH's
QuickBooks ones under ``accounting/qbo/reports/`` *and*
``accounting/qbo/raw-json/``. Failing both, the default is stated in the
output rather than applied quietly.

**It will not write the sync log.** The manifest is derivable from the
document and the verification; the log is prose about what the capture means,
and a tool writing it would be fabricating narrative. The expected path is
printed so the run can write it.

Usage::

    # dry run, which is the default
    python3 commerce_place.py <document>... --repos-root ~/fincosys-repos

    # write it
    python3 commerce_place.py <document>... --repos-root ~/fincosys-repos \\
        --date 2026-12-07 --apply

    # a repository that refuses writes gets the same tree, committed elsewhere
    python3 commerce_place.py <document>... --repos-root ~/fincosys-repos \\
        --staged-repo entity-rzl \\
        --staging-root ~/fincosys-repos/fincosys-core/staging --apply
"""

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from collections import OrderedDict
from datetime import date, datetime, timezone
from pathlib import Path

MANIFEST_SCHEMA = "fincosys-commerce-sync-manifest/v1"

#: Where a document of each source goes when the destination repository holds
#: none to read the convention from. Stated, never silent -- the output says
#: the default was used.
DEFAULT_SUBDIR = {
    "shopify": ("shopify", "raw-json"),
    "quickbooks": ("qbo", "reports"),
}

#: The document's ``source`` against the block ``entity.yaml`` declares for
#: it. The schema says ``quickbooks``; the repositories say ``quickbooks``
#: too, but keep its files under ``accounting/qbo``.
CONTRACT_BLOCK = {
    "shopify": "shopify",
    "quickbooks": "quickbooks",
}

COMMERCE_IMPORT_PATH = Path(__file__).resolve().parent / "commerce_import.py"


def load_commerce_import():
    """Load commerce_import.py by path, not through its package.

    ``bindings/python/__init__.py`` imports the built GnuCash bindings, so a
    normal package import needs a built GnuCash. This script is pure Python
    and must run without one -- the same reason
    ``scripts/sync_fincosys_ecosystem.py`` loads it this way.
    """
    if not COMMERCE_IMPORT_PATH.exists():
        raise SystemExit(
            "commerce_import.py not found at {}; it ships beside this "
            "script".format(COMMERCE_IMPORT_PATH)
        )
    spec = importlib.util.spec_from_file_location(
        "fincosys_commerce_import", COMMERCE_IMPORT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256_bytes(payload):
    return hashlib.sha256(payload).hexdigest()


def document_bytes(document):
    """Serialize a document for a test fixture. **Not** used to place one.

    A placement copies the producer's own bytes verbatim (see
    ``read_document``), because no single serialization is right for all
    three of accospace's normalizers: the Shopify one writes ``indent=1``
    and the two QuickBooks ones ``indent=2``. Re-serializing produced a
    document whose content was identical and whose bytes were not, so the
    sha256 the manifest seals it with was a hash of this script's output
    rather than of the capture -- and "rebuild it and compare" against the
    producer, which is what makes a staged document liftable, failed.
    """
    return (
        json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")


def read_document(path, commerce_import):
    """Return ``(document, bytes)`` -- the parsed document and the file as-is.

    The bytes are what gets placed. The parse is for verification only.
    """
    document = commerce_import.load_commerce_document(path)
    return document, Path(path).read_bytes()


def find_master_entities(repos_root, explicit=None):
    """Locate ``MASTER_ENTITIES.json``.

    When ``--repos-root`` is a corpus checkout the master data is inside it,
    so it is found rather than asked for: a run that resolves no alias
    because nobody passed the path books one entity under two codes, which
    is the defect ``commerce_import``'s alias handling exists to prevent.
    """
    if explicit:
        path = Path(explicit)
        if path.is_dir():
            path = path / "MASTER_ENTITIES.json"
        if not path.is_file():
            raise SystemExit("{}: no MASTER_ENTITIES.json".format(explicit))
        return path, "named"

    if not repos_root:
        return None, "not given"

    for relative in (
        "fincosys-core/data/MASTER_ENTITIES.json",
        "fincosys/data/MASTER_ENTITIES.json",
        "fincodat/data/MASTER_ENTITIES.json",
        "data/MASTER_ENTITIES.json",
    ):
        candidate = Path(repos_root) / relative
        if candidate.is_file():
            return candidate, "found under --repos-root"
    return None, "not found under --repos-root"


def read_master_entities(path):
    """Return ``{code: entity}`` from fincosys master data."""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    entities = data if isinstance(data, list) else data.get("entities", data)
    if isinstance(entities, dict):
        entities = list(entities.values())
    if not isinstance(entities, list):
        raise SystemExit("{}: no entities array".format(path))
    by_code = OrderedDict()
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        code = entity.get("code") or entity.get("entity_code")
        if code:
            by_code[code] = entity
    return by_code


def repo_name(value):
    """``fincosys/entity-rzl`` -> ``entity-rzl``; a bare name is kept."""
    if not value:
        return None
    return str(value).rstrip("/").rsplit("/", 1)[-1] or None


def read_entity_contract(repo_root):
    """Read a repository's own ``entity.yaml``, or ``None``.

    This is the repository speaking about itself: its slug, and the canonical
    path for each source, under a path policy that says pipelines must write
    only to the paths it declares. Without PyYAML it cannot be read, and the
    run says so rather than quietly falling back.
    """
    path = Path(repo_root) / "entity.yaml"
    if not path.is_file():
        return None, "no entity.yaml in {}".format(repo_root)
    try:
        import yaml
    except ImportError:
        return None, "PyYAML is not installed, so entity.yaml was not read"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            contract = yaml.safe_load(fh)
    except (OSError, ValueError) as exc:
        return None, "{}: {}".format(path, exc)
    if not isinstance(contract, dict):
        return None, "{}: not a mapping".format(path)
    return contract, None


def contract_slug(contract):
    if not contract:
        return None
    return repo_name((contract.get("entity") or {}).get("repository_slug"))


def resolve_repository(document, entity_code, master, override=None):
    """Return ``(repo, basis, conflict)`` -- the candidate destination.

    The candidate is the producer's statement, or the master data's where the
    document names none. Whether the destination agrees is checked against
    its own ``entity.yaml`` once the checkout is in hand
    (``confirm_repository``), and a registry disagreement is carried as a
    finding rather than resolved here.
    """
    if override:
        return repo_name(override), "named on the command line", None

    declared = repo_name((document.get("entity") or {}).get("repository"))
    canonical = repo_name((master.get(entity_code) or {}).get("canonical_repo"))

    if declared:
        basis = "the document's entity.repository"
        if canonical and canonical == declared:
            basis += ", which MASTER_ENTITIES agrees with"
        return declared, basis, None
    if canonical:
        return canonical, "MASTER_ENTITIES canonical_repo", None
    return (
        None,
        None,
        "neither the document nor MASTER_ENTITIES names a repository for "
        "{}".format(entity_code),
    )


def confirm_repository(repo, contract, contract_problem, entity_code, master,
                       override=None):
    """Return ``(findings, conflict)`` for a candidate destination.

    ``conflict`` refuses the placement; a finding is recorded and the
    placement goes ahead.
    """
    findings = []
    slug = contract_slug(contract)
    canonical = repo_name((master.get(entity_code) or {}).get("canonical_repo"))

    if slug and slug != repo:
        if override:
            findings.append(
                "{} declares repository_slug {}, which --repository "
                "overrode".format(repo, slug)
            )
        else:
            return findings, (
                "the document names {} and that checkout's entity.yaml "
                "declares repository_slug {}; pass --repository to say "
                "which".format(repo, slug)
            )
    if contract_problem:
        findings.append(contract_problem)
    if canonical and canonical != repo:
        findings.append(
            "MASTER_ENTITIES gives {} canonical_repo {}, which is not where "
            "this document goes ({}); the registry and the repositories "
            "disagree and that is not resolved here".format(
                entity_code, canonical, repo)
        )
    return findings, None


def existing_document_dirs(repo_root, source, commerce_import):
    """Where this repository already keeps record documents of this source.

    Read, not assumed: the corpus is not uniform about ``raw-json`` against
    ``reports``, and a tool that picks one files a document where the
    repository's other documents are not.
    """
    root = Path(repo_root)
    if not root.is_dir():
        return []
    schema = commerce_import.SCHEMA
    seen = OrderedDict()
    for pattern in commerce_import.ENTITY_REPO_GLOBS:
        for candidate in sorted(root.glob(pattern)):
            try:
                with open(candidate, "r", encoding="utf-8") as fh:
                    held = json.load(fh)
            except (OSError, ValueError):
                continue
            if not isinstance(held, dict) or held.get("schema") != schema:
                continue
            if held.get("report") or held.get("items"):
                continue
            if held.get("source") != source:
                continue
            seen.setdefault(str(candidate.parent.relative_to(root)), True)
    return list(seen)


def contract_source_dirs(contract, source):
    """Every canonical directory ``entity.yaml`` declares for this source.

    Used as a check, not as the answer. The block declares ``raw_json``,
    ``csv``, ``reports`` and ``workbooks``, and which of them a *normalized
    record document* belongs in is not something the file says: RZL keeps
    its Shopify documents in ``raw-json`` and DRH its recent QuickBooks ones
    in ``reports``. So the corpus decides the directory and the contract
    decides whether that directory is one the repository allows -- which is
    what its path policy actually asks ("Pipelines must write only to
    canonical paths declared in this file").
    """
    if not contract:
        return None
    block = contract.get(CONTRACT_BLOCK.get(source, source))
    if not isinstance(block, dict):
        return None
    paths = block.get("canonical_paths")
    if not isinstance(paths, dict):
        return None
    return {
        str(value).strip("/")
        for key, value in paths.items()
        if key != "root" and value
    }


def contract_dir(contract, key, default):
    """A top-level canonical path from ``entity.yaml``, or ``default``."""
    paths = (contract or {}).get("canonical_paths")
    if isinstance(paths, dict) and paths.get(key):
        return str(paths[key]).strip("/")
    return default


def destination_relpath(repo_root, document, basename, commerce_import):
    """Return ``(relative path, basis)`` for the document inside its repo."""
    source = document.get("source", "unknown")
    held = existing_document_dirs(repo_root, source, commerce_import)
    if len(held) == 1:
        return "{}/{}".format(held[0], basename), "where this repository's " \
            "other {} documents are".format(source)
    if len(held) > 1:
        # More than one is the corpus's own inconsistency, not something to
        # resolve here. Prefer the default of the two if it is among them, so
        # the choice is the stated one rather than whichever sorted first.
        default = DEFAULT_SUBDIR.get(source)
        if default:
            preferred = "accounting/{}/{}".format(*default)
            if preferred in held:
                return (
                    "{}/{}".format(preferred, basename),
                    "the stated default; this repository keeps {} documents "
                    "in {}".format(source, ", ".join(held)),
                )
        return (
            "{}/{}".format(held[0], basename),
            "the first of {}, which this repository uses for {} "
            "documents".format(", ".join(held), source),
        )

    default = DEFAULT_SUBDIR.get(source)
    if not default:
        return None, "no convention held and no default for source {!r}".format(source)
    return (
        "accounting/{}/{}/{}".format(default[0], default[1], basename),
        "the stated default (this repository holds no {} document to read "
        "the convention from)".format(source),
    )


def verify_bookable(document, label, commerce_import, per_currency_accounts,
                    entity_aliases):
    """Book the document and return its report, or raise on a rejection."""
    _, transactions, report = commerce_import.convert(
        document,
        source_path=label,
        per_currency_accounts=per_currency_accounts,
        entity_aliases=entity_aliases,
    )
    return transactions, report


def push_is_refused(repo_root):
    """Whether ``git push`` to this checkout's origin answers 403.

    Opt-in (``--probe-writes``) because a placement tool should not reach the
    network by default. It exists because the whole reason this script has a
    staging path is a per-repository grant that can only be discovered by
    trying: ten of the corpus's repositories refuse writes from a session
    that writes thirty-three others.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "push", "--dry-run", "origin",
             "HEAD:refs/heads/commerce-place-write-probe"],
            capture_output=True, text=True, timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "probe failed: {}".format(exc)
    output = (result.stderr or "") + (result.stdout or "")
    if "403" in output:
        return True, "git push --dry-run answers 403"
    if result.returncode == 0:
        return False, "git push --dry-run succeeds"
    return None, "probe inconclusive: {}".format(output.strip().splitlines()[-1:])


def manifest_for(placements, run_date, run_note=None):
    """Build one manifest per (repository, source) from its placements."""
    manifests = OrderedDict()
    for placement in placements:
        key = (placement["repo"], placement["source"])
        document = placement["document"]
        manifest = manifests.get(key)
        if manifest is None:
            manifest = OrderedDict((
                ("schema", MANIFEST_SCHEMA),
                ("generated_at", "{}T00:00:00Z".format(run_date)),
                ("entity_code", placement["entity_code"]),
                ("source", placement["source"]),
                ("provider", document.get("provider") or {}),
                ("run", OrderedDict((
                    ("placed_by", "gnucashm commerce_place.py"),
                    ("repository", placement["repo"]),
                    ("staged", placement["staged"]),
                    ("windows", []),
                ))),
                ("artifacts", []),
                ("findings", []),
                ("booking_verification", OrderedDict((
                    ("tool", "commerce_import.py (convert) in this repository"),
                    ("records", 0),
                    ("booked", 0),
                    ("rejected", 0),
                ))),
            ))
            if run_note:
                manifest["run"]["note"] = run_note
            manifests[key] = manifest

        window = document.get("window") or {}
        manifest["run"]["windows"].append(OrderedDict((
            ("from", window.get("from")),
            ("to", window.get("to")),
            ("basis", window.get("basis")),
            ("complete", window.get("complete")),
            ("records_from", window.get("records_from")),
            ("records_to", window.get("records_to")),
        )))
        manifest["artifacts"].append(OrderedDict((
            ("path", placement["relpath"]),
            ("sha256", placement["sha256"]),
            ("record_count", document.get("record_count",
                                          len(document.get("records") or []))),
            ("totals", document.get("totals")),
        )))
        for finding in placement["findings"]:
            if finding not in manifest["findings"]:
                manifest["findings"].append(finding)
        verification = manifest["booking_verification"]
        verification["records"] += placement["report"]["records_total"]
        verification["booked"] += placement["report"]["booked"]
        verification["rejected"] += len(placement["report"]["rejected"])
    for manifest in manifests.values():
        manifest["booking_verification"]["all_records_booked"] = (
            manifest["booking_verification"]["rejected"] == 0
        )
    return manifests


def write_if_changed(path, payload, replace=False):
    """Return one of ``written``, ``unchanged``, or raise on a difference."""
    path = Path(path)
    if path.exists():
        held = path.read_bytes()
        if held == payload:
            return "unchanged"
        if not replace:
            raise SystemExit(
                "{} already holds different bytes; refusing to overwrite "
                "evidence. Pass --replace if that is meant.".format(path)
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return "written"


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description="Place verified fincosys commerce documents in the "
                    "entity repositories that own them."
    )
    parser.add_argument("documents", nargs="+",
                        help="fincosys-commerce-sync/v1 documents to place.")
    parser.add_argument("--repos-root",
                        help="Directory of fincosys entity-repository "
                             "checkouts. The destination is looked up here, "
                             "and MASTER_ENTITIES.json is found inside it.")
    parser.add_argument("--master-entities",
                        help="MASTER_ENTITIES.json, or the directory holding "
                             "it. Default: discovered under --repos-root.")
    parser.add_argument("--repository",
                        help="Place every document in this repository, "
                             "answering a disagreement between the document "
                             "and the master data.")
    parser.add_argument("--staged-repo", action="append", default=[],
                        metavar="NAME",
                        help="A repository that refuses writes. Its documents "
                             "go under --staging-root in the destination's own "
                             "layout. Repeatable.")
    parser.add_argument("--staging-root",
                        help="Where a staged repository's tree is written, "
                             "e.g. fincosys-core/staging.")
    parser.add_argument("--probe-writes", action="store_true",
                        help="Run git push --dry-run per destination and "
                             "route a 403 to --staging-root. Off by default: "
                             "placing a document should not need the network.")
    parser.add_argument("--date", default=None, metavar="YYYY-MM-DD",
                        help="The run's date, which names the manifest and "
                             "the sync log. Default: today, UTC.")
    parser.add_argument("--run-note", default=None,
                        help="One line recorded in the manifest's run block.")
    parser.add_argument("--per-currency-accounts", action="store_true",
                        help="Passed to the verification step, which "
                             "otherwise rejects a record outside the "
                             "document's primary currency.")
    parser.add_argument("--apply", action="store_true",
                        help="Write. Without it nothing is written and the "
                             "placement is printed.")
    parser.add_argument("--replace", action="store_true",
                        help="Allow replacing a document already at the "
                             "destination path with different bytes.")
    return parser


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    commerce_import = load_commerce_import()

    run_date = args.date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        date.fromisoformat(run_date)
    except ValueError:
        raise SystemExit("--date {!r}: expected YYYY-MM-DD".format(run_date))

    master_path, master_basis = find_master_entities(
        args.repos_root, args.master_entities
    )
    master = {}
    aliases = {}
    if master_path:
        master = read_master_entities(master_path)
        aliases, refusals = commerce_import.entity_code_aliases(str(master_path))
        print("master data        : {} ({})".format(master_path, master_basis))
        print("entity-code aliases: {}".format(len(aliases)))
        for refusal in refusals:
            print("  refused: {}".format(refusal))
    else:
        print("master data        : {}. No alias is resolved and no "
              "canonical_repo is read.".format(master_basis))

    placements = []
    problems = []

    for path in args.documents:
        try:
            document, payload = read_document(path, commerce_import)
        except (OSError, ValueError) as exc:
            problems.append(str(exc))
            continue

        declared_code = document["entity"]["code"]
        entity_code = aliases.get(declared_code, declared_code)
        source = document.get("source", "unknown")

        transactions, report = verify_bookable(
            document, os.path.basename(path), commerce_import,
            args.per_currency_accounts, aliases,
        )
        if report["rejected"]:
            problems.append(
                "{}: {} record(s) rejected by the importer, so it is not "
                "placed: {}".format(
                    path, len(report["rejected"]),
                    "; ".join(
                        "{}: {}".format(r.get("record_id"), r.get("reason"))
                        for r in report["rejected"][:3]
                    ),
                )
            )
            continue

        repo, repo_basis, conflict = resolve_repository(
            document, entity_code, master, args.repository
        )
        if conflict:
            problems.append("{}: {}".format(path, conflict))
            continue

        repo_root = Path(args.repos_root or ".") / repo
        contract, contract_problem = read_entity_contract(repo_root)
        findings, conflict = confirm_repository(
            repo, contract, contract_problem, entity_code, master,
            args.repository,
        )
        if conflict:
            problems.append("{}: {}".format(path, conflict))
            continue

        staged = repo in set(args.staged_repo)
        staged_basis = "named with --staged-repo" if staged else None

        if not staged and args.probe_writes and repo_root.is_dir():
            refused, probe_basis = push_is_refused(repo_root)
            if refused:
                staged, staged_basis = True, probe_basis
            elif refused is None:
                problems.append("{}: {}".format(repo, probe_basis))
                continue

        if not repo_root.is_dir() and not staged:
            problems.append(
                "{}: no checkout of {} under {!r}; name it with --staged-repo "
                "to stage it instead".format(path, repo, args.repos_root or ".")
            )
            continue

        relpath, path_basis = destination_relpath(
            repo_root, document, os.path.basename(path), commerce_import
        )
        if relpath is None:
            problems.append("{}: {}".format(path, path_basis))
            continue

        # entity.yaml's path policy: "Pipelines must write only to canonical
        # paths declared in this file". Honour it as a check on the directory
        # the corpus chose, rather than reading the answer out of one of its
        # keys -- see contract_source_dirs.
        declared_dirs = contract_source_dirs(contract, source)
        if declared_dirs is not None:
            chosen = os.path.dirname(relpath)
            if chosen not in declared_dirs:
                problems.append(
                    "{}: {} is not a canonical path {} declares for {} "
                    "({}); entity.yaml's path policy forbids writing "
                    "there".format(path, chosen, repo, source,
                                   ", ".join(sorted(declared_dirs)))
                )
                continue

        if staged:
            if not args.staging_root:
                problems.append(
                    "{}: {} is staged but --staging-root was not given".format(
                        path, repo)
                )
                continue
            target_root = Path(args.staging_root) / repo
        else:
            target_root = repo_root

        placements.append({
            "source_path": path,
            "document": document,
            "report": report,
            "transactions": len(transactions),
            "entity_code": entity_code,
            "declared_code": declared_code,
            "source": source,
            "repo": repo,
            "repo_basis": repo_basis,
            "staged": staged,
            "staged_basis": staged_basis,
            "target_root": target_root,
            "relpath": relpath,
            "path_basis": path_basis,
            "payload": payload,
            "sha256": sha256_bytes(payload),
            "findings": findings,
            "contract": contract,
        })

    print("\nplacements")
    print("=" * 52)
    for placement in placements:
        print("\n{}".format(placement["source_path"]))
        if placement["declared_code"] != placement["entity_code"]:
            print("  entity           : {} (document declares {}, an alias)"
                  .format(placement["entity_code"], placement["declared_code"]))
        else:
            print("  entity           : {}".format(placement["entity_code"]))
        print("  source           : {} ({} capture)".format(
            placement["source"], placement["report"]["capture_status"]))
        window = placement["document"].get("window") or {}
        print("  window           : {} -> {} (by {})".format(
            window.get("from"), window.get("to"), window.get("basis")))
        print("  records / booked : {} / {}, 0 rejected".format(
            placement["report"]["records_total"], placement["report"]["booked"]))
        print("  repository       : {}  [{}]".format(
            placement["repo"], placement["repo_basis"]))
        if placement["staged"]:
            print("  STAGED           : {} ({})".format(
                placement["target_root"], placement["staged_basis"]))
        print("  destination      : {}  [{}]".format(
            placement["relpath"], placement["path_basis"]))
        print("  sha256           : {}".format(placement["sha256"]))
        for finding in placement["findings"]:
            print("  FINDING          : {}".format(finding))

    manifests = manifest_for(placements, run_date, args.run_note)

    def manifest_target(repo, source):
        placement = next(p for p in placements
                         if p["repo"] == repo and p["source"] == source)
        directory = contract_dir(placement["contract"], "integration_manifests",
                                 "integrations/manifests")
        return (placement["target_root"] / directory
                / "{}_{}_sync.json".format(run_date, source))

    print("\nmanifests")
    for (repo, source), manifest in manifests.items():
        placement = next(p for p in placements
                         if p["repo"] == repo and p["source"] == source)
        print("  {}  ({} artifact(s))".format(
            manifest_target(repo, source), len(manifest["artifacts"])))
        logs = contract_dir(placement["contract"], "integration_sync_logs",
                            "integrations/sync-logs")
        print("  sync log to write by hand: {}".format(
            placement["target_root"] / logs
            / "{}_{}_sync.md".format(run_date, source)))

    if problems:
        print("\nnot placed")
        for problem in problems:
            print("  {}".format(problem))

    if not args.apply:
        print("\nDry run: nothing written. Re-run with --apply.")
        return 1 if problems else 0

    written = 0
    unchanged = 0
    for placement in placements:
        target = placement["target_root"] / placement["relpath"]
        outcome = write_if_changed(target, placement["payload"], args.replace)
        written += outcome == "written"
        unchanged += outcome == "unchanged"
        print("  {}: {}".format(outcome, target))

    for (repo, source), manifest in manifests.items():
        target = manifest_target(repo, source)
        payload = (
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        outcome = write_if_changed(target, payload, args.replace)
        print("  {}: {}".format(outcome, target))

    print("\n{} document(s) written, {} already in place, {} not placed"
          .format(written, unchanged, len(problems)))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
