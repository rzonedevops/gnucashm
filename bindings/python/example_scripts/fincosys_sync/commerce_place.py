#!/usr/bin/env python3
"""
Place a verified ``fincosys-commerce-sync/v1`` document into the fincosys
entity repository it belongs to, and write the manifest beside it.

This is the third leg of the commerce path. The first two already exist:

================================  ==========================================
``fincosys/accospace``            produces the document -- three normalizers,
``scripts/normalize_*.py``        one per provider shape (see that repo's
                                  ``docs/COMMERCE_SYNC_RUNBOOK.md``)
``commerce_import.py`` here       reads it, books it double-entry, and
                                  refuses to plug a record whose components
                                  do not reconcile to its own total
this script                       decides *where* the document goes, writes
                                  it there, and seals it by SHA-256 in the
                                  repository's own manifest
================================  ==========================================

Why that last step is a tool and not a copy command
---------------------------------------------------

Every one of the six RZL windows and the RDH captures before 2026-12-07 was
placed by hand: the producer's ``--out`` was pointed straight at a path
inside an entity checkout, and the manifest was typed afterwards. Three
things went wrong often enough to be worth automating away:

* **A document was written somewhere nothing reads.** The canonical paths
  are per-source (``accounting/shopify/raw-json`` versus
  ``accounting/qbo/reports``) and a document one directory out is invisible
  to ``commerce_import.py --repos-root``, to the ecosystem sync, and to
  every consumer downstream of them. It is not an error anywhere; it is
  simply absent.

* **The manifest's SHA-256 was computed over a file that was then rewritten.**
  The hash is the only tamper-evidence the corpus has for these captures
  (see ``entity-regima-dr-h-uk``'s own
  ``integrations/sync-logs/2026-09-22_qbo_verification.md``), and a hash
  taken before a final edit seals the wrong bytes while looking right.

* **An unverified document was committed.** "A document is not finished until
  it books" is the runbook's rule, and the only thing that enforced it was
  remembering to run the importer first. Here the booking *is* the placement
  step: a document whose records do not reconcile is not written at all.

What it deliberately does not do
--------------------------------

**It does not write the sync log.** ``integrations/sync-logs/`` holds prose
about what a capture means -- which orders settled, what the window did not
cover, what a zero-record window says about the ledger as opposed to about
the capture. None of that is derivable from the document, and a tool that
generated it would be inventing the one artifact in the pair that carries
judgement. The log is written by the run, by hand, next to what this places.

**It does not commit or push.** Where the document lands is a decision this
makes; whether that lands on a branch is the operator's.

Usage
-----

::

    # dry run (the default): resolve, verify, and print what would be written
    python3 commerce_place.py <document>... \\
        --repos-root ~/fincosys-repos \\
        --master-entities ../../../../fincosys-core/data

    # write it
    python3 commerce_place.py <document>... \\
        --repos-root ~/fincosys-repos \\
        --master-entities ../../../../fincosys-core/data \\
        --note "Placed by the scheduled run of 2026-12-14." --apply

    # stage instead, for a repository that answers 403 on push
    python3 commerce_place.py <document>... \\
        --staged-repo ../../../../fincosys-core/staging \\
        --repo-name entity-rzl --apply

Ten of the corpus's repositories refuse writes from the GitHub App (measured
2026-12-07; ``entity-rzl`` among them). ``--staged-repo`` writes the same
tree, at the same repository-relative paths, under a staging root -- so the
documents lift across byte-for-byte once the grant arrives and their
manifests' hashes still verify.
"""

import argparse
import hashlib
import json
import os
import sys
from collections import OrderedDict
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import commerce_import as ci  # noqa: E402

#: What this writes into each manifest's ``run.placed_by``. The two forks
#: carry the same script under different names, and a manifest that says
#: which one placed it is the only record of that.
PLACED_BY = "gnucashm commerce_place.py"

MANIFEST_SCHEMA = "fincosys-commerce-sync-manifest/v1"

#: Where a document goes inside its entity repository, by the source it
#: declares. These are the paths the corpus already uses and that
#: ``commerce_import.ENTITY_REPO_GLOBS`` searches; a document placed
#: anywhere else is not an error anywhere, it is just unread.
SOURCE_DESTINATIONS = {
    "shopify": "accounting/shopify/raw-json",
    "quickbooks": "accounting/qbo/reports",
}

