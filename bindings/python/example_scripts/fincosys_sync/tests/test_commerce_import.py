#!/usr/bin/env python3

# test_commerce_import.py -- covers commerce_import.py, which turns fincosys
# commerce records (QuickBooks Online / Shopify, schema
# fincosys-commerce-sync/v1) into the account/transaction shapes
# sync_fincosys.py already plans and applies.
#
# The last test in this file is a cross-repo contract test: it feeds a real
# document captured from the Shopify Admin API (checked in at
# tests/fixtures/commerce_shopify_rzl.json, provenance in
# tests/fixtures/README.md) through commerce_import.convert() and then
# through sync_fincosys.build_plan(), and asserts the resulting plan is
# clean -- i.e. that every booked transaction balances and references an
# account the same run created. Pure Python; no built GnuCash needed.

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import commerce_import as ci  # noqa: E402
import sync_fincosys as sf  # noqa: E402

FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "fixtures",
    "commerce_shopify_rzl.json",
)

QBO_FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "fixtures",
    "commerce_quickbooks_rdh.json",
)


def _order(**overrides):
    record = {
        "record_id": "SHOPIFY_RZL_ORDER_10318",
        "record_type": "sales_order",
        "external_id": "13317005050230",
        "document_number": "#10318",
        "issued_at": "2026-08-01T11:36:15Z",
        "financial_status": "PAID",
        "currency": "GBP",
        "counterparty": {"external_id": "755", "name": "Kat Buckley"},
        "amounts": {
            "subtotal": "329.5",
            "discounts": "44.0",
            "shipping": "17.05",
            "tax": "65.9",
            "total": "412.45",
        },
    }
    record.update(overrides)
    return record


def _document(records=None, complete=True, source="shopify"):
    return {
        "schema": "fincosys-commerce-sync/v1",
        "source": source,
        "generated_at": "2026-09-06T00:00:00Z",
        "entity": {"code": "RZL", "legal_name": "Regima Zone Ltd"},
        "window": {
            "from": "2026-08-01",
            "to": "2026-09-04",
            "basis": "created_at",
            "complete": complete,
        },
        "records": [_order()] if records is None else records,
    }


# -- accounts ---------------------------------------------------------------


def test_four_accounts_are_created_for_the_entity():
    accounts, _, _ = ci.convert(_document())

    codes = sorted(a["code"] for a in accounts)
    assert codes == [
        "COMM-RZL-AR",
        "COMM-RZL-REVENUE",
        "COMM-RZL-SHIPPING",
        "COMM-RZL-TAX",
    ]
    by_code = {a["code"]: a for a in accounts}
    assert by_code["COMM-RZL-AR"]["account_type"] == "ASSET"
    assert by_code["COMM-RZL-REVENUE"]["account_type"] == "INCOME"
    assert by_code["COMM-RZL-TAX"]["account_type"] == "LIABILITY"
    assert by_code["COMM-RZL-AR"]["currency"] == "GBP"


def test_no_accounts_are_created_when_nothing_books():
    accounts, transactions, _ = ci.convert(_document(records=[]))

    assert accounts == []
    assert transactions == []


def test_accounts_are_merged_across_documents(tmp_path):
    paths = []
    for name in ("a.json", "b.json"):
        path = tmp_path / name
        path.write_text(json.dumps(_document()))
        paths.append(str(path))

    accounts, transactions, reports, _, duplicates = ci.convert_paths(paths)

    assert len(accounts) == 4
    assert len(reports) == 2
    # The same record captured in two documents books once. Booking it twice
    # double-counts the sale, and sync_fincosys would reject the plan for
    # duplicate txids anyway -- the two copies agree, so the better capture
    # is kept and the supersession is reported rather than being silent.
    assert len(transactions) == 1
    assert len(duplicates["superseded"]) == 1
    assert duplicates["conflicts"] == []


# -- booking ----------------------------------------------------------------


def test_an_order_books_as_balanced_double_entry():
    _, transactions, _ = ci.convert(_document())

    txn = transactions[0]
    assert txn["txid"] == "COMMERCE:SHOPIFY_RZL_ORDER_10318"
    assert txn["date"] == "2026-08-01"
    assert txn["entity_code"] == "RZL"
    assert abs(sum(s["amount"] for s in txn["splits"])) < sf.BALANCE_TOLERANCE

    by_account = {s["account_code"]: s["amount"] for s in txn["splits"]}
    assert by_account["COMM-RZL-AR"] == pytest.approx(412.45)
    assert by_account["COMM-RZL-REVENUE"] == pytest.approx(-329.5)
    assert by_account["COMM-RZL-SHIPPING"] == pytest.approx(-17.05)
    assert by_account["COMM-RZL-TAX"] == pytest.approx(-65.9)


def test_zero_components_are_not_booked_as_empty_splits():
    order = _order(amounts={"subtotal": "100.0", "shipping": "0.0",
                            "tax": "0.0", "total": "100.0"})
    _, transactions, _ = ci.convert(_document([order]))

    codes = {s["account_code"] for s in transactions[0]["splits"]}
    assert codes == {"COMM-RZL-AR", "COMM-RZL-REVENUE"}


def test_a_quickbooks_invoice_derives_its_net_from_total_less_tax():
    """QBO states a total and its tax but no subtotal; the net is the
    residual, which is exactly the figure revenue would otherwise miss."""
    invoice = {
        "record_id": "QBO_RZL_INVOICE_27545",
        "record_type": "sales_invoice",
        "document_number": "#2315",
        "issued_at": "2020-03-25",
        "currency": "GBP",
        "amounts": {"total": "120.00", "tax": "20.00", "balance": "0.00"},
    }
    _, transactions, report = ci.convert(_document([invoice], source="quickbooks"))

    by_account = {s["account_code"]: s["amount"] for s in transactions[0]["splits"]}
    assert by_account["COMM-RZL-AR"] == pytest.approx(120.0)
    assert by_account["COMM-RZL-REVENUE"] == pytest.approx(-100.0)
    assert by_account["COMM-RZL-TAX"] == pytest.approx(-20.0)
    assert report["rejected"] == []


def test_metadata_carries_provenance_and_counterparty():
    _, transactions, _ = ci.convert(_document(), source_path="/x/orders.json")

    meta = transactions[0]["metadata"]
    assert meta["commerce_source"] == "shopify"
    assert meta["document_number"] == "#10318"
    assert meta["counterparty_name"] == "Kat Buckley"
    assert meta["capture_status"] == "complete"
    assert meta["source_document"] == "orders.json"


def test_partial_capture_is_marked_on_every_transaction():
    _, transactions, report = ci.convert(_document(complete=False))

    assert report["capture_status"] == "partial"
    assert transactions[0]["metadata"]["capture_status"] == "partial"


def test_txids_are_namespaced_so_they_cannot_collide_with_bank_feeds():
    _, transactions, _ = ci.convert(_document())

    assert transactions[0]["txid"].startswith("COMMERCE:")


# -- tax basis --------------------------------------------------------------


def _inclusive_order(**overrides):
    """A VAT-inclusive order: the tax sits inside the stated subtotal.

    120.00 of goods containing 20.00 of VAT, plus 10.00 of shipping, is a
    132.00 (not 152.00) document. Modelled on the pre-2018 RegimA Zone
    orders that accospace's Shopify normalizer stamps as inclusive.
    """
    return _order(
        tax_basis="inclusive",
        amounts={
            "subtotal": "120.00",
            "shipping": "12.00",
            "tax": "20.00",
            "total": "132.00",
        },
        **overrides
    )


def test_an_inclusive_record_books_revenue_net_of_the_tax_it_contains():
    _, transactions, report = ci.convert(_document([_inclusive_order()]))

    assert report["rejected"] == []
    txn = transactions[0]
    by_account = {s["account_code"]: s["amount"] for s in txn["splits"]}
    assert by_account["COMM-RZL-AR"] == pytest.approx(132.0)
    # 120.00 subtotal less the 20.00 VAT it contains.
    assert by_account["COMM-RZL-REVENUE"] == pytest.approx(-100.0)
    assert by_account["COMM-RZL-SHIPPING"] == pytest.approx(-12.0)
    assert by_account["COMM-RZL-TAX"] == pytest.approx(-20.0)
    assert abs(sum(s["amount"] for s in txn["splits"])) < sf.BALANCE_TOLERANCE


def test_an_inclusive_record_is_not_rejected_by_the_exclusive_identity():
    """The regression this basis support exists for.

    Read as exclusive, an inclusive record misses its own total by exactly
    the contained tax and is rejected -- the order goes missing from the
    book rather than booking wrong.
    """
    _, transactions, report = ci.convert(_document([_inclusive_order()]))

    assert len(transactions) == 1
    assert report["booked"] == 1


def test_an_inclusive_invoice_without_a_subtotal_derives_it_from_the_total():
    """QBO states no subtotal; on an inclusive record the tax is not added
    on top, so it is not deducted to get the residual either."""
    invoice = {
        "record_id": "QBO_RZL_INVOICE_991",
        "record_type": "sales_invoice",
        "issued_at": "2017-06-01",
        "currency": "GBP",
        "tax_basis": "inclusive",
        "amounts": {"total": "120.00", "tax": "20.00", "balance": "0.00"},
    }
    _, transactions, report = ci.convert(_document([invoice], source="quickbooks"))

    assert report["rejected"] == []
    by_account = {s["account_code"]: s["amount"] for s in transactions[0]["splits"]}
    assert by_account["COMM-RZL-AR"] == pytest.approx(120.0)
    assert by_account["COMM-RZL-REVENUE"] == pytest.approx(-100.0)
    assert by_account["COMM-RZL-TAX"] == pytest.approx(-20.0)


