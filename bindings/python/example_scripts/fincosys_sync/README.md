# fincosys_sync

Sync fincosys financial-forensics data (bank transactions across the 22+
RegimA/Faucitt-matter group entities, case 2025-137857) into a GnuCash book,
via the SWIG Python bindings shipped in this repo (`bindings/python/`).

## Purpose

`fincosys` is the financial ground-truth repository for the case: ~22,055
reconciled bank-statement transactions across 24+ corporate entities (RST,
RWD, RSA, SLG, VVA, FFT, etc.), stored as flat JSON, not as a double-entry
ledger. This tool turns that data into a real GnuCash book so it can be
browsed, reported on, and cross-checked using GnuCash's own tooling
(reports, reconciliation, multi-currency handling) instead of ad hoc
scripts.

It is deliberately split into a **plan** step (pure Python, safe, produces
a reviewable JSON artifact) and an **apply** step (writes to a real GnuCash
book), so a human can review exactly what will be created/imported before
anything touches a book file or database.

## Data flow

```
fincosys/data/*.json                      (MASTER_ENTITIES.json,
  (22 entities, 22k+ txns,                 MASTER_ACCOUNTS.json,
   raw bank-statement lines)               transaction_index.json)
        |
        |  (preferred path, once it exists)
        v
fincosys-atomspace-builder                 GncSyncExporter builds a
  GnuCashSyncExporter                      hypergraph from fincosys data
        |                                  and exports a normalized,
        v                                  already-double-entry-balanced
gnucash_sync_feed.json                     "sync feed" (accounts +
  (schema_version 1.0)                     transactions, schema below)
        |
        |  --feed gnucash_sync_feed.json
        |  (OR, if the feed doesn't exist yet: --data-dir fincosys/data,
        |   using the fallback loader in this script, which builds an
        |   equivalent structure directly from the raw fincosys JSON)
        v
sync_fincosys.py --plan-only               Validates: balanced splits,
        |                                  duplicate txids, unknown
        v                                  account refs. Writes plan +
   sync_plan.json                          per-entity summary.
        |
        |  --apply --book <path>
        v
GnuCash book                               Account (Fincosys Import >
  (file / sqlite3 / postgres / mysql)      <entity> > <account>) tree +
                                            Transaction/Split objects,
                                            idempotent re-sync via txid.
```

`fincosys-atomspace-builder`'s `GnuCashSyncExporter`
(`atomspace_builder/exporters/gnucash_exporter.py`) now exists and emits
`gnucash_sync_feed.json` in exactly this shape -- prefer `--feed <path>`
pointed at its output over the `--data-dir` fallback loader below when a
sibling `accospace` checkout is available. The two are
cross-verified: `tests/fixtures/atomspace_builder_sync_feed.json` is a real
document captured from that exporter's own test fixture (see
`tests/fixtures/README.md` for provenance/regeneration), and
`tests/test_atomspace_builder_feed.py` feeds it through `load_feed()` +
`build_plan()` and asserts the plan comes out clean -- so schema drift on
either side of the repo boundary fails this repo's test suite instead of
silently breaking at apply time. The `--data-dir` fallback loader remains
available for when no exporter output is at hand; its output is shaped
identically to the feed schema, so both paths are interchangeable
downstream of `load_plan_inputs()`.

### Sync feed schema (schema_version "1.0")

```json
{
  "schema_version": "1.0",
  "entities": [
    {"code": "...", "legal_name": "...", "entity_type": "CC|PTY|Individual|..."}
  ],
  "accounts": [
    {"code": "...", "name": "...", "parent_code": "... or null",
     "account_type": "ASSET|LIABILITY|BANK|EXPENSE|INCOME|EQUITY",
     "entity_code": "...", "currency": "ZAR", "description": "..."}
  ],
  "transactions": [
    {"txid": "...", "date": "YYYY-MM-DD", "description": "...",
     "currency": "ZAR", "entity_code": "...",
     "splits": [{"account_code": "...", "amount": 0.0, "memo": "..."},
                {"account_code": "...", "amount": 0.0, "memo": "..."}],
     "metadata": {"is_intercompany": true, "category": "...",
                  "xero_account_code": "..."}}
  ]
}
```

`entities` is optional and may be omitted. It carries the metadata the
accounts and transactions cannot: they reference an entity only by a bare
`entity_code`, so without this block an entity's legal name and type are
not recoverable from the feed, and the plan falls back to the code --
`--apply` then writes that code into the book as the entity account's
description. The `--data-dir` fallback loader reads the same metadata from
`MASTER_ENTITIES.json`, so on identical data the two paths used to
disagree:

| path | legal_name | entity_type |
|---|---|---|
| `--data-dir` | `Regima Skin Treatments CC` | `CC` |
| `--feed` (without `entities`) | `RST` | `UNKNOWN` |

A feed that omits the block still loads, with the old behaviour.

## Prerequisites

- **`--plan-only` (default mode)**: Python 3 standard library only. No
  compiled GnuCash required. This is the mode exercised by `tests/`.
- **`--apply`**: a GnuCash build with the SWIG Python bindings compiled
  and importable (`import gnucash` must work) -- see this repo's top-level
  build instructions and `bindings/python/README`. `sync_fincosys.py`
  detects a missing/broken `gnucash` module and raises a clear
  `ImportError` telling you what to do, instead of a confusing traceback.

## Usage

### Plan (dry run, review before touching a book)

```bash
cd bindings/python/example_scripts/fincosys_sync

# from the real fincosys data checkout, no exporter feed needed yet:
python3 sync_fincosys.py --data-dir /path/to/fincosys/data \
    --plan-only --out sync_plan.json

# once fincosys-atomspace-builder's GnuCashSyncExporter exists:
python3 sync_fincosys.py --feed /path/to/gnucash_sync_feed.json \
    --plan-only --out sync_plan.json
```

This prints a per-entity account/transaction count summary and a
validation report (duplicate txids, unknown account references, splits
that don't sum to ~0), and writes the full plan to `--out`. Nothing is
written to a GnuCash book in this mode, and the `gnucash` module is never
imported.

### Apply (write into a real GnuCash book)

```bash
# build the plan on the fly and apply it in one step:
python3 sync_fincosys.py --data-dir /path/to/fincosys/data \
    --apply --book /path/to/fincosys.gnucash

# or replay a previously-reviewed plan file:
python3 sync_fincosys.py --apply --book /path/to/fincosys.gnucash \
    --out sync_plan.json   # reads this plan instead of rebuilding it

# database book URLs work too, same as any other gnucash Python script:
python3 sync_fincosys.py --data-dir /path/to/fincosys/data --apply \
    --book 'postgres://user:pass@host/fincosys_gnc'
```

`--apply` opens or creates the book, builds the account tree (`Fincosys
Import` -> `<entity_code>` -> leaf accounts), and creates a
`Transaction`/`Split` pair for each planned transaction whose txid isn't
already present. By default it refuses to apply a plan that failed
validation; pass `--force` to apply anyway (invalid transactions are
individually skipped, not partially applied).

## The `Imbalance-<category>` placeholder account design

fincosys's `transaction_index.json` rows are **single-sided bank-statement
lines** -- each row is one side of a real-world transaction (a debit or a
credit on one entity's bank account), extracted from a bank statement PDF.
There is no natural double-entry counterpart recorded anywhere in the
source data (the counterparty's own books, if they exist at all, are a
different entity's separate statement corpus, and matching them up is a
much harder reconciliation problem that fincosys's own
`data/acct_recons/` work is still tackling).

GnuCash requires every `Transaction` to balance (all `Split` amounts sum
to zero). GnuCash's own OFX and QIF importers solve exactly this problem
for imported single-sided data by creating one `Imbalance-<currency>`
placeholder account per currency and posting the offsetting split there
(see `libgnucash/engine/Scrub.cpp`,
`xaccScrubUtilityGetOrMakeAccount(..., ACCT_TYPE_BANK, ...)`) -- so users
can immediately see, per account, how much of the imported data is
"unreconciled" and needs manual matching, without blocking the import.

This tool follows the same pattern, but scopes the placeholder further to
**one `Imbalance-<category>` account per entity per fincosys transaction
`category`** (`PAYMENT`, `INCOME`, `FEE`, `TRANSFER`, `CARD_PURCHASE`,
etc.) instead of one per currency. That gives a much more useful starting
point for reconciliation: "how much of RST's unreconciled `PAYMENT`
volume is there" is immediately answerable from the account tree, rather
than everything landing in one large bucket. Like GnuCash's own Imbalance
accounts, these placeholders use `ACCT_TYPE_BANK` (`account_type: "BANK"`
in the plan/feed schema) -- matching the real behavior of the accounts
being modeled (bank in, bank out) and keeping them out of the Income
Statement/Balance Sheet's Expense and Income roll-ups until someone
manually re-categorizes/re-splits an entry.

## `helix`: no sync source available, generic tool, out of scope

The wider ecosystem CLAUDE.md context for this case mentions
`E:/Appz/influernto/influernto` (uncharted/influent) as a visual
link-analysis frontend that fincosys exports to, and separately there is
a repository named `fincosys/helix`. **`fincosys/helix` was investigated
and found to be the generic, open-source VectorInstitute/helix
research-loop tool** -- it contains no financial data, no fincosys-specific
code, and no schema or API that this sync tool could plausibly target.
There is no integration between `fincosys_sync` and `helix`, and none is
planned. This is noted explicitly here, rather than fabricating a data
path through it, because it would be easy to assume from the name alone
that it's part of the fincosys data pipeline -- it is not.

## Idempotency (safe re-sync)

Every planned `Transaction` carries its fincosys `txid` (a stable,
content-derived identifier, e.g.
`txid-20200102-55270018789-227-0001-f1a0900b`). `--apply` writes that
txid into the `Transaction`'s `Num` field, prefixed with `fincosys:`
(`TXID_NUM_PREFIX` in `sync_fincosys.py`), e.g.
`fincosys:txid-20200102-...`.

Before creating any transaction, `--apply` scans the target leaf
account's existing splits, collects the `fincosys:`-prefixed `Num` values
already present, and skips any planned transaction whose txid is already
recorded. This makes re-running `--apply` against the same book (e.g.
after fincosys data is refreshed, or after retrying a partially-applied
sync) safe: previously-imported transactions are left untouched and only
new/changed txids are created. The account hierarchy is built the same
way -- `_find_or_make_child` looks up an existing child account by name
before creating a new one, so re-running `--apply` does not duplicate the
`Fincosys Import` / entity / leaf account tree either.

(The `Num` field was chosen over a GnuCash "slot"/KVP because it's
directly exposed by the stable SWIG API used throughout this repo's
`bindings/python/example_scripts/`; if slot access is available in your
build, `Transaction.SetSlot` under key e.g. `fincosys-txid` is an
equally valid, and more conventionally "metadata-shaped", place to store
this -- the two approaches are interchangeable for the skip-if-present
check this tool performs.)

## Tests

```bash
cd /path/to/gnucashm
python3 -m pytest bindings/python/example_scripts/fincosys_sync/tests/ -v
```

`tests/test_plan.py` is pure Python and never imports `gnucash` -- it
exercises `load_feed`/`build_plan`/`run_plan_only` against a small
synthetic fixture feed (4 accounts, 5 transaction entries under 4 distinct
txids: 2 balanced+valid, 1 duplicate txid, 1 referencing an unknown
account, 1 with unbalanced splits) and asserts the validator flags exactly
those issues.

A local `pytest.ini` in this directory pins `--import-mode=importlib` and
gives pytest a rootdir inside `fincosys_sync/` itself. This is necessary
because `bindings/python/__init__.py` unconditionally does
`from gnucash.gnucash_core import *`; without this, pytest's default
collection (rooted at the repo's `.git`) walks its collection tree
through that package on the way to `fincosys_sync/tests/`, importing it
as a side effect and failing wherever the compiled `gnucash` module isn't
available -- exactly the environment `--plan-only` and its tests are
supposed to work in.

## Commerce records (QuickBooks Online / Shopify)

`commerce_import.py` is a second, independent input path. It reads
`fincosys-commerce-sync/v1` documents — the QuickBooks and Shopify records
written into the fincosys entity repositories (`fincosys/entity-rzl`, …)
under each repo's `accounting/<source>/` canonical paths — and emits the same
account/transaction shapes `sync_fincosys.py` already plans and applies. The
schema is specified in `fincosys/accospace`,
`docs/COMMERCE_SYNC_SCHEMA.md`.

```bash
# Report only:
python3 commerce_import.py ../../../../entity-rzl/accounting/shopify/raw-json/*.json

# Write a feed, then plan it with the existing machinery:
python3 commerce_import.py \
    ../../../../entity-rzl/accounting/shopify/raw-json/*.json \
    ../../../../entity-rzl/accounting/qbo/reports/*.json \
    --out commerce_feed.json
python3 sync_fincosys.py --feed commerce_feed.json --plan-only
```

### Why it books differently from the bank-statement path

The bank-statement corpus is **single-sided**: a statement line says money
moved and the source data holds no counterpart, which is why that path
invents `Imbalance-<entity>-<category>` placeholder accounts to make each
transaction balance.

Commerce records are not like that. A sales order or invoice already carries
its own decomposition, and those components sum to the document total. So
this path books real double-entry against named accounts, with no
placeholder and no plug:

```
Dr  COMM-<entity>-AR          total
    Cr  COMM-<entity>-REVENUE     subtotal
    Cr  COMM-<entity>-SHIPPING    shipping
    Cr  COMM-<entity>-TAX         tax
```

The identity `total == subtotal + shipping + tax` is **checked per record**,
not assumed. A record that fails it is not booked and not plugged to zero —
it is reported with its discrepancy, because a document whose components
don't reconcile to its own total is a data problem to surface. That check has
already earned its keep: it caught six real Shopify orders whose shipping was
recorded at the quoted rate rather than the discounted (waived) amount.

### Tax basis

Which identity applies depends on the record's `tax_basis` field:

| `tax_basis` | Identity checked | Credited to revenue |
|---|---|---|
| `exclusive` (default, and what an absent field means) | `total == subtotal + shipping + tax` | `subtotal` |
| `inclusive` | `total == subtotal + shipping` | `subtotal - tax` |

On an inclusive record the tax is already **contained in** the stated
subtotal. Crediting that subtotal to revenue *and* the tax to the liability
would over-credit by the tax and the transaction would not balance, so the
contained tax is netted out of revenue and the credits still sum to what the
customer was charged.

This is not hypothetical: accospace's Shopify normalizer stamps `inclusive`
on the RegimA Zone orders predating its 2018 switch to exclusive pricing.
Read as exclusive, each of those misses its own total by exactly its tax and
is rejected — the orders go missing from the book rather than booking wrong,
which is quieter and no better.

A record declaring any other basis is rejected rather than guessed at: the
two differ by the whole tax amount, so a wrong guess is a wrong ledger. Each
booked transaction carries its basis in `metadata.tax_basis`, and the run
report counts records by basis.

`sales_period` and `product_sales_summary` records are deliberately **not**
booked. They restate the same revenue as the order records, sliced by month
and by product; booking them alongside would double- and triple-count every
sale. They are skipped with a reported count, so the skip is visible rather
than looking like data loss.

Transaction ids are namespaced `COMMERCE:<record_id>`, so they cannot collide
with bank-feed txids and re-importing the same document is a no-op under the
same idempotency rule described above.

### Documents stating more than one currency

Every account above is single-currency. A document stating two therefore has
no single right set of accounts, and this is not a corner case: RegimA @ Dr H
Ltd's QuickBooks ledger holds 257 GBP invoices and 10 EUR ones in one export.

Booking a EUR total into a GBP receivable is worse than an unbooked record.
The transaction still balances, so nothing downstream flags it; EUR 15,869.82
simply becomes GBP 15,869.82 in the ledger, indistinguishable from a real GBP
balance.

So a record outside the document's **primary currency** — the first one its
bookable records state — is rejected, with its own currency and the
document's named in the rejection, exactly as a record whose components don't
reconcile is rejected.

`--per-currency-accounts` books them properly instead, into accounts scoped
by currency:

```bash
python3 commerce_import.py \
    ../../../../entity-regima-dr-h-uk/accounting/qbo/raw-json/*.json \
    --per-currency-accounts --out commerce_feed.json
```

```
Dr  COMM-RDH-EUR-AR          total        # EUR invoices
    Cr  COMM-RDH-EUR-REVENUE     subtotal
Dr  COMM-RDH-AR              total        # GBP invoices, unchanged codes
    Cr  COMM-RDH-REVENUE         subtotal
```

The primary currency keeps its unscoped codes under both modes. That is what
makes the flag safe to turn on: a book already imported from a
single-currency document sees the same account codes and the same txids, so
re-importing stays a no-op rather than duplicating every account.

### One entity, one set of accounts — even under two codes

`entity.code` decides which accounts a record books to, and this corpus holds
one entity under two codes: fincosys's `MASTER_ENTITIES.json` gives the entity
at QBO realm `1366568670` the code `RDH` and lists `DRH` among its
`qbo_aliases`, while two documents in `entity-regima-dr-h-uk` declare the
alias.

Read literally that is two entities, and a corpus-wide run read it that way:
two sets of `COMM-*` accounts, and the same 267 invoices booked into both,
because the record ids differ only in the code segment and nothing could see
them as one record. Revenue, receivables and VAT were each double-counted.

`--master-entities` supplies the map, and the canonical code is then what the
accounts and the txid are built from:

```bash
python3 commerce_import.py --repos-root ~/fincosys-repos \
    --master-entities ../fincosys/data \
    --out commerce_feed.json
```

| | without the flag | with it |
|---|---:|---:|
| entities booked | 4 (`DRH`, `DRHW`, `RDH`, `RZL`) | **3** |
| accounts | 16 | **12** |
| transactions | 14,042 | **13,785** |
| collapsed as one record captured twice | 999 | **1,256** |
| conflicts, not booked | 1 | **1** |

The two captures of one invoice now collide on txid, which hands them to the
machinery that already resolves a record captured twice: the better capture
is kept, and copies that disagree on the amount charged are reported and left
unbooked. The 257 transactions that go away are the 267 aliased invoices less
the 10 EUR ones the currency rule above rejects; the single conflict is
unchanged, so resolving the alias neither created a conflict nor hid one.

Each booked transaction keeps `record_id` and `declared_entity_code` in its
metadata, because the txid may no longer be the id its document gave it and
that id is what ties the transaction back to a document sealed by sha256 in
its repository's manifest.

Two aliases are refused rather than applied — one that is itself a canonical
code (`DRH`/`DRHW` have been conflated in this corpus before) and one two
entities both claim — and the refusal is printed. Without the flag, the run
prints that no aliases were resolved and what that means: an entity booked
twice inside a clean-looking plan is the failure this exists to stop.

**It cannot retract a booking already made.** A book applied from a plan built
without the map holds those invoices twice, under both txids, in both sets of
accounts. Re-applying with the map adds nothing and removes nothing; the
stale transactions and the four `COMM-DRH-*` accounts stay until someone
deletes them.

`tests/test_commerce_import.py` covers the above and ends with four
cross-repo contract tests over real captured records. The Shopify ones
(`tests/fixtures/commerce_shopify_rzl.json`) run `convert()` into
`build_plan()` and assert the plan is clean and that booked receivable equals
the sum of the documents' own totals. The QuickBooks ones
(`tests/fixtures/commerce_quickbooks_rdh.json`, a real GBP+EUR ledger subset)
do the same and additionally assert that each currency's receivable equals
that currency's own stated totals — a cross-currency leak would still balance
per transaction, so only the per-currency comparison catches it.

### A capture whose repository will not take it

Ten of the corpus's entity repositories refuse writes from the GitHub App, so a
capture for one of them is laid out under `fincosys-core`'s `staging/<repo>/`
exactly as the destination repository. `STAGING_GLOBS` makes a `--repos-root`
scan see those trees; without it the scan reached one directory short of them
and silently left **10,149 records in 9 documents** unbooked, RZL's whole
9,449-order history among them, with nothing in the run saying a history
existed. Each such document is named on its report (`held in : a staging tree,
awaiting placement in <repo>`) and `staged_for` is carried onto every
transaction's metadata, because the basename alone cannot say it: a staged
document and the committed one it becomes have the same filename by
construction. Where two copies are equally complete and equally recent the
committed one wins, but a *later* staged capture still supersedes an earlier
committed one — which is RZL's case exactly.

### What a record states beyond `amounts`, and what each of them changes

A record states more than the amount charged. `financial_status`, `refunded`,
`net_payment` and `cancelled_at` each change what is actually owed, and all of
them are read:

- **A voided record is not booked.** `financial_status` in
  (`VOIDED`, `VOID`, `CANCELLED`, `CANCELED`) means the authorization was
  voided and nothing was ever captured, so booking it would credit revenue and
  raise a receivable for a charge that never happened. The status alone is not
  taken as sufficient: the figures must agree that nothing was received and
  nothing refunded, and a record that contradicts itself is booked and reported
  rather than dropped. Each one is named, not just counted.
- **A stated `refunded` books a reversal of its own**, `COMMERCE:<id>:REFUND`,
  into `COMM-<entity>-REFUNDS` — never a quiet netting of the sale, so the sale
  as issued and the reversal are both in the ledger. It is not decomposed
  across revenue, shipping and tax, because the record does not say how the
  refund split between them and a pro-rata split would invent a figure. A
  refund larger than the sale it reverses is refused and the sale still books.
- **A settled record short of its own total is reported.** On a record whose
  status says it is settled, `net_payment + refunded` less than the amount
  charged is unexplained by the record's own figures. On Shopify that is a
  *return credited against the order with no money returned*, which `refunded`
  does not show at all. These are named, not adjudicated.
- **A better capture that voids a record drops an earlier capture's booking**
  within the run, because a voided record produces no transaction for the
  duplicate resolver to compare against. A weaker capture cannot void a record
  a better one books.

Measured over RZL's 9,449-order Shopify history: 25 voided orders
(GBP 4,710.89) not booked as sales, 17 refunds (GBP 1,330.63) reversed, and
141 orders (GBP 8,586.67) reported settled short.

One limit, stated rather than discovered: a transaction already applied to a
book stays until someone deletes it. Idempotency protects a re-import; it
cannot retract a booking already made.

### An empty capture

A window a producer asked for and that held nothing is a document, not an
absent file — only the producer knows which happened. Such a capture has
`record_count: 0`, `records: []` and `window.complete: true` (complete is about
the span that was read), and it carries the producer's own
`window.capture_note` saying the window was pulled and came back empty.

That note is printed back as `empty window`, because `records 0, booked 0` on
its own reads as a capture that found nothing — the same ambiguity a `report`
document creates, and answered the same way. An empty capture with no note
reads as it always did.

## Placing a document into its entity repository — `commerce_place.py`

`commerce_import.py` reads a `fincosys-commerce-sync/v1` document wherever it
is. `commerce_place.py` decides **where that document belongs**, writes it
there, and seals it by SHA-256 in the repository's own manifest. It is the
step that used to be done by hand — pointing accospace's producer `--out`
straight into an entity checkout and typing the manifest afterwards.

```bash
# dry run (the default): resolve, verify, print what would be written
python3 commerce_place.py <document>... \
    --repos-root ~/fincosys-repos \
    --master-entities ../../../../fincosys-core/data

# write it
python3 commerce_place.py <document>... \
    --repos-root ~/fincosys-repos \
    --master-entities ../../../../fincosys-core/data \
    --note "Placed by the scheduled run of 2026-12-14." --apply

# stage it, for a repository that answers 403 on push
python3 commerce_place.py <document>... \
    --staged-repo ../../../../fincosys-core/staging \
    --repo-name entity-rzl --apply
```

What it writes, per document:

| | |
|---|---|
| the document | `accounting/shopify/raw-json/` or `accounting/qbo/reports/`, by the source it declares, under the producer's own filename |
| the manifest | `integrations/manifests/<date>_<source>_sync.json`, naming every artifact with its sha256, record count and per-key totals |

Four things it refuses, each from a way a document has gone wrong here before:

- **A document that does not book.** Verification is the placement step, not a
  thing to remember before it: every record goes through
  `commerce_import.convert()` first, and a document holding a record whose
  components do not reconcile to its own stated total is not written at all.
- **A destination the evidence does not settle.** `--master-entities`
  cross-checks the document's own `entity.repository` against
  `MASTER_ENTITIES.json`'s `canonical_repo`, and they genuinely disagree about
  one entity in this corpus: RZL's documents all declare
  `fincosys/entity-rzl`, which is the repository that holds them, while the
  registry says `entity-regima-zone-uk`. Either choice writes into a tree the
  other side does not read, so this stops and asks for `--repo-name`, and
  records the disagreement as a manifest `findings` entry when told.
- **A repository that is not checked out.** With `--repos-root` the directory
  must already exist; creating one named after a repository that is not there
  is how a document ends up in a tree nobody commits. `--staged-repo` creates
  it, because that is the point.
- **Different bytes at a path a manifest has already sealed.** A re-run that
  places the same document is a no-op and says so; a changed document at the
  same path stops, because the hash in the manifest is the only
  tamper-evidence these captures have.

**It does not write the sync log.** `integrations/sync-logs/` carries prose
about what a capture *means* — which orders settled, what a zero-record window
says about the ledger as opposed to about the capture — and none of that is
derivable from the document. A tool that generated it would be inventing the
one artifact in the pair that carries judgement. `--finding` is the narrow
exception: a thing the run knows and the document cannot state (a posting
back-dated into a window an earlier capture already called complete, say) goes
on the manifest rather than living only in the log.

`tests/test_commerce_place.py` covers all of it, the refusals above most of
all, and ends with a cross-repo contract test: the same captured document the
importer's contract test books is run through the placement path, so a
document that books must also place or the two halves of this repo's commerce
surface disagree about what is valid.