#: Where a *report* goes -- a document carrying a top-level ``report`` key,
#: which states something about captures already held and carries no
#: ``records`` at all (see accospace's ``COMMERCE_SYNC_SCHEMA.md``, "Report
#: documents"). It does not belong beside the captures: a consumer reading
#: ``raw-json`` reads captures, and a record-less document sitting there reads
#: as a capture of nothing. The corpus already files RZL's two settlement
#: refreshes under ``reports``; this is that path, by source.
REPORT_DESTINATIONS = {
    "shopify": "accounting/shopify/reports",
    "quickbooks": "accounting/qbo/reports",
}

#: Manifests and sync logs sit together, one directory per kind, named
#: ``<date>_<source>_sync.<ext>``.
MANIFEST_DIR = "integrations/manifests"

#: The money keys a manifest's ``artifacts[].totals`` carries, in the order
#: the corpus's manifests print them. A key no record states is left out
#: rather than written as zero: absent and zero are different claims.
TOTAL_KEYS = (
    "subtotal",
    "discounts",
    "shipping",
    "shipping_gross",
    "shipping_discounts",
    "tax",
    "total",
    "refunded",
    "net_payment",
)


def repo_slug(repository):
    """The checkout directory name a document's ``repository`` field names.

    Documents state it owner-qualified (``fincosys/entity-rzl``); a checkout
    is the bare name. Both forms are accepted so a document is never refused
    over a prefix.
    """
    if not repository:
        return None
    return str(repository).rstrip("/").split("/")[-1]


def canonical_repos(master_entities_dir):
    """Map entity code -> ``canonical_repo`` from fincosys's master data.

    Returns ``{}`` when the file has no entities block, rather than raising:
    an unreadable registry is reported by the caller as "no cross-check was
    made", which is a weaker claim than a wrong cross-check.
    """
    path = os.path.join(master_entities_dir, "MASTER_ENTITIES.json")
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    entities = data.get("entities") or []
    if isinstance(entities, dict):
        entities = list(entities.values())
    mapping = {}
    for entity in entities:
        code = entity.get("code")
        repo = entity.get("canonical_repo")
        if code and repo:
            mapping[code] = repo_slug(repo)
    return mapping


def sha256_bytes(payload):
    return hashlib.sha256(payload).hexdigest()


def document_bytes(path):
    """The exact bytes to place.

    The producer's output is placed unchanged -- not re-serialized -- so the
    hash in the manifest is a hash of a file that can be reproduced by
    re-running the producer, which is what ``--generated-at`` exists for.
    """
    with open(path, "rb") as fh:
        return fh.read()


def record_totals(document):
    """Sum each money key across a document's records.

    ``None`` when the document carries no records: a totals block of zeroes
    would read as "nine figures, all nil" where the truth is "nothing to
    total".
    """
    records = document.get("records") or []
    if not records:
        return None
    sums = OrderedDict()
    for key in TOTAL_KEYS:
        stated = [
            (record.get("amounts") or {}).get(key)
            for record in records
        ]
        present = [value for value in stated if value not in (None, "")]
        if not present:
            continue
        total = Decimal("0")
        for value in present:
            total += Decimal(str(value))
        sums[key] = str(total)
    return sums or None


def window_entries(document):
    """The document's window, in the shape ``run.windows`` holds it."""
    window = document.get("window") or {}
    return {
        "from": window.get("from"),
        "to": window.get("to"),
        "basis": window.get("basis"),
        "complete": bool(window.get("complete", False)),
        "records_from": window.get("records_from"),
        "records_to": window.get("records_to"),
    }


def describe_rejection(rejection):
    """One rejection as a line of prose.

    ``commerce_import`` returns these as dicts carrying the record id, the
    reason and the figures that failed; a refusal message that printed the
    dict would bury the reason in punctuation.
    """
    if not isinstance(rejection, dict):
        return str(rejection)
    parts = [str(rejection.get("record_id"))]
    reason = rejection.get("reason")
    if reason:
        parts.append(str(reason))
    return ": ".join(parts)