def test_an_absent_tax_basis_is_read_as_exclusive():
    """Documents written before the field existed omit it, and were
    exclusive. Nothing about how they book may change."""
    _, transactions, report = ci.convert(_document())

    assert "tax_basis" not in _order()
    assert report["tax_bases"] == {"exclusive": 1}
    by_account = {s["account_code"]: s["amount"] for s in transactions[0]["splits"]}
    assert by_account["COMM-RZL-REVENUE"] == pytest.approx(-329.5)


def test_the_report_counts_records_by_tax_basis():
    inclusive = _inclusive_order(record_id="SHOPIFY_RZL_ORDER_9001")
    _, _, report = ci.convert(_document([_order(), inclusive]))

    assert report["tax_bases"] == {"exclusive": 1, "inclusive": 1}


def test_metadata_carries_the_tax_basis_a_transaction_was_booked_on():
    _, transactions, _ = ci.convert(_document([_inclusive_order()]))

    assert transactions[0]["metadata"]["tax_basis"] == "inclusive"


def test_an_unrecognized_tax_basis_is_rejected_not_guessed():
    """The two bases differ by the whole tax, so a guess is a wrong ledger."""
    order = _order(tax_basis="net_of_vat")
    _, transactions, report = ci.convert(_document([order]))

    assert transactions == []
    assert "unrecognized tax_basis" in report["rejected"][0]["reason"]


def test_an_inclusive_record_whose_tax_exceeds_its_subtotal_is_rejected():
    order = _order(tax_basis="inclusive", amounts={
        "subtotal": "20.00", "shipping": "0.0", "tax": "50.00", "total": "20.00",
    })
    _, transactions, report = ci.convert(_document([order]))

    assert transactions == []
    assert "negative" in report["rejected"][0]["reason"]


def test_an_exclusive_record_mislabelled_inclusive_still_has_to_reconcile():
    """Mislabelling is not silently absorbed: the stated total no longer
    matches the components under the declared basis, so it is reported."""
    order = _order(tax_basis="inclusive")  # totals state tax on top
    _, transactions, report = ci.convert(_document([order]))

    assert transactions == []
    rejection = report["rejected"][0]
    assert "inclusive tax basis" in rejection["reason"]
    assert rejection["discrepancy"] == pytest.approx(65.9)


# -- what must not be booked ------------------------------------------------


def test_aggregate_records_are_skipped_not_booked():
    """Period and product totals restate the same revenue as the orders.

    Booking them alongside would double- and triple-count every sale.
    """
    records = [
        _order(),
        {
            "record_id": "SHOPIFY_RZL_PERIOD_2026-08",
            "record_type": "sales_period",
            "period": "2026-08",
            "currency": "GBP",
            "amounts": {"total_sales": "27788.24"},
        },
        {
            "record_id": "SHOPIFY_RZL_PRODUCT_X",
            "record_type": "product_sales_summary",
            "product_title": "Derma Zest - 140ml",
            "currency": "GBP",
            "amounts": {"gross_sales": "27334.92"},
        },
    ]
    _, transactions, report = ci.convert(_document(records))

    assert len(transactions) == 1
    assert report["booked"] == 1
    assert report["skipped_aggregates"] == 2
    assert report["rejected"] == []


def test_a_record_whose_components_do_not_reconcile_is_rejected_not_plugged():
    broken = _order(amounts={
        "subtotal": "100.0", "shipping": "0.0", "tax": "10.0", "total": "999.0",
    })
    _, transactions, report = ci.convert(_document([broken]))

    assert transactions == []
    assert len(report["rejected"]) == 1
    rejection = report["rejected"][0]
    assert "reconcile" in rejection["reason"]
    assert rejection["discrepancy"] == pytest.approx(889.0)


def _splits_by_suffix(transaction):
    return {
        split["account_code"].rsplit("-", 1)[-1]: split["amount"]
        for split in transaction["splits"]
    }


def test_a_vat_inclusive_record_is_booked_not_rejected():
    """#1004's shape: total == subtotal + shipping, VAT inside the subtotal."""
    order = _order(
        record_id="SHOPIFY_RZL_ORDER_1004",
        tax_basis="inclusive",
        amounts={
            "subtotal": "22.42", "shipping": "10.0", "tax": "1.24", "total": "32.42",
        },
    )
    _, transactions, report = ci.convert(_document([order]))

    assert report["rejected"] == []
    assert len(transactions) == 1


def test_a_vat_inclusive_record_books_revenue_net_of_the_contained_tax():
    order = _order(
        tax_basis="inclusive",
        amounts={
            "subtotal": "22.42", "shipping": "10.0", "tax": "1.24", "total": "32.42",
        },
    )
    _, transactions, _ = ci.convert(_document([order]))
    splits = _splits_by_suffix(transactions[0])

    # 22.42 stated, of which 1.24 is VAT -> 21.18 of revenue.
    assert splits["REVENUE"] == pytest.approx(-21.18)
    assert splits["TAX"] == pytest.approx(-1.24)
    assert splits["SHIPPING"] == pytest.approx(-10.0)
    assert splits["AR"] == pytest.approx(32.42)


def test_a_vat_inclusive_record_still_balances():
    order = _order(
        tax_basis="inclusive",
        amounts={
            "subtotal": "22.42", "shipping": "10.0", "tax": "1.24", "total": "32.42",
        },
    )
    _, transactions, _ = ci.convert(_document([order]))

    assert sum(split["amount"] for split in transactions[0]["splits"]) == pytest.approx(0.0)


def test_an_absent_tax_basis_is_treated_as_exclusive():
    """Every document written before the basis existed omits the field."""
    order = _order(amounts={
        "subtotal": "100.0", "shipping": "0.0", "tax": "20.0", "total": "120.0",
    })
    order.pop("tax_basis", None)
    _, transactions, report = ci.convert(_document([order]))
    splits = _splits_by_suffix(transactions[0])

    assert report["rejected"] == []
    assert splits["REVENUE"] == pytest.approx(-100.0)


def test_an_inclusive_record_that_still_does_not_reconcile_is_rejected():
    """The basis explains a specific shape, and must not excuse every gap."""
    broken = _order(
        tax_basis="inclusive",
        amounts={
            "subtotal": "22.42", "shipping": "10.0", "tax": "1.24", "total": "999.0",
        },
    )
    _, transactions, report = ci.convert(_document([broken]))

    assert transactions == []
    assert len(report["rejected"]) == 1
    assert "reconcile" in report["rejected"][0]["reason"]


def test_per_line_tax_rounding_is_tolerated():
    """Sources round tax per line; an exact equality test would reject
    records that are correct as issued."""
    order = _order(amounts={
        "subtotal": "100.0", "shipping": "0.0", "tax": "20.0", "total": "120.004",
    })
    _, transactions, report = ci.convert(_document([order]))

    assert len(transactions) == 1
    assert report["rejected"] == []


def test_an_unrecognized_record_type_is_reported():
    _, transactions, report = ci.convert(
        _document([{"record_id": "X", "record_type": "refund_note"}])
    )

    assert transactions == []
    assert "unrecognized record_type" in report["rejected"][0]["reason"]


def test_a_record_without_an_id_is_rejected():
    order = _order()
    del order["record_id"]
    _, transactions, report = ci.convert(_document([order]))

    assert transactions == []
    assert "idempotent" in report["rejected"][0]["reason"]


def test_mixed_currencies_raise_a_warning():
    other = _order(record_id="SHOPIFY_RZL_ORDER_10319", currency="USD")
    _, _, report = ci.convert(_document([_order(), other]))

    assert report["currencies"] == ["GBP", "USD"]
    assert report["warnings"]
    assert "mixes currencies" in report["warnings"][0]


# -- document validation ----------------------------------------------------


def test_a_document_with_the_wrong_schema_is_refused(tmp_path):
    path = tmp_path / "raw.json"
    path.write_text(json.dumps({"schema": "something-else/v1"}))

    with pytest.raises(ValueError, match="expected schema"):
        ci.load_commerce_document(str(path))


def test_a_document_without_an_entity_code_is_refused(tmp_path):
    document = _document()
    document["entity"] = {}
    path = tmp_path / "d.json"
    path.write_text(json.dumps(document))

    with pytest.raises(ValueError, match="entity.code"):
        ci.load_commerce_document(str(path))


# -- CLI --------------------------------------------------------------------


def test_main_writes_a_feed_sync_fincosys_can_read(tmp_path, capsys):
    document = tmp_path / "orders.json"
    document.write_text(json.dumps(_document()))
    out = tmp_path / "feed" / "commerce_feed.json"

    assert ci.main([str(document), "--out", str(out)]) == 0

    accounts, transactions = sf.load_feed(str(out))
    assert len(accounts) == 4
    assert len(transactions) == 1
    assert "skipped aggregates" in capsys.readouterr().out


def test_main_reports_a_bad_document_without_a_traceback(tmp_path, capsys):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"schema": "nope"}))

    assert ci.main([str(path)]) == 1
    assert "error:" in capsys.readouterr().err


# -- cross-repo contract test against real captured records -----------------


@pytest.mark.skipif(
    not os.path.exists(FIXTURE_PATH), reason="commerce fixture not present"
)
def test_real_shopify_records_produce_a_clean_sync_plan():
    document = ci.load_commerce_document(FIXTURE_PATH)
    accounts, transactions, report = ci.convert(document, source_path=FIXTURE_PATH)

    # Everything in this capture is bookable and reconciles.
    assert report["rejected"] == []
    assert report["booked"] == report["records_total"]
    assert report["booked"] > 0

    plan = sf.build_plan(accounts, transactions, source="commerce-fixture")

    assert plan["validation"]["is_clean"], plan["validation"]
    assert plan["validation"]["unbalanced_transactions"] == []
    assert plan["validation"]["unknown_account_refs"] == []
    assert plan["validation"]["duplicate_txids"] == []
    assert plan["validation"]["ok_transaction_count"] == len(transactions)


