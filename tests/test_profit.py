from dataclasses import replace
from fractions import Fraction
import pytest

from conftest import add_row, change, codes, read_table, run, write_table
from test_financial_core import draws, edit, clone
from robocraft import VerificationError, evaluate_basket
from robocraft.profit import CostPolicy, evaluate_profit

POLICY = CostPolicy("demo", "SYNTHETIC-CONFIRMATION", False)


def profit(inputs, basket, policy=POLICY):
    return evaluate_profit(run(inputs), basket, policy=policy, scenario_id="SCN-DEMO", draw_at=draws())


@pytest.mark.parametrize(
    "basket,expect",
    [
        ({}, 0),
        ({"OFF-A": 1}, 2000),
        ({"OFF-B": 1}, 4000),
        ({"OFF-A": 1, "OFF-B": 1}, 6000),
        ({"OFF-C": 1}, 2000),
    ],
)
def test_design_reference(inputs, basket, expect):
    assert profit(inputs, basket).contribution == expect


def test_carrying_cost_expiry_fees_tax_and_sales_cost(inputs):
    edit(inputs, "items", capacity_units=20, variable_sale_unit="0.125")
    edit(inputs, "lots", on_hand=2, reserved=1, last_usable_date="2026-11-30", unit_book_cost="0.123")
    edit(inputs, "offers", units_per_pack=6, pack_price="6", tax_rate="0.10")
    edit(inputs, "supplier_terms", final_order_fee="0.250")
    for reclaim, expected in [(False, 3300), (True, 3000)]:
        p = profit(inputs, {"OFF-A": 1}, replace(POLICY, recoverable_input_tax=reclaim))
        assert (p.revenue, p.variable, p.expiry_loss, p.order_fees) == (12000, 500, 123, 250)
        assert p.sold_cost == 123 + expected and p.closing_book_value == expected
        assert p.contribution == 12000 - 500 - 123 - expected - 123 - 250


def test_invoice_allocation_fractional_fils(inputs):
    edit(inputs, "supplier_terms", rounding_stage="INVOICE", price_scale=4)
    for i in (0, 1):
        edit(inputs, "offers", i, terms_id="TERM-A", pack_price="1.2345")
    edit(inputs, "scenarios", expected_units=1)
    p = profit(inputs, {"OFF-A": 1, "OFF-B": 1})
    assert p.sold_cost == Fraction(2469, 2) and p.closing_book_value == p.sold_cost


def test_missing_or_corrupted_costs_fail_closed(inputs, monkeypatch):
    import robocraft.profit as module

    original = module._calculate_profit
    monkeypatch.setattr(module, "_calculate_profit", lambda *args: replace(original(*args), sold_cost=0))
    with pytest.raises(VerificationError):
        profit(inputs, {"OFF-A": 1})
    change(inputs, "items", "net_sale_unit", "")
    with pytest.raises(ValueError, match="BLOCKED"):
        profit(inputs, {})


@pytest.mark.parametrize("table,internal", [("offers", "offer_id"), ("inbound", "inbound_line_id")])
def test_business_line_identity(inputs, table, internal):
    if table == "inbound":
        add_row(
            inputs,
            table,
            inbound_line_id="ORIGINAL",
            sku_id="SKU-DEMO",
            lot_ref="B1",
            status="CONFIRMED",
            ordered_units=2,
            received_units=0,
            cancelled_units=0,
            arrival_at="2026-11-30T09:00:00Z",
            last_usable_date="2027-01-01",
            currency="JOD",
            unit_book_cost="1",
        )
    change(inputs, table, "business_line_ref", "VENDOR/ORDER-1/LINE1")
    clone(inputs, table, **{internal: "ZZ-ALIAS", "source_ref": "SECOND-EXPORT"})
    report = run(inputs)
    assert "DUPLICATE_PURCHASE_LINE" in codes(report)
    assert not any(getattr(r.value, internal, None) == "ZZ-ALIAS" for r in report.accepted)
    if table == "offers":
        with pytest.raises(ValueError, match="basket line"):
            evaluate_basket(report, {"OFF-A": 1, "ZZ-ALIAS": 1}, draw_at=draws(), scenario_id="SCN-DEMO")
    else:
        result = evaluate_basket(report, {}, draw_at=draws(), scenario_id="SCN-DEMO").result
        assert (result.stock[-1].peak_physical, result.stock[-1].shortage) == (2, 2)
    last = 3 if table == "offers" else 1
    change(inputs, table, "max_packs" if table == "offers" else "ordered_units", 3, last)
    assert "PURCHASE_LINE_CONFLICT" in codes(run(inputs))
    change(inputs, table, "source_ref", "SECOND-EXPORT")
    change(inputs, table, "business_line_ref", "")
    assert "AMBIGUOUS_SOURCE_LINE" in codes(run(inputs))
    change(inputs, table, "business_line_ref", "DOC/LINE2", last)
    change(inputs, table, "business_line_ref", "DOC/LINE1")
    assert not run(inputs).has_blockers