def verify_booking(document, label):
    """Book the document through ``commerce_import`` and report the outcome.

    Returns ``(verification, rejections)``. A non-empty rejection list is a
    refusal, not a warning: the importer rejects exactly the records whose
    stated components do not reconcile to their own stated total, and a
    document holding one is a data problem to resolve at the producer, not
    something to seal a hash over.
    """
    _accounts, transactions, report = ci.convert(document, source_path=label)
    rejections = list(report.get("rejected") or [])
    verification = {
        "tool": "commerce_import.py (convert) in this repository",
        "records": report.get("records_total", 0),
        "booked": len(transactions),
        "rejected": len(rejections),
        "all_records_booked": not rejections,
    }
    skipped = (
        report.get("skipped_aggregates", 0)
        + report.get("skipped_not_bookable", 0)
    )
    if skipped:
        # Aggregates restate the same revenue the order records carry and are
        # skipped on purpose (see commerce_import.py's header). Say so on the
        # manifest, so "records 20, booked 14" does not read as data loss.
        verification["skipped_not_booked"] = skipped
    return verification, rejections


def resolve_destination(document, path, canonical, repo_name=None):
    """Decide which repository a document goes to.

    Returns ``(slug, findings, refusal)``. ``refusal`` is a message when the
    destination cannot be settled from the evidence; the caller then places
    nothing for this document.

    The registry and the repositories genuinely disagree about one entity in
    this corpus: ``MASTER_ENTITIES.json`` gives RZL ``canonical_repo:
    entity-regima-zone-uk`` while all seventeen of RZL's commerce documents
    declare ``fincosys/entity-rzl``, which is the repository that holds them.
    Guessing either way writes a document into a tree nothing reads, so this
    refuses and asks, and records the disagreement on the manifest when the
    operator answers.
    """
    code = document["entity"]["code"]
    declared = repo_slug((document.get("entity") or {}).get("repository"))
    registry = canonical.get(code) if canonical is not None else None
    findings = []

    if not declared and not repo_name:
        return None, findings, (
            "{}: document declares no entity.repository and no --repo-name "
            "was given, so there is nothing that says where it goes"
            .format(path)
        )

    if declared and registry and declared != registry:
        if not repo_name:
            return None, findings, (
                "{}: the document says {} and MASTER_ENTITIES says {} for {}; "
                "pass --repo-name to say which, rather than having this guess"
                .format(path, declared, registry, code)
            )
        findings.append(
            "MASTER_ENTITIES gives {} canonical_repo {}, which is not where "
            "this document goes ({}); the registry and the repositories "
            "disagree and that is not resolved here".format(
                code, registry, repo_name)
        )

    slug = repo_name or declared
    if repo_name and declared and repo_name != declared and not findings:
        findings.append(
            "placed into {} although the document declares {}".format(
                repo_name, declared)
        )
    return slug, findings, None


def destination_path(document, dest_subdir=None):
    """The repository-relative directory a document's source puts it in.

    A document carrying ``report`` is a restatement of captures already held,
    not a capture, and goes under ``reports`` rather than beside them. Routing
    it to the captures directory is the script's own first failure mode --
    "written somewhere nothing reads" -- in the one case where the document
    looks almost right: it lands in a real directory, under a sensible name,
    and every consumer that reads captures then finds a document with no
    records in it.
    """
    source = document.get("source")
    if dest_subdir:
        return dest_subdir, None
    if document.get("report"):
        subdir = REPORT_DESTINATIONS.get(source)
        if not subdir:
            return None, (
                "source {!r} has no canonical report destination here; pass "
                "--dest-subdir to say where report {!r} goes".format(
                    source, document.get("report"))
            )
        return subdir, None
    subdir = SOURCE_DESTINATIONS.get(source)
    if not subdir:
        return None, (
            "source {!r} has no canonical destination here; pass "
            "--dest-subdir to say where it goes".format(source)
        )
    return subdir, None