@pytest.mark.skipif(
    not os.path.exists(FIXTURE_PATH), reason="commerce fixture not present"
)
def test_real_records_book_revenue_matching_the_documents_own_totals():
    """The booked revenue+shipping+tax must equal the sum of order totals.

    This is the check that would catch a sign error or a dropped component
    silently shrinking recognized revenue.
    """
    document = ci.load_commerce_document(FIXTURE_PATH)
    _, transactions, _ = ci.convert(document)

    booked_receivable = sum(
        s["amount"]
        for t in transactions
        for s in t["splits"]
        if s["account_code"] == "COMM-RZL-AR"
    )
    document_totals = sum(
        float(r["amounts"]["total"])
        for r in document["records"]
        if r["record_type"] in ci.BOOKABLE_RECORD_TYPES
    )

    assert booked_receivable == pytest.approx(document_totals, abs=0.01)


# ---------------------------------------------------------------------------
# Ecosystem-sync input: accospace's hypergraph export carries commerce records
# in a `commerce` section. That is this repository's real integration surface
# with accospace -- the same document already carries organizations and
# cognitive atoms -- and until the section existed the ecosystem path carried
# no sales at all.
# ---------------------------------------------------------------------------


def _ecosystem_document(records_by_entity=None, counterparties=None):
    return {
        "schema": "fincosys-ecosystem-sync/v1",
        "source": "fincosys-atomspace-builder",
        "generated_at": "2026-09-22T00:00:00Z",
        "organizations": [],
        "atoms": [],
        "links": [],
        "commerce": {
            "record_schema": "fincosys-commerce-sync/v1",
            "records_by_entity": records_by_entity
            if records_by_entity is not None
            else {"RZL": [_ecosystem_record()]},
            "counterparties": counterparties
            if counterparties is not None
            else [
                {
                    "id": "COMM_PARTY_SHOPIFY_7554686779459",
                    "name": "Kat Buckley",
                    "external_id": "7554686779459",
                    "country": "GB",
                    "source": "shopify",
                }
            ],
        },
    }


def _ecosystem_record(**overrides):
    record = {
        "record_id": "SHOPIFY_RZL_ORDER_10318",
        "record_type": "sales_order",
        "external_id": "13317005050230",
        "document_number": "#10318",
        "issued_at": "2026-08-01T11:36:15Z",
        "currency": "GBP",
        "source": "shopify",
        "capture_status": "complete",
        "counterparty_ref": "COMM_PARTY_SHOPIFY_7554686779459",
        "amounts": {
            "subtotal": "329.5",
            "shipping": "17.05",
            "tax": "65.9",
            "total": "412.45",
        },
    }
    record.update(overrides)
    return record


# -- mixed currencies -------------------------------------------------------
#
# Every account commerce_import creates is single-currency, so a document
# stating more than one has no single right set of accounts. The default is
# to book only the primary currency and reject the rest, because the
# alternative -- booking a EUR total into a GBP receivable -- puts a wrong
# number in the ledger that no later reconciliation can distinguish from a
# real balance.


def _eur_order(**overrides):
    record = _order(
        record_id="SHOPIFY_RZL_ORDER_10319",
        document_number="#10319",
        currency="EUR",
        amounts={
            "subtotal": "100.0",
            "discounts": "0.0",
            "shipping": "10.0",
            "tax": "20.0",
            "total": "130.0",
        },
    )
    record.update(overrides)
    return record


def test_ecosystem_sync_expands_into_one_document_per_entity():
    documents = ci.documents_from_ecosystem_sync(
        _ecosystem_document(
            records_by_entity={
                "RZL": [_ecosystem_record()],
                "DRH": [
                    _ecosystem_record(
                        record_id="QBO_DRH_INVOICE_1",
                        record_type="sales_invoice",
                        counterparty_ref=None,
                        source="quickbooks",
                    )
                ],
            },
            counterparties=[],
        )
    )

    assert [d["entity"]["code"] for d in documents] == ["DRH", "RZL"]
    assert all(d["schema"] == ci.SCHEMA for d in documents)
    # The converter books per entity, so an entity's records must not be
    # split across two documents.
    assert [len(d["records"]) for d in documents] == [1, 1]


def test_ecosystem_sync_rehydrates_the_referenced_counterparty():
    """Counterparties are carried once and referenced, not inlined.

    A customer appears on many documents; the reference has to be resolved
    back onto each record or the booked transaction loses who it was with.
    """
    documents = ci.documents_from_ecosystem_sync(_ecosystem_document())

    record = documents[0]["records"][0]
    assert record["counterparty"]["name"] == "Kat Buckley"
    assert record["counterparty"]["external_id"] == "7554686779459"
    assert "counterparty_ref" not in record


def test_ecosystem_sync_books_through_the_same_converter():
    documents = ci.documents_from_ecosystem_sync(_ecosystem_document())
    accounts, transactions, report = ci.convert(documents[0])

    assert report["booked"] == 1
    assert report["rejected"] == []
    assert len(accounts) == 4
    total = sum(round(float(s["amount"]), 2) for s in transactions[0]["splits"])
    assert abs(total) <= sf.BALANCE_TOLERANCE


def test_one_partial_record_makes_the_whole_rebuilt_document_partial():
    """Capture status is per record there and per document here.

    Marking the document complete because most of its records were would
    state, of a set containing a known-partial capture, that it is the
    entity's full ledger.
    """
    documents = ci.documents_from_ecosystem_sync(
        _ecosystem_document(
            records_by_entity={
                "RZL": [
                    _ecosystem_record(),
                    _ecosystem_record(
                        record_id="SHOPIFY_RZL_ORDER_10319",
                        capture_status="partial",
                    ),
                ]
            }
        )
    )

    assert documents[0]["window"]["complete"] is False


def test_tax_basis_survives_into_the_booking():
    """A VAT-inclusive record read as exclusive is rejected, not booked.

    accospace used to drop tax_basis when loading a record into the
    hypergraph, so the three VAT-inclusive orders in the RegimA Zone store's
    history came back out looking exclusive and failed the identity check.
    """
    documents = ci.documents_from_ecosystem_sync(
        _ecosystem_document(
            records_by_entity={
                "RZL": [
                    _ecosystem_record(
                        record_id="SHOPIFY_RZL_ORDER_1004",
                        tax_basis="inclusive",
                        amounts={
                            "subtotal": "24.21",
                            "shipping": "0.0",
                            "tax": "4.03",
                            "total": "24.21",
                        },
                    )
                ]
            }
        )
    )
    _, transactions, report = ci.convert(documents[0])

    assert report["rejected"] == []
    assert report["booked"] == 1
    # Revenue is credited net of the tax the subtotal contains.
    revenue = [
        s for s in transactions[0]["splits"] if s["account_code"].endswith("REVENUE")
    ][0]
    assert round(float(revenue["amount"]), 2) == -20.18


def test_an_empty_entity_code_is_refused_rather_than_attributed():
    with pytest.raises(ValueError) as excinfo:
        ci.documents_from_ecosystem_sync(
            _ecosystem_document(records_by_entity={"": [_ecosystem_record()]})
        )
    assert "cannot be attributed" in str(excinfo.value)


def test_a_document_with_no_commerce_section_yields_nothing():
    """An older accospace export predates the section; that is not an error."""
    assert ci.documents_from_ecosystem_sync({"schema": "fincosys-ecosystem-sync/v1"}) == []


def test_load_documents_dispatches_on_schema(tmp_path):
    eco = tmp_path / "eco.json"
    eco.write_text(json.dumps(_ecosystem_document()))
    loaded = ci.load_documents(str(eco))
    assert len(loaded) == 1
    document, label = loaded[0]
    assert document["schema"] == ci.SCHEMA
    # The label still names where the records came from.
    assert label.endswith("#RZL")

    commerce = tmp_path / "commerce.json"
    commerce.write_text(json.dumps(_document()))
    loaded = ci.load_documents(str(commerce))
    assert len(loaded) == 1
    assert loaded[0][1] == str(commerce)