def test_document_only_evidence_is_insufficient_to_merge_identical_offer_lines(inputs):
    clone(inputs, "offers", offer_id="OTHER")
    report = run(inputs)
    assert "AMBIGUOUS_SOURCE_LINE" in codes(report)
    with pytest.raises(ValueError, match="BLOCKED"):
        report.financial_inputs("scenario_inventory")
    change(inputs, "offers", "source_ref", "OTHER-EXPORT", 3)
    change(inputs, "offers", "max_packs", 2, 3)
    assert "UNRESOLVED_PURCHASE_LINE" in codes(run(inputs))


def test_overlapping_alias_chain_blocks_before_internal_id_collapse(inputs):
    clone(inputs, "offers", source_ref="SECOND-EXPORT")
    clone(inputs, "offers", offer_id="OTHER-INTERNAL", source_ref="SECOND-EXPORT")
    report = run(inputs)
    assert "PURCHASE_IDENTITY_AMBIGUOUS" in codes(report)
    with pytest.raises(ValueError, match="BLOCKED"):
        report.financial_inputs("scenario_inventory")


def test_existing_csv_does_not_require_new_optional_column(inputs):
    for table in ("offers", "inbound"):
        columns, rows = read_table(inputs, table)
        columns.remove("business_line_ref")
        for row in rows:
            del row["business_line_ref"]
        write_table(inputs, table, columns, rows)
    assert profit(inputs, {"OFF-A": 1}).contribution == 2000


@pytest.mark.parametrize(
    "demand,arrival,short,expired",
    [
        (2, 29, 0, 0),
        (2, 30, 2, 2),
        (1, 29, 0, 3),
        (3, 29, 3, 0),
        (3, 30, 3, 0),
    ],
)
def test_f4_verified_profit_sensitivity_over_common_horizon(inputs, demand, arrival, short, expired):
    edit(inputs, "policy", horizon_end="2026-12-01")
    edit(inputs, "items", capacity_units=6)
    edit(
        inputs,
        "offers",
        units_per_pack=6,
        pack_price="3",
        arrival_at=f"2026-11-{arrival}T08:00:00Z",
        last_usable_date="2026-12-01",
    )
    cols, rows = read_table(inputs, "scenarios")
    write_table(
        inputs,
        "scenarios",
        cols,
        [{**rows[0], "demand_date": day.isoformat(), "expected_units": demand} for day in draws(3)],
    )
    options = dict(scenario_id="SCN-DEMO", draw_at=draws(3))
    report = run(inputs)
    fixed = {"OFF-A": 1}
    stock = evaluate_basket(report, fixed, **options).result.stock
    p = evaluate_profit(report, fixed, policy=POLICY, **options)
    assert sum(d.shortage for d in stock) == short
    assert sum(d.expired_physical for d in stock) == expired
    assert p.expiry_loss == expired * 500
    assert p.contribution == (3 * demand - short) * 3000 - 3000


def test_post_horizon_goods_remain_committed_without_becoming_cost_of_sales(inputs):
    edit(inputs, "supplier_terms", final_order_fee="0.200")
    edit(inputs, "offers", arrival_at="2026-12-01T08:00:00Z")
    p = profit(inputs, {"OFF-A": 1})
    assert (p.revenue, p.sold_cost, p.expiry_loss, p.closing_book_value, p.contribution) == (
        0,
        0,
        0,
        0,
        -200,
    )