def plan_placement(paths, canonical, repo_name=None, dest_subdir=None,
                   note=None, manifest_date=None, extra_findings=None):
    """Work out every file this run would write, and why.

    Nothing is written here. The returned plan is what ``--apply`` executes
    and what a dry run prints, so the two cannot describe different work.

    ``extra_findings`` are things the *run* knows and the document cannot
    state -- that a back-dated posting defeated an earlier window's basis,
    say. They go on every manifest this run writes, because a finding the
    operator has to remember is a finding that is lost.
    """
    placements = []
    refusals = []
    # Several documents of one entity, source and date share one manifest, as
    # several artifacts -- a run that places two captures writes one record of
    # that run, not two that each omit the other.
    manifests = OrderedDict()

    for path in paths:
        try:
            document = ci.load_commerce_document(path)
        except (OSError, ValueError) as exc:
            refusals.append(str(exc))
            continue

        slug, findings, refusal = resolve_destination(
            document, path, canonical, repo_name=repo_name)
        if refusal:
            refusals.append(refusal)
            continue

        subdir, subdir_refusal = destination_path(document, dest_subdir)
        if subdir_refusal:
            refusals.append("{}: {}".format(path, subdir_refusal))
            continue

        verification, rejections = verify_booking(document, path)
        if rejections:
            refusals.append(
                "{}: {} record(s) do not reconcile to their own total and "
                "were not placed: {}".format(
                    path, len(rejections),
                    "; ".join(describe_rejection(r) for r in rejections[:3]))
            )
            continue

        payload = document_bytes(path)
        rel_path = "{}/{}".format(subdir, os.path.basename(path))
        source = document.get("source")
        date = manifest_date or (document.get("generated_at") or "")[:10]
        if not date:
            refusals.append(
                "{}: document states no generated_at and no --manifest-date "
                "was given, so the manifest has no date to be filed under"
                .format(path))
            continue

        # A report gets its own manifest, keyed by the report kind. Sharing
        # the captures' manifest for the same date would overwrite it with
        # one reading "0 records, 0 booked" -- a manifest that seals the
        # report and loses the capture it was meant to seal.
        key = (slug, document["entity"]["code"], source, date,
               document.get("report") or "")
        manifest = manifests.get(key)
        if manifest is None:
            manifest = OrderedDict((
                ("schema", MANIFEST_SCHEMA),
                ("generated_at", document.get("generated_at")),
                ("entity_code", document["entity"]["code"]),
                ("source", source),
                ("provider", document.get("provider") or {}),
                ("run", OrderedDict((
                    ("placed_by", PLACED_BY),
                    ("repository", slug),
                    ("staged", None),  # filled in by the caller: it knows
                    ("windows", []),
                    ("note", note),
                ))),
                ("artifacts", []),
                ("findings", []),
                ("booking_verification", OrderedDict((
                    ("tool", verification["tool"]),
                    ("records", 0),
                    ("booked", 0),
                    ("rejected", 0),
                    ("all_records_booked", True),
                ))),
            ))
            manifests[key] = manifest

        manifest["run"]["windows"].append(window_entries(document))
        for finding in list(extra_findings or []) + findings:
            if finding not in manifest["findings"]:
                manifest["findings"].append(finding)
        manifest["artifacts"].append(OrderedDict((
            ("path", rel_path),
            ("sha256", sha256_bytes(payload)),
            ("record_count", len(document.get("records") or [])),
            ("totals", record_totals(document)),
        )))
        booking = manifest["booking_verification"]
        booking["records"] += verification["records"]
        booking["booked"] += verification["booked"]
        booking["rejected"] += verification["rejected"]
        booking["all_records_booked"] = booking["rejected"] == 0
        if verification.get("skipped_not_booked"):
            booking["skipped_not_booked"] = (
                booking.get("skipped_not_booked", 0)
                + verification["skipped_not_booked"]
            )

        placements.append(OrderedDict((
            ("source_path", path),
            ("repository", slug),
            ("repo_path", rel_path),
            ("sha256", sha256_bytes(payload)),
            ("record_count", len(document.get("records") or [])),
            ("manifest_key", key),
            ("payload", payload),
        )))

    manifest_files = []
    for (slug, _code, source, date, report), manifest in manifests.items():
        # A capture's manifest keeps the corpus's established name,
        # ``<date>_<source>_sync.json``. A report's carries its kind, so the
        # two can sit in one directory for one date without either one
        # overwriting the other.
        name = ("{}_{}_sync.json".format(date, source) if not report
                else "{}_{}_{}.json".format(date, source, report))
        manifest_files.append(OrderedDict((
            ("repository", slug),
            ("repo_path", "{}/{}".format(MANIFEST_DIR, name)),
            ("manifest", manifest),
        )))

    return placements, manifest_files, refusals