def test_a_malformed_commerce_document_still_names_its_file(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema": "something-else/v1"}))
    with pytest.raises(ValueError) as excinfo:
        ci.load_documents(str(bad))
    assert "bad.json" in str(excinfo.value)


# ---------------------------------------------------------------------------
# --repos-root discovery. The corpus is 40-odd repositories; a capture named
# by hand is a capture that can be left out without anyone noticing.
# ---------------------------------------------------------------------------


def _entity_repo(root, name, relative, document):
    path = root / name / os.path.dirname(relative)
    path.mkdir(parents=True, exist_ok=True)
    target = root / name / relative
    target.write_text(json.dumps(document))
    return target


def test_discovery_finds_documents_across_entity_repos(tmp_path):
    _entity_repo(tmp_path, "entity-rzl",
                 "accounting/shopify/raw-json/orders.json", _document())
    _entity_repo(tmp_path, "entity-rzl",
                 "accounting/shopify/reports/ledger.json", _document())
    _entity_repo(tmp_path, "entity-drh",
                 "accounting/qbo/reports/invoices.json", _document())

    found, skipped = ci.discover_documents(str(tmp_path))

    assert len(found) == 3
    assert skipped == []
    assert any("entity-drh" in p for p in found)
    assert any("reports" in p for p in found)


def test_discovery_skips_files_that_are_not_this_scripts_input(tmp_path):
    """The canonical paths also hold raw provider exports and manifests.

    Those are not commerce documents and not errors either -- they are
    simply not input, so they are skipped rather than reported as failures.
    """
    _entity_repo(tmp_path, "entity-rzl",
                 "accounting/shopify/raw-json/orders.json", _document())
    _entity_repo(tmp_path, "entity-rzl",
                 "accounting/shopify/reports/manifest.json",
                 {"schema": "fincosys-commerce-sync-manifest/v1"})
    (tmp_path / "entity-rzl" / "accounting" / "shopify" / "raw-json"
     / "notjson.json").write_text("{{{ not json")

    found, _ = ci.discover_documents(str(tmp_path))

    assert len(found) == 1
    assert found[0].endswith("orders.json")


def test_discovery_finds_an_ecosystem_sync_document_too(tmp_path):
    _entity_repo(tmp_path, "entity-rzl",
                 "accounting/shopify/reports/eco.json", _ecosystem_document())
    found, _ = ci.discover_documents(str(tmp_path))
    assert len(found) == 1


def test_discovery_on_a_missing_root_is_an_error(tmp_path):
    with pytest.raises(ValueError):
        ci.discover_documents(str(tmp_path / "nope"))


def test_convert_paths_reports_each_entity_separately(tmp_path):
    eco = tmp_path / "eco.json"
    eco.write_text(json.dumps(_ecosystem_document(
        records_by_entity={
            "RZL": [_ecosystem_record()],
            "DRH": [_ecosystem_record(record_id="QBO_DRH_INVOICE_1",
                                      record_type="sales_invoice",
                                      counterparty_ref=None)],
        },
        counterparties=[],
    )))

    accounts, transactions, reports, failures, dups = ci.convert_paths([str(eco)])
    assert failures == []
    assert dups["conflicts"] == []

    assert len(reports) == 2
    assert {r["entity_code"] for r in reports} == {"RZL", "DRH"}
    # Four accounts per entity, and they must not be merged across entities.
    assert len(accounts) == 8
    assert len(transactions) == 2


# ---------------------------------------------------------------------------
# Supersession. The corpus keeps dated captures side by side, so scanning it
# finds the same record twice -- RZL's Shopify history holds both the
# 109-order window of 2026-09-06 and the 9,449-order capture that superseded
# it. Booking both double-counts the sale.
# ---------------------------------------------------------------------------


def _capture(tmp_path, name, *, complete, generated_at, subtotal="329.5"):
    """One capture of one record.

    The amounts are varied through `subtotal` and kept internally
    reconciling, because a copy that fails the identity check is rejected
    before it can ever become a competing transaction -- which is not the
    situation these tests are about.
    """
    net = float(subtotal)
    shipping, tax = 17.05, round(net * 0.2, 2)
    document = _document(complete=complete)
    document["generated_at"] = generated_at
    document["records"][0]["amounts"] = {
        "subtotal": "{:.2f}".format(net),
        "shipping": "{:.2f}".format(shipping),
        "tax": "{:.2f}".format(tax),
        "total": "{:.2f}".format(net + shipping + tax),
    }
    path = tmp_path / name
    path.write_text(json.dumps(document))
    return str(path)


def test_the_more_complete_capture_wins(tmp_path):
    partial = _capture(tmp_path, "window.json", complete=False,
                       generated_at="2026-09-22T00:00:00Z")
    full = _capture(tmp_path, "history.json", complete=True,
                    generated_at="2026-09-06T00:00:00Z")

    _, transactions, _, _, duplicates = ci.convert_paths([partial, full])

    assert len(transactions) == 1
    # Complete beats partial even though the partial capture is newer: a
    # window covering the entity's history is the better authority.
    assert duplicates["superseded"][0]["kept"] == full
    assert duplicates["superseded"][0]["dropped"] == [partial]


def test_among_equal_captures_the_later_one_wins(tmp_path):
    older = _capture(tmp_path, "older.json", complete=True,
                     generated_at="2026-09-06T00:00:00Z")
    newer = _capture(tmp_path, "newer.json", complete=True,
                     generated_at="2026-09-22T00:00:00Z")

    _, transactions, _, _, duplicates = ci.convert_paths([older, newer])

    assert len(transactions) == 1
    assert duplicates["superseded"][0]["kept"] == newer


def test_two_captures_that_disagree_are_a_conflict_and_neither_books(tmp_path):
    """Picking one would answer a question about the evidence silently.

    This is the rule the statement corpus already follows: two extracts of
    one statement whose figures disagree are left flagged, not filed away as
    a duplicate.
    """
    a = _capture(tmp_path, "a.json", complete=True,
                 generated_at="2026-09-06T00:00:00Z", subtotal="329.5")
    b = _capture(tmp_path, "b.json", complete=True,
                 generated_at="2026-09-22T00:00:00Z", subtotal="800.00")

    _, transactions, _, _, duplicates = ci.convert_paths([a, b])

    assert transactions == []
    assert duplicates["superseded"] == []
    assert len(duplicates["conflicts"]) == 1
    assert duplicates["conflicts"][0]["sources"] == sorted([a, b])


def test_a_conflict_is_not_resolved_by_preferring_the_newer_capture(tmp_path):
    """A newer capture is a better *capture*, not a licence to overwrite.

    Supersession applies where the copies agree. Where they disagree the
    recency rule must not kick in, or a conflict silently becomes a
    supersession and the disagreement is never seen.
    """
    old_complete = _capture(tmp_path, "old.json", complete=True,
                            generated_at="2026-01-01T00:00:00Z",
                            subtotal="100.00")
    new_partial = _capture(tmp_path, "new.json", complete=False,
                           generated_at="2026-09-22T00:00:00Z",
                           subtotal="200.00")

    _, transactions, _, _, duplicates = ci.convert_paths(
        [old_complete, new_partial])

    assert transactions == []
    assert len(duplicates["conflicts"]) == 1


def test_distinct_records_are_not_collapsed(tmp_path):
    first = _document()
    second = _document(records=[_order(record_id="SHOPIFY_RZL_ORDER_10319")])
    paths = []
    for name, document in (("a.json", first), ("b.json", second)):
        path = tmp_path / name
        path.write_text(json.dumps(document))
        paths.append(str(path))

    _, transactions, _, _, duplicates = ci.convert_paths(paths)

    assert len(transactions) == 2
    assert duplicates["superseded"] == []
    assert duplicates["conflicts"] == []


def test_same_amount_different_decomposition_is_supersession_not_conflict(tmp_path):
    """Two captures of one invoice routinely differ in detail, not in figures.

    RZL's QuickBooks invoices are held both ways in the corpus: the
    2026-09-06 export states total, tax and balance only; the 2026-09-07 one
    adds subtotal, shipping and discounts. All 1,000 overlapping invoices
    agree on every stated figure. Treating the extra detail as a conflict
    would refuse to book a thousand real invoices over a disagreement that
    does not exist.
    """
    coarse = _document(complete=True)
    coarse["generated_at"] = "2026-09-06T00:00:00Z"
    coarse["records"][0]["amounts"] = {
        "subtotal": "394.55", "shipping": "0.00", "tax": "17.90",
        "total": "412.45",
    }
    fine = _document(complete=True)
    fine["generated_at"] = "2026-09-07T00:00:00Z"
    fine["records"][0]["amounts"] = {
        "subtotal": "329.50", "shipping": "65.05", "tax": "17.90",
        "total": "412.45",
    }

    paths = []
    for name, document in (("coarse.json", coarse), ("fine.json", fine)):
        path = tmp_path / name
        path.write_text(json.dumps(document))
        paths.append(str(path))

    _, transactions, _, _, duplicates = ci.convert_paths(paths)

    assert duplicates["conflicts"] == []
    assert len(duplicates["superseded"]) == 1
    assert len(transactions) == 1
    # Both charge 412.45; that is what had to agree.
    debit = sum(
        round(float(s["amount"]), 2)
        for s in transactions[0]["splits"]
        if float(s["amount"]) > 0
    )
    assert debit == 412.45


def test_the_better_decomposed_copy_wins_even_if_it_is_older(tmp_path):
    """Detail breaks the tie before recency.

    A sale booked across revenue, shipping and tax is a better record than
    the same sale booked to one account, whatever the capture dates.
    """
    detailed_old = _document(complete=True)
    detailed_old["generated_at"] = "2026-01-01T00:00:00Z"
    detailed_old["records"][0]["amounts"] = {
        "subtotal": "329.50", "shipping": "17.05", "tax": "65.90",
        "total": "412.45",
    }
    coarse_new = _document(complete=True)
    coarse_new["generated_at"] = "2026-09-22T00:00:00Z"
    coarse_new["records"][0]["amounts"] = {
        "subtotal": "412.45", "shipping": "0.00", "tax": "0.00",
        "total": "412.45",
    }

    paths = []
    for name, document in (("old.json", detailed_old), ("new.json", coarse_new)):
        path = tmp_path / name
        path.write_text(json.dumps(document))
        paths.append(str(path))

    _, transactions, _, _, duplicates = ci.convert_paths(paths)

    assert len(transactions) == 1
    assert duplicates["superseded"][0]["kept"].endswith("old.json")
    assert len(transactions[0]["splits"]) == 4


def test_an_estimate_is_skipped_as_a_quote_not_rejected_as_unrecognized():
    """An estimate is a quote, not a sale, and not a broken record either.

    Booking one credits revenue for a transaction that may never happen, and
    if it does happen the invoice raised against it books the same revenue
    again. Reporting it as an unrecognized record_type reads as a fault in
    the capture; entity-rzl holds 38 perfectly good estimates.
    """
    document = _document(records=[
        _order(record_id="QBO_RZL_ESTIMATE_1", record_type="sales_estimate")
    ])

    _, transactions, report = ci.convert(document)

    assert transactions == []
    assert report["rejected"] == []
    assert report["skipped_not_bookable"] == 1
    assert report["booked"] == 0


def test_a_genuinely_unknown_record_type_is_still_rejected():
    document = _document(records=[
        _order(record_id="X", record_type="something_new")
    ])

    _, _, report = ci.convert(document)

    assert len(report["rejected"]) == 1
    assert "unrecognized record_type" in report["rejected"][0]["reason"]


def test_a_foreign_currency_record_is_rejected_rather_than_misbooked():
    _, transactions, report = ci.convert(_document([_order(), _eur_order()]))

    assert [t["txid"] for t in transactions] == ["COMMERCE:SHOPIFY_RZL_ORDER_10318"]
    assert len(report["rejected"]) == 1
    rejection = report["rejected"][0]
    assert rejection["record_id"] == "SHOPIFY_RZL_ORDER_10319"
    assert rejection["currency"] == "EUR"
    assert rejection["primary_currency"] == "GBP"
    assert report["booked_currencies"] == ["GBP"]


def test_no_foreign_currency_account_is_created_when_the_record_is_rejected():
    """A rejected record must not leave an empty account behind in the plan."""
    accounts, _, _ = ci.convert(_document([_order(), _eur_order()]))

    assert all("EUR" not in a["code"] for a in accounts)
    assert {a["currency"] for a in accounts} == {"GBP"}


def test_per_currency_accounts_books_the_foreign_record_into_its_own_accounts():
    accounts, transactions, report = ci.convert(
        _document([_order(), _eur_order()]), per_currency_accounts=True
    )

    assert report["rejected"] == []
    assert report["booked"] == 2
    assert report["booked_currencies"] == ["EUR", "GBP"]

    by_code = {a["code"]: a for a in accounts}
    # The primary currency keeps the codes it always had, so a book already
    # imported from a single-currency document still matches.
    assert by_code["COMM-RZL-AR"]["currency"] == "GBP"
    assert by_code["COMM-RZL-EUR-AR"]["currency"] == "EUR"

    eur_txn = next(t for t in transactions if t["currency"] == "EUR")
    assert all(s["account_code"].startswith("COMM-RZL-EUR-")
               for s in eur_txn["splits"])
    gbp_txn = next(t for t in transactions if t["currency"] == "GBP")
    assert all("EUR" not in s["account_code"] for s in gbp_txn["splits"])


def test_a_single_currency_document_is_unaffected_by_the_flag():
    """--per-currency-accounts must not rename a single-currency document's
    accounts, or re-importing one would duplicate every account in the book."""
    plain = ci.convert(_document())
    scoped = ci.convert(_document(), per_currency_accounts=True)

    assert [a["code"] for a in plain[0]] == [a["code"] for a in scoped[0]]
    assert [t["splits"] for t in plain[1]] == [t["splits"] for t in scoped[1]]


# -- real QuickBooks records ------------------------------------------------


@pytest.mark.skipif(
    not os.path.exists(QBO_FIXTURE_PATH), reason="quickbooks fixture not present"
)
def test_real_quickbooks_records_produce_a_clean_sync_plan():
    """The cross-repo contract test for the QuickBooks side.

    The Shopify fixture above is single-currency; this one is the real
    RegimA @ Dr H Ltd ledger, which states GBP and EUR in one document, so
    it is what exercises the mixed-currency path end to end.
    """
    document = ci.load_commerce_document(QBO_FIXTURE_PATH)
    accounts, transactions, report = ci.convert(
        document, source_path=QBO_FIXTURE_PATH, per_currency_accounts=True
    )

    assert report["rejected"] == []
    assert report["booked"] == report["records_total"]
    assert report["booked_currencies"] == ["EUR", "GBP"]

    plan = sf.build_plan(accounts, transactions, source="commerce-qbo-fixture")

    assert plan["validation"]["is_clean"], plan["validation"]
    assert plan["validation"]["unbalanced_transactions"] == []
    assert plan["validation"]["unknown_account_refs"] == []
    assert plan["validation"]["duplicate_txids"] == []
    assert plan["validation"]["ok_transaction_count"] == len(transactions)


@pytest.mark.skipif(
    not os.path.exists(QBO_FIXTURE_PATH), reason="quickbooks fixture not present"
)
def test_real_quickbooks_records_keep_each_currency_in_its_own_accounts():
    """Each currency's receivable must equal that currency's own totals.

    A cross-currency leak would still balance per transaction, so only this
    per-currency comparison catches it.
    """
    document = ci.load_commerce_document(QBO_FIXTURE_PATH)
    _, transactions, _ = ci.convert(document, per_currency_accounts=True)

    for currency, code in (("GBP", "COMM-RDH-AR"), ("EUR", "COMM-RDH-EUR-AR")):
        booked = sum(
            s["amount"]
            for t in transactions
            for s in t["splits"]
            if s["account_code"] == code
        )
        stated = sum(
            float(r["amounts"]["total"])
            for r in document["records"]
            if r["currency"] == currency
            and r["record_type"] in ci.BOOKABLE_RECORD_TYPES
        )
        assert booked == pytest.approx(stated, abs=0.01), currency


# ---------------------------------------------------------------------------
# Against a document accospace actually produced
# ---------------------------------------------------------------------------
#
# Every other test on this path builds its own ecosystem-sync document. That
# is why the path was broken for as long as it was: the fixtures asserted a
# shape that accospace's exporter did not write. Its EcosystemSyncExporter
# emitted organizations, atoms and links and no `commerce` section at all, so
# the ecosystem route carried no sales -- and the tests passed throughout,
# because they were testing this module against itself.
#
# ACCOSPACE_FIXTURE_PATH is therefore a captured output, not a hand-written
# one: fincosys/accospace loads two real captures (the same Shopify and
# QuickBooks documents this suite's other fixtures come from) and exports the
# result. Regenerate it with accospace's CommerceRecordLoader +
# EcosystemSyncExporter rather than by editing it, or it stops being evidence
# about the producer and becomes another assertion about ourselves.

ACCOSPACE_FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "fixtures",
    "ecosystem_sync_accospace_commerce.json",
)