def repo_root(slug, repos_root=None, staged_repo=None):
    """Where this run writes ``<slug>``'s tree, and whether that is staging.

    With ``--repos-root`` the checkout must already exist: creating a
    directory named after a repository that is not there is how a document
    ends up in a tree nobody ever commits. With ``--staged-repo`` it is
    created, because the whole point is a repository this session cannot
    write to.
    """
    if staged_repo:
        # ``--staged-repo`` takes the staging *root*, under which the tree is
        # written at ``<slug>/...`` -- the same repository-relative paths the
        # real checkout uses, so it lifts across byte-for-byte. Pointed at the
        # per-repository directory instead it writes ``entity-rzl/entity-rzl/``,
        # which is a tree nobody reads: not an error anywhere, simply absent,
        # which is the first failure this script exists to stop. The flag's
        # name invites exactly that, so refuse it rather than nest.
        if os.path.basename(os.path.normpath(staged_repo)) == slug:
            return None, True, (
                "{}: --staged-repo is the staging root, not the repository "
                "directory under it; {} already ends in {}, so the tree would "
                "be written at {}. Pass its parent.".format(
                    slug, staged_repo, slug, os.path.join(staged_repo, slug))
            )
        return os.path.join(staged_repo, slug), True, None
    root = os.path.join(repos_root, slug)
    if not os.path.isdir(root):
        return None, False, (
            "{}: no checkout at {} -- place it with --staged-repo, or clone "
            "the repository first".format(slug, root)
        )
    return root, False, None


def write_file(root, rel_path, payload, force=False):
    """Write one file, refusing to overwrite different bytes.

    Returns one of ``"written"``, ``"unchanged"`` or a refusal string. A
    re-run that places the same document again is a no-op and says so;
    different bytes at a path a manifest has already sealed is the one case
    where silence would be worst, so it stops instead.
    """
    target = os.path.join(root, rel_path)
    if os.path.exists(target):
        with open(target, "rb") as fh:
            existing = fh.read()
        if existing == payload:
            return "unchanged"
        if not force:
            return (
                "{} already holds different bytes (sha256 {} on disk, {} to "
                "write); refusing to overwrite".format(
                    rel_path, sha256_bytes(existing)[:12],
                    sha256_bytes(payload)[:12])
            )
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as fh:
        fh.write(payload)
    return "written"


def manifest_payload(manifest, staged):
    """Serialize a manifest, with ``run.staged`` settled."""
    manifest = json.loads(json.dumps(manifest))
    manifest["run"]["staged"] = bool(staged)
    return (json.dumps(manifest, indent=2) + "\n").encode("utf-8")


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "documents", nargs="+",
        help="fincosys-commerce-sync/v1 document(s) to place.")
    parser.add_argument(
        "--repos-root",
        help="Directory holding the entity-repository checkouts.")
    parser.add_argument(
        "--staged-repo",
        help="Stage under this directory instead (for a repository that "
             "refuses writes). The tree and the paths are identical.")
    parser.add_argument(
        "--repo-name",
        help="The destination repository, when the document and fincosys's "
             "master data disagree about it.")
    parser.add_argument(
        "--master-entities",
        help="fincosys data directory, to cross-check the destination "
             "against MASTER_ENTITIES.json canonical_repo.")
    parser.add_argument(
        "--dest-subdir",
        help="Repository-relative directory to place into, overriding the "
             "per-source default.")
    parser.add_argument(
        "--manifest-date",
        help="Date the manifest is filed under (default: the document's "
             "generated_at date).")
    parser.add_argument(
        "--note", help="run.note on the manifest.")
    parser.add_argument(
        "--finding", action="append", default=[], dest="findings",
        help="Something this run knows that the document cannot state. "
             "Repeat once per finding; each goes on every manifest written.")
    parser.add_argument(
        "--apply", action="store_true",
        help="Write the files. Without it nothing is written.")
    parser.add_argument(
        "--force", action="store_true",
        help="Overwrite a path that already holds different bytes.")
    return parser


def main(argv=None):
    args = build_arg_parser().parse_args(argv)

    if bool(args.repos_root) == bool(args.staged_repo):
        sys.stderr.write(
            "error: pass exactly one of --repos-root and --staged-repo\n")
        return 2

    # Checked here and not only at write time: a dry run that reads clean and
    # an apply that then refuses is the worst order to learn this in, and a
    # dry run is what a scheduled run reviews before it applies anything.
    if args.staged_repo and args.repo_name:
        if os.path.basename(os.path.normpath(args.staged_repo)) == args.repo_name:
            sys.stderr.write(
                "error: --staged-repo is the staging root, not the repository "
                "directory under it; {} already ends in {}, so the tree would "
                "be written at {}. Pass its parent.\n".format(
                    args.staged_repo, args.repo_name,
                    os.path.join(args.staged_repo, args.repo_name)))
            return 2

    canonical = None
    if args.master_entities:
        try:
            canonical = canonical_repos(args.master_entities)
        except (OSError, ValueError) as exc:
            sys.stderr.write("error: {}\n".format(exc))
            return 1
        print("Cross-checking against {} canonical_repo entries".format(
            len(canonical)))
    else:
        print("No --master-entities: the destination is the document's own "
              "claim, cross-checked against nothing")

    placements, manifest_files, refusals = plan_placement(
        list(args.documents), canonical,
        repo_name=args.repo_name, dest_subdir=args.dest_subdir,
        note=args.note, manifest_date=args.manifest_date,
        extra_findings=args.findings,
    )

    print("\nfincosys commerce -> entity repositories")
    print("=" * 52)
    for placement in placements:
        print("\n{}".format(placement["source_path"]))
        print("  -> {}/{}".format(
            placement["repository"], placement["repo_path"]))
        print("     {} record(s), sha256 {}".format(
            placement["record_count"], placement["sha256"]))
    for manifest_file in manifest_files:
        manifest = manifest_file["manifest"]
        print("\n{}/{}".format(
            manifest_file["repository"], manifest_file["repo_path"]))
        booking = manifest["booking_verification"]
        print("     {} record(s), {} booked, {} rejected".format(
            booking["records"], booking["booked"], booking["rejected"]))
        for finding in manifest["findings"]:
            print("     finding: {}".format(finding))

    for refusal in refusals:
        sys.stderr.write("\nrefused: {}\n".format(refusal))

    if not args.apply:
        print("\nDry run: nothing written. Re-run with --apply.")
        return 1 if refusals else 0

    wrote = 0
    unchanged = 0
    failures = []
    for placement in placements:
        root, staged, refusal = repo_root(
            placement["repository"], args.repos_root, args.staged_repo)
        if refusal:
            failures.append(refusal)
            continue
        result = write_file(
            root, placement["repo_path"], placement["payload"],
            force=args.force)
        if result == "written":
            wrote += 1
            print("wrote {}/{}".format(
                placement["repository"], placement["repo_path"]))
        elif result == "unchanged":
            unchanged += 1
            print("unchanged {}/{}".format(
                placement["repository"], placement["repo_path"]))
        else:
            failures.append(result)

    for manifest_file in manifest_files:
        root, staged, refusal = repo_root(
            manifest_file["repository"], args.repos_root, args.staged_repo)
        if refusal:
            failures.append(refusal)
            continue
        payload = manifest_payload(manifest_file["manifest"], staged)
        result = write_file(
            root, manifest_file["repo_path"], payload, force=args.force)
        if result == "written":
            wrote += 1
            print("wrote {}/{}".format(
                manifest_file["repository"], manifest_file["repo_path"]))
        elif result == "unchanged":
            unchanged += 1
            print("unchanged {}/{}".format(
                manifest_file["repository"], manifest_file["repo_path"]))
        else:
            failures.append(result)

    print("\n{} file(s) written, {} already identical".format(
        wrote, unchanged))
    print("The sync log is not written here: see this script's header.")
    for failure in failures:
        sys.stderr.write("refused: {}\n".format(failure))

    return 1 if (failures or refusals) else 0


if __name__ == "__main__":
    sys.exit(main())