def _accospace_document():
    with open(ACCOSPACE_FIXTURE_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def test_accospace_export_declares_the_schema_this_module_reads():
    document = _accospace_document()
    assert document["schema"] == ci.ECOSYSTEM_SCHEMA


def test_accospace_export_actually_carries_a_commerce_section():
    """The regression this whole block exists for.

    An export with no `commerce` section is not an error anywhere -- it
    expands into zero documents and reports nothing wrong. It just silently
    books no sales.
    """
    document = _accospace_document()

    assert "commerce" in document, "accospace exported no commerce section"
    records_by_entity = document["commerce"]["records_by_entity"]
    assert records_by_entity, "accospace exported an empty commerce section"


def test_accospace_export_expands_and_books_end_to_end():
    documents = ci.documents_from_ecosystem_sync(_accospace_document())

    booked = {}
    for document in documents:
        accounts, transactions, report = ci.convert(document)
        assert report["rejected"] == []
        booked[report["entity_code"]] = report["booked"]
        assert len(accounts) == 4
        for transaction in transactions:
            total = sum(
                round(float(split["amount"]), 2) for split in transaction["splits"]
            )
            assert abs(total) <= sf.BALANCE_TOLERANCE

    assert booked == {"RDH": 2, "RZL": 4}


def test_accospace_preserves_the_tax_basis_of_a_vat_inclusive_order():
    """An inclusive record read as exclusive is wrong by the whole tax.

    accospace's loader was dropping `tax_basis`, so a VAT-inclusive order --
    the RegimA Zone store priced that way until 2018 -- came back out of the
    hypergraph looking exclusive, failed the identity by exactly its tax, and
    was rejected rather than booked.
    """
    documents = {
        d["entity"]["code"]: d
        for d in ci.documents_from_ecosystem_sync(_accospace_document())
    }
    records = {r["record_id"]: r for r in documents["RZL"]["records"]}
    inclusive = records["SHOPIFY_RZL_ORDER_00012"]

    assert inclusive["tax_basis"] == "inclusive"

    _, _, report = ci.convert(documents["RZL"])
    assert report["tax_bases"]["inclusive"] == 1
    assert report["rejected"] == []


def test_accospace_counterparty_references_all_resolve():
    """A reference accospace emits and this module cannot resolve loses who
    the transaction was with, silently -- the record still books.
    """
    document = _accospace_document()
    carried = {p["id"] for p in document["commerce"]["counterparties"]}

    referenced = set()
    for records in document["commerce"]["records_by_entity"].values():
        for record in records:
            if record.get("counterparty_ref"):
                referenced.add(record["counterparty_ref"])

    assert referenced, "the fixture carries no references left to check"
    assert referenced <= carried

    for entity_document in ci.documents_from_ecosystem_sync(document):
        for record in entity_document["records"]:
            assert "counterparty_ref" not in record


def test_accospace_partial_capture_reaches_the_rebuilt_document():
    """The QuickBooks capture in the fixture is a partial one.

    If accospace does not carry `capture_status` per record, a known-partial
    capture is rebuilt here as a complete ledger.
    """
    document = _accospace_document()
    rdh = document["commerce"]["records_by_entity"]["RDH"]
    assert any(r.get("capture_status") == "partial" for r in rdh)

    documents = {
        d["entity"]["code"]: d
        for d in ci.documents_from_ecosystem_sync(document)
    }
    assert documents["RDH"]["window"]["complete"] is False
    assert documents["RZL"]["window"]["complete"] is True


def test_accospace_record_order_survives_the_hypergraph():
    """Order is not cosmetic on this path.

    convert() takes the document's primary currency to be the first one its
    bookable records state and rejects the rest, so a producer that reorders
    records changes which currency reaches the ledger.
    """
    document = _accospace_document()
    ids = [r["record_id"] for r in document["commerce"]["records_by_entity"]["RZL"]]

    # The order the capture states, which is not its lexical order -- the
    # VAT-inclusive 2017 order sorts first by id and is last in the document.
    # That is what makes this fixture able to tell a producer that preserves
    # order from one that sorts; without it the test asserts nothing.
    assert ids == [
        "SHOPIFY_RZL_ORDER_10318",
        "SHOPIFY_RZL_ORDER_10319",
        "SHOPIFY_RZL_ORDER_10320",
        "SHOPIFY_RZL_ORDER_00012",
    ]
    assert ids != sorted(ids)


# -- entity-code aliases ----------------------------------------------------
#
# `entity.code` decides which accounts a record books to, and this corpus
# holds one entity under two codes. Read literally that is two entities: a
# corpus-wide run built two sets of COMM-* accounts and booked the same 267
# invoices into both, because the record ids differ only in the code segment
# and nothing could see them as one record.


def _master_entities(tmp_path, entities, name="MASTER_ENTITIES.json"):
    path = tmp_path / name
    path.write_text(json.dumps({"entities": entities}))
    return path


def _invoice(code, number="12311", total="480.00"):
    return {
        "record_id": "QBO_{}_INVOICE_{}".format(code, number),
        "record_type": "sales_invoice",
        "document_number": "RG2608PZ",
        "issued_at": "2026-08-31",
        "currency": "GBP",
        "amounts": {
            "subtotal": total,
            "shipping": "0",
            "tax": "0",
            "total": total,
        },
    }


def _qbo_document(code, records=None, generated_at="2026-09-08T00:00:00Z"):
    return {
        "schema": "fincosys-commerce-sync/v1",
        "source": "quickbooks",
        "generated_at": generated_at,
        "entity": {
            "code": code,
            "legal_name": "Regima @ Dr H Ltd",
            "repository": "fincosys/entity-regima-dr-h-uk",
        },
        "window": {"from": "2014-12-03", "to": "2026-08-31", "complete": True},
        "records": [_invoice(code)] if records is None else records,
    }


def test_both_alias_fields_are_read(tmp_path):
    _master_entities(tmp_path, [
        {"code": "RDH", "qbo_aliases": ["DRH"]},
        {"code": "JF", "aliases": ["JQF"]},
    ])

    aliases, refusals = ci.entity_code_aliases(str(tmp_path))

    assert aliases == {"DRH": "RDH", "JQF": "JF"}
    assert refusals == []


def test_a_file_path_and_a_directory_both_work(tmp_path):
    path = _master_entities(tmp_path, [{"code": "RDH", "qbo_aliases": ["DRH"]}])

    assert ci.entity_code_aliases(str(path))[0] == {"DRH": "RDH"}
    assert ci.entity_code_aliases(str(tmp_path))[0] == {"DRH": "RDH"}


def test_an_alias_that_is_itself_an_entity_is_refused(tmp_path):
    # DRH and DRHW have been conflated in this corpus before. A near-name
    # merge is not a recoverable mistake, so it is reported, not applied.
    _master_entities(tmp_path, [
        {"code": "DRHW", "qbo_aliases": ["DRH"]},
        {"code": "DRH", "qbo_aliases": []},
    ])

    aliases, refusals = ci.entity_code_aliases(str(tmp_path))

    assert aliases == {}
    assert len(refusals) == 1
    assert "entity of its own" in refusals[0]


def test_an_alias_two_entities_claim_is_refused(tmp_path):
    _master_entities(tmp_path, [
        {"code": "RDH", "qbo_aliases": ["DRH"]},
        {"code": "DRHW", "qbo_aliases": ["DRH"]},
    ])

    aliases, refusals = ci.entity_code_aliases(str(tmp_path))

    assert aliases == {"DRH": "RDH"}
    assert any("claimed by both" in r for r in refusals)


def test_an_entity_listing_its_own_code_is_not_a_refusal(tmp_path):
    # The corpus does this (REU lists REU).
    _master_entities(tmp_path, [{"code": "REU", "qbo_aliases": ["REU"]}])

    assert ci.entity_code_aliases(str(tmp_path)) == ({}, [])


def test_the_code_segment_is_what_canonicalizes():
    assert ci.canonical_record_id("QBO_DRH_INVOICE_1", "DRH", "RDH") == (
        "QBO_RDH_INVOICE_1"
    )
    # First occurrence only: a document number carrying the code is not a
    # second entity reference.
    assert ci.canonical_record_id("QBO_DRH_INVOICE_DRH_1", "DRH", "RDH") == (
        "QBO_RDH_INVOICE_DRH_1"
    )
    assert ci.canonical_record_id("QBO_RDH_INVOICE_1", "RDH", "RDH") == (
        "QBO_RDH_INVOICE_1"
    )
    assert ci.canonical_record_id("ODD", "DRH", "RDH") == "ODD"


def test_an_aliased_document_books_to_the_canonical_accounts():
    accounts, transactions, report = ci.convert(
        _qbo_document("DRH"), entity_aliases={"DRH": "RDH"}
    )

    assert sorted(a["code"] for a in accounts) == [
        "COMM-RDH-AR", "COMM-RDH-REVENUE", "COMM-RDH-SHIPPING", "COMM-RDH-TAX",
    ]
    assert transactions[0]["entity_code"] == "RDH"
    assert transactions[0]["txid"] == "COMMERCE:QBO_RDH_INVOICE_12311"
    assert report["entity_code"] == "RDH"
    assert report["declared_entity_code"] == "DRH"


def test_an_aliased_transaction_keeps_the_record_id_its_document_gave_it():
    _, transactions, _ = ci.convert(
        _qbo_document("DRH"), entity_aliases={"DRH": "RDH"}
    )

    metadata = transactions[0]["metadata"]
    assert metadata["record_id"] == "QBO_DRH_INVOICE_12311"
    assert metadata["declared_entity_code"] == "DRH"


def test_without_the_map_an_alias_books_as_an_entity_of_its_own():
    # The behaviour this change exists to fix, pinned so it cannot come
    # back unnoticed: the same invoice under two codes is two bookings.
    accounts, transactions, report = ci.convert(_qbo_document("DRH"))

    assert [a["code"] for a in accounts][0] == "COMM-DRH-AR"
    assert transactions[0]["txid"] == "COMMERCE:QBO_DRH_INVOICE_12311"
    assert report["entity_code"] == "DRH"


def test_one_invoice_under_two_codes_is_booked_once(tmp_path):
    canonical = tmp_path / "rdh.json"
    canonical.write_text(json.dumps(_qbo_document("RDH")))
    aliased = tmp_path / "drh.json"
    aliased.write_text(json.dumps(_qbo_document("DRH")))

    accounts, transactions, _, _, duplicates = ci.convert_paths(
        [str(canonical), str(aliased)], entity_aliases={"DRH": "RDH"}
    )

    assert len(transactions) == 1
    assert transactions[0]["txid"] == "COMMERCE:QBO_RDH_INVOICE_12311"
    assert len(duplicates["superseded"]) == 1
    assert duplicates["conflicts"] == []
    assert len(accounts) == 4


def test_the_same_invoice_booked_twice_without_the_map(tmp_path):
    canonical = tmp_path / "rdh.json"
    canonical.write_text(json.dumps(_qbo_document("RDH")))
    aliased = tmp_path / "drh.json"
    aliased.write_text(json.dumps(_qbo_document("DRH")))

    accounts, transactions, _, _, duplicates = ci.convert_paths(
        [str(canonical), str(aliased)]
    )

    # Two txids, two sets of accounts, the same sale counted twice -- and
    # the duplicate machinery sees nothing to collapse.
    assert len(transactions) == 2
    assert duplicates["superseded"] == []
    assert len(accounts) == 8


def test_two_captures_of_one_invoice_that_disagree_are_not_booked(tmp_path):
    canonical = tmp_path / "rdh.json"
    canonical.write_text(json.dumps(
        _qbo_document("RDH", records=[_invoice("RDH", total="480.00")])
    ))
    aliased = tmp_path / "drh.json"
    aliased.write_text(json.dumps(
        _qbo_document("DRH", records=[_invoice("DRH", total="492.50")])
    ))

    _, transactions, _, _, duplicates = ci.convert_paths(
        [str(canonical), str(aliased)], entity_aliases={"DRH": "RDH"}
    )

    assert transactions == []
    assert len(duplicates["conflicts"]) == 1
    assert duplicates["conflicts"][0]["txid"] == "COMMERCE:QBO_RDH_INVOICE_12311"


def test_the_same_total_written_differently_is_not_a_conflict(tmp_path):
    # The two QuickBooks captures of this entity write the same figure as
    # "15.20" and "15.2" on 58 of 267 pairs.
    canonical = tmp_path / "rdh.json"
    canonical.write_text(json.dumps(
        _qbo_document("RDH", records=[_invoice("RDH", total="15.2")])
    ))
    aliased = tmp_path / "drh.json"
    aliased.write_text(json.dumps(
        _qbo_document("DRH", records=[_invoice("DRH", total="15.20")])
    ))

    _, transactions, _, _, duplicates = ci.convert_paths(
        [str(canonical), str(aliased)], entity_aliases={"DRH": "RDH"}
    )

    assert len(transactions) == 1
    assert duplicates["conflicts"] == []


def test_a_report_named_on_the_command_line_is_recognised_not_booked(tmp_path):
    # discover_documents skips a report, but a path named on the command line
    # never went through it. Converted as a capture a report books nothing --
    # it has no records -- and then reports "records 0, booked 0" under a
    # window, which reads as a capture that found nothing rather than as a
    # document that is not a capture. Both routes must say the same thing.
    refresh = {
        "schema": "fincosys-commerce-sync/v1",
        "source": "shopify",
        "report": "settlement_refresh",
        "generated_at": "2026-12-21T00:00:00Z",
        "entity": {"code": "RZL", "legal_name": "Regima Zone Ltd",
                   "repository": "fincosys/entity-rzl"},
        "rows": [{"row_id": "REFRESH_10592", "document_number": "#10592"}],
    }
    path = os.path.join(str(tmp_path), "2026-12-21_settlement_refresh.json")
    with open(path, "w") as fh:
        json.dump(refresh, fh)

    accounts, txns, reports, failures, _dupes = ci.convert_paths([path])
    assert accounts == []
    assert txns == []
    assert failures == []
    (report,) = reports
    assert report["skipped_report"] == "settlement_refresh"
    assert report["booked"] == 0
    # It must not be described with a window: it does not have one.
    assert "window" not in report


def _staged(root, core, repo, relative, document):
    return _entity_repo(root, os.path.join(core, "staging", repo),
                        relative, document)


def test_discovery_finds_a_staged_capture(tmp_path):
    _entity_repo(tmp_path, "entity-rzl",
                 "accounting/shopify/raw-json/orders.json", _document())
    _staged(tmp_path, "fincosys-core", "entity-rzl",
            "accounting/shopify/raw-json/history.json", _document())

    found, _ = ci.discover_documents(str(tmp_path))

    assert len(found) == 2
    assert any("staging/entity-rzl" in p for p in found)


def test_a_staged_path_names_the_repository_it_waits_for():
    staged = ("/home/user/fincosys-core/staging/entity-rzl/accounting"
              "/shopify/raw-json/orders.json")
    assert ci.staged_destination(staged) == "entity-rzl"


def test_a_committed_path_is_not_staged():
    committed = "/home/user/entity-rzl/accounting/shopify/raw-json/orders.json"
    assert ci.staged_destination(committed) is None


def test_a_directory_merely_called_staging_at_the_end_is_not_a_staged_tree():
    # The marker is a `staging/<repo>/<path>` tree, so `staging` has to have
    # a repository and a file below it. A trailing component of that name is
    # not one, and guessing it would attach a provenance claim to a document
    # that never made it.
    assert ci.staged_destination("/home/user/entity-rzl/staging") is None
    assert ci.staged_destination("/home/user/entity-rzl/staging/x.json") is None


def test_a_staged_capture_carries_its_provenance_onto_every_transaction():
    accounts, transactions, report = ci.convert(
        _document(), source_path="history.json", staged_for="entity-rzl")

    assert report["staged_for"] == "entity-rzl"
    assert transactions
    for transaction in transactions:
        assert transaction["metadata"]["staged_for"] == "entity-rzl"


def test_an_ordinary_capture_claims_no_staging():
    _, transactions, report = ci.convert(_document(), source_path="orders.json")

    assert report["staged_for"] is None
    assert transactions[0]["metadata"]["staged_for"] is None


def test_convert_paths_derives_the_staging_from_the_path(tmp_path):
    staged = _staged(tmp_path, "fincosys-core", "entity-rzl",
                     "accounting/shopify/raw-json/orders.json", _document())

    _, _, reports, failures, _ = ci.convert_paths([str(staged)])

    assert failures == []
    assert reports[0]["staged_for"] == "entity-rzl"


def test_a_committed_copy_beats_a_staged_one_of_equal_authority(tmp_path):
    """Same completeness, same stamp: the copy in the owning repository wins.

    The staged one is the same capture pending placement, not a second
    authority on the records.
    """
    committed = _entity_repo(tmp_path, "entity-rzl",
                             "accounting/shopify/raw-json/orders.json",
                             _document())
    staged = _staged(tmp_path, "fincosys-core", "entity-rzl",
                     "accounting/shopify/raw-json/orders.json", _document())

    _, _, _, _, duplicates = ci.convert_paths([str(staged), str(committed)])

    assert duplicates["conflicts"] == []
    assert len(duplicates["superseded"]) == 1
    assert duplicates["superseded"][0]["kept"] == str(committed)


def test_a_later_staged_capture_still_supersedes_an_earlier_committed_one(
        tmp_path):
    """Staging ranks below `generated_at`, and that ordering is the point.

    RZL's committed 109-order window of 2026-09-06 is superseded by the
    9,449-order history staged on 2026-09-22. Preferring the committed copy
    unconditionally would pin the corpus to the partial capture.
    """
    older = _document(complete=False)
    newer = _document()
    newer["generated_at"] = "2026-09-22T00:00:00Z"
    committed = _entity_repo(tmp_path, "entity-rzl",
                             "accounting/shopify/raw-json/window.json", older)
    staged = _staged(tmp_path, "fincosys-core", "entity-rzl",
                     "accounting/shopify/raw-json/history.json", newer)

    _, _, _, _, duplicates = ci.convert_paths([str(committed), str(staged)])

    assert len(duplicates["superseded"]) == 1
    assert duplicates["superseded"][0]["kept"] == str(staged)
# -- the settlement a record states about its own sale ----------------------
#
# Until 2026-11-23 only `amounts` was read, so a voided order booked as a
# sale, a stated refund reversed nothing, and a return credited against an
# order with no money returned was invisible. Each test below is one of
# those, and the figures come from entity-rzl's own history.


def _plan_is_clean(accounts, transactions):
    """Is the plan these accounts and transactions produce clean?

    build_plan's input and output shapes differ between the two forks --
    gnucashm plans the plain dicts and reports under ``validation``,
    gnucashcog-v3 wants its AccountRec/TransactionRec dataclasses (which
    commerce_import.to_sync_records exists to build) and reports under
    ``summary``. Written this way so the two forks can keep one test file.
    """
    if hasattr(ci, "to_sync_records"):
        account_recs, txn_recs = ci.to_sync_records(accounts, transactions)
        plan = sf.build_plan(account_recs, txn_recs, "commerce-settlement")
        return bool(plan["summary"]["clean"])
    plan = sf.build_plan(accounts, transactions, source="commerce-settlement")
    return bool(plan["validation"]["is_clean"])


def _voided(**overrides):
    amounts = {
        "subtotal": "140.83", "discounts": "0.0", "shipping": "0.0",
        "tax": "28.17", "total": "169.0", "refunded": "0.0",
        "net_payment": "0.0",
    }
    amounts.update(overrides.pop("amounts", {}))
    return _order(record_id="SHOPIFY_RZL_ORDER_2196",
                  document_number="#2196",
                  financial_status="VOIDED", amounts=amounts, **overrides)


def test_a_voided_order_is_not_booked():
    """#2196's shape: the authorization was voided, nothing was captured.

    25 of entity-rzl's 9,449 orders read this way, GBP 4,710.89 between
    them. Booked, they credit revenue and raise a receivable for a charge
    that never happened.
    """
    _, transactions, report = ci.convert(_document(records=[_voided()]))

    assert transactions == []
    assert report["booked"] == 0
    assert [v["document_number"] for v in report["voided"]] == ["#2196"]
    assert report["voided"][0]["total"] == pytest.approx(169.0)
    # Not a rejection: nothing about the record is malformed.
    assert report["rejected"] == []


def test_a_voided_order_that_states_money_received_is_still_booked():
    """The status alone does not decide; the figures have to agree with it.

    A record calling itself voided while stating money received is a
    contradiction, and dropping a sale that was charged is the worse of the
    two errors available.
    """
    record = _voided(amounts={"net_payment": "169.0"})
    _, transactions, report = ci.convert(_document(records=[record]))

    assert len(transactions) == 1
    assert report["voided"] == []


def test_a_voided_order_that_states_a_refund_is_still_booked():
    record = _voided(amounts={"refunded": "169.0", "net_payment": "0.0"})
    _, transactions, report = ci.convert(_document(records=[record]))

    # The sale and its reversal, not a skip.
    assert len(transactions) == 2
    assert report["voided"] == []


def test_a_quickbooks_record_with_no_net_payment_is_still_voidable():
    """QuickBooks records state `balance`, never `net_payment`.

    An absent field corroborates nothing either way, so only `refunded` is
    tested -- otherwise the check would be unreachable on that whole source.
    """
    record = _voided(amounts={"net_payment": None})
    record["amounts"].pop("net_payment")
    _, transactions, report = ci.convert(_document(records=[record]))

    assert transactions == []
    assert len(report["voided"]) == 1


def test_a_stated_refund_books_a_reversal_of_its_own():
    """The sale as issued and the reversal are both in the ledger.

    Netting the refund into the sale would leave a ledger in which neither
    figure is the one the record states.
    """
    record = _order(amounts={
        "subtotal": "329.5", "discounts": "44.0", "shipping": "17.05",
        "tax": "65.9", "total": "412.45", "refunded": "100.0",
        "net_payment": "312.45",
    }, financial_status="PARTIALLY_REFUNDED")
    _, transactions, report = ci.convert(_document(records=[record]))

    assert len(transactions) == 2
    sale, reversal = transactions
    assert sale["txid"] == "COMMERCE:SHOPIFY_RZL_ORDER_10318"
    assert reversal["txid"] == "COMMERCE:SHOPIFY_RZL_ORDER_10318:REFUND"
    # The sale is booked at the amount charged, untouched by the refund.
    assert _splits_by_suffix(sale)["AR"] == pytest.approx(412.45)
    assert _splits_by_suffix(reversal) == {
        "REFUNDS": pytest.approx(100.0),
        "AR": pytest.approx(-100.0),
    }
    assert sum(s["amount"] for s in reversal["splits"]) == pytest.approx(0.0)
    assert report["refunds"][0]["refunded"] == pytest.approx(100.0)
    # One record booked, two transactions emitted.
    assert report["booked"] == 1


def test_the_reversal_does_not_decompose_what_the_record_does_not_state():
    """A record states one refund figure and no split of it.

    Apportioning it across revenue, shipping and tax pro rata would invent
    three figures from one.
    """
    record = _order(amounts={
        "subtotal": "329.5", "shipping": "17.05", "tax": "65.9",
        "total": "412.45", "refunded": "100.0", "net_payment": "312.45",
    })
    _, transactions, _ = ci.convert(_document(records=[record]))

    reversal = transactions[1]
    assert len(reversal["splits"]) == 2
    assert reversal["metadata"]["decomposition"] == "not stated by the record"
    assert reversal["metadata"]["reverses_record"] == (
        "SHOPIFY_RZL_ORDER_10318")


def test_the_refund_contra_account_is_built_only_when_a_refund_books():
    """A document with no refund in it leaves no empty account in the plan."""
    accounts, _, _ = ci.convert(_document())
    assert "COMM-RZL-REFUNDS" not in {a["code"] for a in accounts}

    record = _order(amounts={
        "subtotal": "329.5", "shipping": "17.05", "tax": "65.9",
        "total": "412.45", "refunded": "1.0",
    })
    accounts, _, _ = ci.convert(_document(records=[record]))
    refunds = [a for a in accounts if a["code"] == "COMM-RZL-REFUNDS"]
    assert len(refunds) == 1
    assert refunds[0]["account_type"] == "EXPENSE"
    assert refunds[0]["currency"] == "GBP"


def test_a_refund_larger_than_the_sale_is_refused_and_the_sale_still_books():
    record = _order(amounts={
        "subtotal": "329.5", "shipping": "17.05", "tax": "65.9",
        "total": "412.45", "refunded": "500.0",
    })
    _, transactions, report = ci.convert(_document(records=[record]))

    assert len(transactions) == 1
    assert report["refunds"] == []
    assert len(report["refund_refusals"]) == 1
    assert report["refund_refusals"][0]["refunded"] == pytest.approx(500.0)


def test_a_settled_record_short_of_its_own_total_is_reported_and_booked():
    """#10675 of 2026-11-16: charged 139.50, received 63.90, refunded 0.00.

    Its one return document refunds GBP 0.00 against a 63.00 line, so
    `refunded` stays 0.00 and only `net_payment` sees the return at all.
    """
    record = _order(record_id="SHOPIFY_RZL_ORDER_10675",
                    document_number="#10675",
                    financial_status="PAID",
                    amounts={
                        "subtotal": "111.0", "discounts": "0.0",
                        "shipping": "6.3", "tax": "22.2", "total": "139.5",
                        "refunded": "0.0", "net_payment": "63.9",
                    })
    _, transactions, report = ci.convert(_document(records=[record]))

    # The sale happened and is booked at the amount charged.
    assert len(transactions) == 1
    assert _splits_by_suffix(transactions[0])["AR"] == pytest.approx(139.5)
    gap = report["settlement_shortfalls"][0]
    assert gap["document_number"] == "#10675"
    assert gap["shortfall"] == pytest.approx(75.6)
    assert transactions[0]["metadata"]["settlement_shortfall"] == (
        pytest.approx(75.6))


def test_an_unsettled_record_is_not_reported_as_short():
    """Before a document is settled, short means merely unpaid."""
    record = _order(financial_status="PENDING", amounts={
        "subtotal": "329.5", "shipping": "17.05", "tax": "65.9",
        "total": "412.45", "refunded": "0.0", "net_payment": "0.0",
    })
    _, _, report = ci.convert(_document(records=[record]))
    assert report["settlement_shortfalls"] == []


def test_a_refunded_record_that_adds_up_is_not_reported_as_short():
    record = _order(financial_status="PAID", amounts={
        "subtotal": "329.5", "shipping": "17.05", "tax": "65.9",
        "total": "412.45", "refunded": "100.0", "net_payment": "312.45",
    })
    _, _, report = ci.convert(_document(records=[record]))
    assert report["settlement_shortfalls"] == []


def test_a_quickbooks_record_is_never_reported_as_short():
    """It states `balance`, not `net_payment`, so the question cannot arise."""
    invoice = {
        "record_id": "QBO_RDH_INVOICE_12569",
        "record_type": "sales_invoice",
        "document_number": "RG2609PZ",
        "issued_at": "2026-09-30",
        "financial_status": "PAID",
        "currency": "GBP",
        "amounts": {
            "subtotal": "14256.72", "discounts": "14256.72",
            "shipping": "0.00", "tax": "2851.35", "total": "17108.07",
            "balance": "17108.07",
        },
    }
    _, transactions, report = ci.convert(
        _document(records=[invoice], source="quickbooks"))
    assert len(transactions) == 1
    assert report["settlement_shortfalls"] == []
    assert transactions[0]["metadata"]["balance"] == "17108.07"


def test_a_better_capture_voiding_a_record_drops_the_earlier_booking(tmp_path):
    """entity-rzl holds exactly this pair.

    Three orders its 2026-11-16 capture states PENDING read VOIDED on
    2026-11-23, GBP 2,231.88 between them. A voided record produces no
    transaction, so without this the earlier booking survives.
    """
    earlier = tmp_path / "2026-11-16.json"
    earlier.write_text(json.dumps(_document(
        records=[_order(financial_status="PENDING")])))
    later = tmp_path / "2026-11-23.json"
    document = _document(records=[_order(financial_status="VOIDED", amounts={
        "subtotal": "329.5", "shipping": "17.05", "tax": "65.9",
        "total": "412.45", "refunded": "0.0", "net_payment": "0.0",
    })])
    document["generated_at"] = "2026-11-23T00:00:00Z"
    later.write_text(json.dumps(document))

    _, transactions, _, _, duplicates = ci.convert_paths(
        [str(earlier), str(later)])

    assert transactions == []
    dropped = duplicates["voided_bookings"]
    assert len(dropped) == 1
    assert dropped[0]["txid"] == "COMMERCE:SHOPIFY_RZL_ORDER_10318"
    assert dropped[0]["total"] == pytest.approx(412.45)


def test_a_weaker_capture_cannot_void_a_record_a_better_one_books(tmp_path):
    """Otherwise a stale partial window could unbook the live ledger."""
    partial = tmp_path / "2026-11-23-partial.json"
    document = _document(complete=False,
                         records=[_order(financial_status="VOIDED", amounts={
                             "subtotal": "329.5", "shipping": "17.05",
                             "tax": "65.9", "total": "412.45",
                             "refunded": "0.0", "net_payment": "0.0",
                         })])
    document["generated_at"] = "2026-11-23T00:00:00Z"
    partial.write_text(json.dumps(document))
    complete = tmp_path / "2026-11-16-complete.json"
    complete.write_text(json.dumps(_document(
        records=[_order(financial_status="PENDING")])))

    _, transactions, _, _, duplicates = ci.convert_paths(
        [str(partial), str(complete)])

    assert len(transactions) == 1
    assert duplicates["voided_bookings"] == []


def test_the_real_shopify_records_name_their_one_settled_short_order():
    """Measured, not asserted: #10364 is the only one in the 109-order
    fixture, charged 480.73 against 364.33 received."""
    with open(FIXTURE_PATH) as handle:
        document = json.load(handle)

    accounts, transactions, report = ci.convert(document)

    assert [g["document_number"] for g in report["settlement_shortfalls"]] == (
        ["#10364"])
    assert report["settlement_shortfalls"][0]["shortfall"] == (
        pytest.approx(116.40))
    assert report["voided"] == []
    assert report["refunds"] == []
    # And the plan the whole fixture produces is still clean.
    assert _plan_is_clean(accounts, transactions)


def _empty_capture(capture_note=None):
    window = {
        "from": "2026-12-21",
        "to": "2026-12-28",
        "records_from": None,
        "records_to": None,
        "basis": "created_at",
        "complete": True,
    }
    if capture_note:
        window["capture_note"] = capture_note
    return {
        "schema": "fincosys-commerce-sync/v1",
        "source": "shopify",
        "generated_at": "2026-12-28T00:00:00Z",
        "entity": {"code": "RZL", "legal_name": "Regima Zone Ltd",
                   "repository": "fincosys/entity-rzl"},
        "provider": {"name": "shopify", "currency": "GBP"},
        "window": window,
        "records": [],
        "record_count": 0,
    }


def test_an_empty_capture_books_nothing_and_is_not_an_error():
    # A week in which the store raised no order. The document exists because
    # an absent file and an empty one are indistinguishable downstream.
    accounts, txns, report = ci.convert(_empty_capture())

    assert accounts == []
    assert txns == []
    assert report["records_total"] == 0
    assert report["booked"] == 0
    assert report["rejected"] == []
    assert report["capture_status"] == "complete"


def test_an_empty_capture_carries_its_producers_note():
    # "records 0, booked 0" alone reads as a capture that found nothing. The
    # producer is the only one who knows the window was pulled, so when it
    # says so the importer repeats it rather than dropping it.
    note = ("This window was pulled and came back empty: no order was created "
            "in it. That is a statement about the store, not an absent "
            "capture.")
    _accounts, _txns, report = ci.convert(_empty_capture(capture_note=note))

    assert report["empty_window_note"] == note


def test_an_empty_capture_without_a_note_reads_as_it_always_did():
    _accounts, _txns, report = ci.convert(_empty_capture())

    assert "empty_window_note" not in report


def test_a_populated_capture_never_claims_an_empty_window():
    document = _document([_order()])
    document["window"]["capture_note"] = "something about the window"

    _accounts, _txns, report = ci.convert(document)

    assert report["booked"] == 1
    assert "empty_window_note" not in report


def test_an_empty_capture_is_discovered_as_a_capture(tmp_path):
    # It has a `records` list and no `report`/`items` block, so it is this
    # script's input -- unlike a settlement refresh, which is not.
    repo = os.path.join(str(tmp_path), "entity-rzl", "accounting", "shopify",
                        "raw-json")
    os.makedirs(repo)
    path = os.path.join(repo, "2026-12-28_orders_2026-12-21_2026-12-28.json")
    with open(path, "w") as fh:
        json.dump(_empty_capture(), fh)

    found, skipped = ci.discover_documents(str(tmp_path))

    assert found == [path]
    assert skipped == []


def test_a_report_named_on_the_command_line_runs_to_completion(tmp_path, capsys):
    # The report line printed, and then main() died on the next pass over
    # `reports` -- the alias check -- with KeyError: 'entity_code', because a
    # report was never converted and has no such key. Recognising a report in
    # one place is not enough: every later pass over `reports` has to step
    # around it too.
    refresh = {
        "schema": "fincosys-commerce-sync/v1",
        "source": "shopify",
        "report": "settlement_refresh",
        "generated_at": "2026-12-28T00:00:00Z",
        "entity": {"code": "RZL", "legal_name": "Regima Zone Ltd",
                   "repository": "fincosys/entity-rzl"},
        "rows": [{"row_id": "REFRESH_10602", "document_number": "#10602"}],
    }
    path = os.path.join(str(tmp_path), "2026-12-28_settlement_refresh.json")
    with open(path, "w") as fh:
        json.dump(refresh, fh)
    out = os.path.join(str(tmp_path), "feed.json")

    assert ci.main([path, "--out", out]) == 0

    captured = capsys.readouterr().out
    assert "not a capture" in captured
