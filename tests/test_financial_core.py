"""Hand-calculated financial acceptance cases through the Phase 1 import boundary."""

from dataclasses import replace
from datetime import timedelta
from itertools import product

import pytest

from conftest import CUTOFF, TEMPLATES, add_row, change, codes, read_table, run, states, write_table
from robocraft import VerificationError, evaluate_basket
from robocraft import financial_core
from test_review_regressions import add_reconciled_return


def draws(days=2):
    return {(CUTOFF + timedelta(days=i)).date(): CUTOFF + timedelta(days=i, hours=4) for i in range(days)}


def evaluate(inputs, basket, *, days=2, **kwargs):
    return evaluate_basket(run(inputs), basket, draw_at=draws(days), scenario_id="SCN-DEMO", **kwargs).result


def edit(inputs, table, index=0, **values):
    headers, rows = read_table(inputs, table)
    rows[index].update(values)
    write_table(inputs, table, headers, rows)


def clone(inputs, table, **values):
    headers, rows = read_table(inputs, table)
    write_table(inputs, table, headers, [*rows, {**rows[0], **values}])


def test_exact_basket_acceptance_exhaustive_fixture(inputs):
    report = run(inputs)
    expected = {"A": (1000, 3), "B": (2000, 2), "AB": (3000, 1), "C": (10000, 0)}
    actual = {}
    for mask in product((0, 1), repeat=3):
        chosen = "".join(c for c, present in zip("ABC", mask) if present)
        result = evaluate_basket(report, {f"OFF-{c}": 1 for c in chosen},
                                 draw_at=draws(), scenario_id="SCN-DEMO").result
        if result.feasible:
            actual[chosen] = (result.committed_fils, result.stock[-1].shortage)
            assert result.cash[-1].surplus == 10000 - result.committed_fils
    assert actual == expected


@pytest.mark.parametrize("stage,mode,net", [
    ("LINE", "HALF_UP", 2470), ("LINE", "HALF_EVEN", 2468), ("INVOICE", "HALF_UP", 2469),
])
def test_supplier_rounding_two_half_fils(inputs, stage, mode, net):
    edit(inputs, "supplier_terms", rounding_stage=stage, rounding_mode=mode, price_scale=4)
    for index in (0, 1):
        edit(inputs, "offers", index, terms_id="TERM-A", pack_price="1.2345")
    invoice, = evaluate(inputs, {"OFF-A": 1, "OFF-B": 1}).invoices
    assert (invoice.net, invoice.tax, invoice.total) == (net, 0, net)


@pytest.mark.parametrize("basis,price,mode,step,net,tax", [
    ("EXCLUSIVE", "3.333", "HALF_UP", "0.001", 5999, 300),
    ("INCLUSIVE", "5.250", "HALF_UP", "0.001", 9000, 450),
    ("EXCLUSIVE", "0.025", "HALF_EVEN", "0.010", 40, 0),
])
def test_tax_discount_quantum_and_single_fee(inputs, basis, price, mode, step, net, tax):
    edit(inputs, "offers", tax_basis=basis, pack_price=price, tax_rate="0.05", discount_rate="0.1", max_packs=2)
    edit(inputs, "supplier_terms", final_order_fee="0.250", rounding_quantum=step, rounding_mode=mode)
    invoice, = evaluate(inputs, {"OFF-A": 2}).invoices
    assert (invoice.net, invoice.tax, invoice.fee, invoice.total) == (net, tax, 250, net + tax + 250)


def test_supplier_bundling_and_one_fils_minimum(inputs):
    edit(inputs, "policy", budget_remaining="8", opening_cash="8")
    edit(inputs, "offers", pack_price="3")
    edit(inputs, "offers", 1, terms_id="TERM-A", pack_price="4")
    edit(inputs, "supplier_terms", min_goods="7", final_order_fee="1")
    assert ("SUPPLIER_MINIMUM", "A") in evaluate(inputs, {"OFF-A": 1}).violations
    result = evaluate(inputs, {"OFF-A": 1, "OFF-B": 1})
    assert result.feasible and result.committed_fils == 8000
    change(inputs, "offers", "pack_price", "3.999", 1)
    assert ("SUPPLIER_MINIMUM", "A") in evaluate(inputs, {"OFF-A": 1, "OFF-B": 1}).violations


def test_gross_minimum_includes_tax_and_excludes_fee(inputs):
    edit(inputs, "offers", pack_price="1", tax_rate="0.10")
    edit(inputs, "supplier_terms", min_goods="1.100", min_basis="MERCHANDISE_GROSS", final_order_fee="0.5")
    assert evaluate(inputs, {"OFF-A": 1}).feasible
    edit(inputs, "supplier_terms", min_basis="MERCHANDISE_NET")
    assert ("SUPPLIER_MINIMUM", "A") in evaluate(inputs, {"OFF-A": 1}).violations


def three_days(inputs):
    edit(inputs, "policy", horizon_end="2026-12-01")
    edit(inputs, "items", capacity_units=20)
    edit(inputs, "targets", hard_min_units=0)
    headers, rows = read_table(inputs, "scenarios")
    write_table(inputs, "scenarios", headers, [{**rows[0], "demand_date": day.isoformat(), "expected_units": 2}
                                               for day in draws(3)])
    edit(inputs, "lots", on_hand=5, last_usable_date="2026-11-29")
    clone(inputs, "lots", lot_id="LONG", on_hand=1, last_usable_date="2027-01-01")
    edit(inputs, "offers", units_per_pack=3)


@pytest.mark.parametrize("basket,arrival,short,ending", [
    ({}, "2026-11-30T08:00:00Z", [0, 1, 2], 0),
    ({"OFF-A": 1}, "2026-11-30T12:00:00Z", [0, 0, 0], 0),
    ({"OFF-A": 1}, "2026-12-01T08:00:00Z", [0, 1, 0], 1),
    ({"OFF-A": 1}, "2026-11-30T12:00:01Z", [0, 1, 0], 1),
])
def test_daily_fefo_and_expiry_boundary(inputs, basket, arrival, short, ending):
    three_days(inputs)
    edit(inputs, "offers", arrival_at=arrival)
    result = evaluate(inputs, basket, days=3)
    assert [d.shortage for d in result.stock] == short
    assert [d.expired_physical for d in result.stock] == [3, 0, 0]
    assert result.stock[0].issued == (("lot", "LOT-OPEN", 2),)
    assert result.stock[-1].closing_usable == ending
    headers, rows = read_table(inputs, "lots")
    write_table(inputs, "lots", headers, reversed(rows))
    assert evaluate(inputs, basket, days=3) == result


def test_only_confirmed_remaining_inbound_and_free_units(inputs):
    edit(inputs, "items", capacity_units=15)
    edit(inputs, "lots", on_hand=4, damaged=1, reserved=1, quarantined=1)
    for status, key in [("CONFIRMED", "IN"), ("PENDING", "PEND")]:
        add_row(inputs, "inbound", inbound_line_id=key, source_ref=key, sku_id="SKU-DEMO", lot_ref=key,
                status=status, ordered_units=4, received_units=1, cancelled_units=1,
                arrival_at="2026-11-30T09:00:00Z", last_usable_date="2026-11-30", currency="JOD")
    result = evaluate(inputs, {})
    assert result.stock[-1].issued == (("inbound", "IN", 2), ("lot", "LOT-OPEN", 1))
    assert (result.stock[-1].peak_physical, result.stock[-1].shortage, result.stock[-1].closing_usable) == (6, 1, 0)


def test_target_only_end_stock_and_capacity_before_draw(inputs):
    edit(inputs, "policy", basis="TARGET")
    edit(inputs, "targets", target_kind="END_STOCK", hard_min_units=4)
    report = run(inputs)
    assert evaluate_basket(report, {"OFF-C": 1}, draw_at=draws()).result.feasible
    assert ("TARGET_FLOOR", "TGT-1") in evaluate_basket(report, {}, draw_at=draws()).result.violations
    edit(inputs, "policy", basis="SCENARIO")
    edit(inputs, "lots", on_hand=1)
    result = evaluate(inputs, {"OFF-C": 1})
    assert ("CAPACITY", "SKU-DEMO@2026-11-30") in result.violations
    assert result.stock[-1].closing_usable == 1


def installment(inputs, seq, due, num, den):
    add_row(inputs, "installments", terms_id="TERM-A", seq=seq, due_at=due, share_num=num, share_den=den)


def cash_event(inputs, key, kind, amount, at, commitment=None):
    add_row(inputs, "cash_events", event_id=key, event_type=kind, commitment_ref=commitment or key,
            source_ref=commitment or key, amount=amount, currency="JOD", event_at=at)


def test_cash_beyond_service_horizon_and_duplicate_debt(inputs):
    edit(inputs, "policy", reserve_cash="1", budget_remaining="6")
    edit(inputs, "offers", pack_price="6")
    edit(inputs, "installments", due_at=CUTOFF.isoformat(), share_den=2)
    installment(inputs, 2, "2026-12-02T08:00:00Z", 1, 2)
    for event_id in ("OLD", "EXPORT-2"):
        cash_event(inputs, event_id, "EXISTING_PAYABLE", "4", "2026-11-30T08:00:00Z", "ORIGINAL")
    cash_event(inputs, "RECEIPT", "CONFIRMED_RECEIPT", "1", "2026-12-01T08:00:00Z")
    result = evaluate(inputs, {"OFF-A": 1})
    assert result.feasible and [point.surplus for point in result.cash] == [6000, 2000, 3000, 0]
    change(inputs, "cash_events", "amount", "0.999", 2)
    result = evaluate(inputs, {"OFF-A": 1})
    assert result.cash[-1].surplus == -1
    assert ("LIQUIDITY", "2026-12-02T08:00:00+00:00") in result.violations
    cash_event(inputs, "RESERVE", "RESERVE_SET", "0", "2026-12-02T08:00:00Z")
    assert evaluate(inputs, {"OFF-A": 1}).feasible


def test_payment_before_same_day_receipt_and_separate_budget_constraint(inputs):
    edit(inputs, "policy", opening_cash="0", budget_remaining="0.999")
    cash_event(inputs, "C", "CONFIRMED_RECEIPT", "1", "2026-11-30T08:00:01Z")
    result = evaluate(inputs, {"OFF-A": 1})
    assert {code for code, key in result.violations} == {"BUDGET", "LIQUIDITY"}
    assert result.cash[-1].balance == 0
    assert min(p.surplus for p in result.cash) == -1000


@pytest.mark.parametrize("price,alloc", [("0.004", [2, 1, 1]), ("0.005", [2, 2, 1])])
def test_installment_residuals_require_confirmed_rule(inputs, price, alloc):
    edit(inputs, "offers", pack_price=price)
    edit(inputs, "installments", share_den=3)
    installment(inputs, 3, "2026-12-03T08:00:00Z", 1, 3)
    installment(inputs, 2, "2026-12-02T08:00:00Z", 1, 3)
    with pytest.raises(ValueError, match="allocation"):
        evaluate(inputs, {"OFF-A": 1})
    invoice, = evaluate(inputs, {"OFF-A": 1}, largest_remainder_terms={"TERM-A"}).invoices
    assert [amount for _, _, amount in invoice.payments] == alloc
    assert sum(alloc) == invoice.total


@pytest.mark.parametrize("basket", [{"OFF-A": True}, {"OFF-A": 1.0}, {"OFF-A": -1}, {"UNKNOWN": 0}])
def test_invalid_basket_never_yields_result(inputs, basket):
    with pytest.raises(ValueError, match="basket line"):
        evaluate(inputs, basket)


def test_pack_limits_and_missing_scenario_or_draw(inputs):
    assert ("PACK_LIMIT", "OFF-A") in evaluate(inputs, {"OFF-A": 2}).violations
    report = run(inputs)
    with pytest.raises(ValueError, match="draw"):
        evaluate_basket(report, {}, scenario_id="SCN-DEMO", draw_at={})
    with pytest.raises(ValueError, match="coverage"):
        evaluate_basket(report, {}, scenario_id="OTHER", draw_at=draws())
    with pytest.raises(ValueError, match="BLOCKED"):
        evaluate_basket(run(inputs, max_age={}), {}, scenario_id="SCN-DEMO", draw_at=draws())
    change(inputs, "items", "net_sale_unit", "")
    assert states(run(inputs))["scenario_profit"] == "BLOCKED"
    assert evaluate(inputs, {"OFF-A": 1}).feasible


@pytest.mark.parametrize("quantity,exit_units,works", [(0, None, False), (1, None, False),
                                                      (2, None, True), (1, 1, True), (0, 3, False)])
def test_quarantine_evidence_uses_aggregate_or_subsequent_posting(inputs, quantity, exit_units, works):
    edit(inputs, "lots", on_hand=2, quarantined=quantity)
    add_reconciled_return(inputs, "R", 2)
    if exit_units is not None:
        edit(inputs, "returns", event_at="2026-11-29T06:00:00Z")
        edit(inputs, "return_evidence", posting_at="2026-11-29T06:01:00Z",
             quarantine_exit_ref="POST-OUT", quarantine_exit_units=exit_units,
             quarantine_exit_at="2026-11-29T07:00:00Z")
    report = run(inputs)
    assert (states(report)["target_planning"] == "READY") is works
    if not works:
        assert {"QUARANTINE_BALANCE", "INVALID_QUARANTINE_EXIT"} & codes(report)


def test_two_individually_possible_returns_cannot_share_one_quarantined_unit(inputs):
    edit(inputs, "lots", on_hand=2, quarantined=1)
    add_reconciled_return(inputs, "R1", 1)
    add_reconciled_return(inputs, "R2", 1)
    assert "QUARANTINE_BALANCE" in codes(run(inputs))


@pytest.mark.parametrize("fault", ["tax", "installment", "cash", "fefo", "constraint"])
def test_verifier_blocks_corrupted_primary_result(inputs, monkeypatch, fault):
    original = financial_core.calculate

    def corrupted(case):
        result = original(case)
        invoice, = result.invoices
        if fault == "tax":
            return replace(result, invoices=(replace(invoice, tax=invoice.tax + 1),))
        if fault == "installment":
            seq, at, amount = invoice.payments[0]
            return replace(result, invoices=(replace(invoice, payments=((seq, at, amount - 1),)),))
        if fault == "cash":
            return replace(result, cash=result.cash[:-1])
        if fault == "fefo":
            last = result.stock[-1]
            return replace(result, stock=(*result.stock[:-1], replace(last, issued=(("offer", "OTHER", 1),))))
        return replace(result, violations=())

    monkeypatch.setattr(financial_core, "calculate", corrupted)
    with pytest.raises(VerificationError):
        evaluate(inputs, {"OFF-A": 2})


def test_five_day_architecture_example_and_zero_purchase_comparison(inputs):
    edit(inputs, "items", capacity_units=30)
    edit(inputs, "policy", horizon_end="2026-12-03", reserve_cash="1.5",
         opening_cash="6.4", budget_remaining="5.5")
    edit(inputs, "lots", on_hand=8, reserved=1)
    edit(inputs, "targets", due_date="2026-12-03", target_kind="END_STOCK", target_units=5, hard_min_units=0)
    edit(inputs, "offers", units_per_pack=4, pack_price="2.375", max_packs=2)
    edit(inputs, "supplier_terms", final_order_fee="0.250")
    add_row(inputs, "inbound", inbound_line_id="IN", sku_id="SKU-DEMO", lot_ref="L", status="CONFIRMED",
            ordered_units=2, received_units=0, cancelled_units=0, arrival_at="2026-11-30T08:00:00Z",
            last_usable_date="2027-02-01", currency="JOD")
    headers, rows = read_table(inputs, "scenarios")
    write_table(inputs, "scenarios", headers, [{**rows[0], "demand_date": day.isoformat(), "expected_units": 2}
                                               for day in draws(5)])
    zero, one, two = [evaluate(inputs, {"OFF-A": qty}, days=5) for qty in range(3)]
    assert [r.committed_fils for r in (zero, one, two)] == [0, 2625, 5000]
    assert [r.cash[-1].surplus for r in (zero, one, two)] == [4900, 2275, -100]
    assert [sum(day.shortage for day in r.stock) for r in (zero, one, two)] == [1, 0, 0]
    assert one.stock[-1].closing_usable == 3
    assert not two.feasible


def test_two_sku_supplier_minimum_is_one_order(inputs):
    clone(inputs, "items", sku_id="B", capacity_units=6)
    clone(inputs, "targets", target_id="TGT-B", sku_id="B", target_units=6, hard_min_units=6)
    headers, rows = read_table(inputs, "scenarios")
    write_table(inputs, "scenarios", headers, rows + [{**r, "sku_id":"B",
                "expected_units": 6 if r["demand_date"] == "2026-11-30" else 0} for r in rows])
    edit(inputs, "policy", opening_cash="8", budget_remaining="8")
    edit(inputs, "offers", units_per_pack=4, pack_price="3")
    edit(inputs, "offers", 1, sku_id="B", units_per_pack=6, terms_id="TERM-A", pack_price="4")
    edit(inputs, "supplier_terms", min_goods="7", final_order_fee="1")
    basket = {"OFF-A": 1, "OFF-B": 1}
    result = evaluate(inputs, basket)
    assert result.feasible and result.invoices[0].total == 8000
    assert sum(day.shortage for day in result.stock) == 0
    assert ("TARGET_FLOOR", "TGT-B") in evaluate(inputs, {"OFF-A": 1}).violations
    change(inputs, "policy", "opening_cash", "7.999")
    assert evaluate(inputs, basket).cash[-1].surplus == -1


@pytest.mark.parametrize("opening,pack,expected,bound", [
    (0, 4, "FEASIBLE", (4, 4)), (2, 4, "INDETERMINATE", (4, 6)), (0, 5, "INFEASIBLE", (5, 5)),
])
def test_late_delivery_costs_cash_without_covering_service(inputs, opening, pack, expected, bound):
    edit(inputs, "targets", hard_min_units=0)
    edit(inputs, "lots", on_hand=opening, reserved=opening)
    edit(inputs, "offers", arrival_at="2026-12-02T08:00:00Z", units_per_pack=pack)
    result = evaluate(inputs, {"OFF-A": 1})
    assert result.committed_fils == 1000 and result.cash[-1].balance == 9000
    assert result.stock[-1].shortage == 4
    assert result.future_capacity[0][2:] == bound
    assert result.status == expected


def test_fefo_ties_use_receipt_instant_then_lot_id(inputs):
    edit(inputs, "items", capacity_units=8)
    edit(inputs, "lots", on_hand=2, lot_id="Z", available_from="2026-11-27T08:00:00Z")
    clone(inputs, "lots", lot_id="B", available_from="2026-11-28T08:00:00Z")
    clone(inputs, "lots", lot_id="A", available_from="2026-11-28T08:00:00Z")
    assert evaluate(inputs, {}).stock[-1].issued == (("lot", "Z", 2), ("lot", "A", 2))


def test_supplier_contract_ambiguity_stops_evaluation(inputs):
    edit(inputs, "supplier_terms", 1, supplier_id="A")
    with pytest.raises(ValueError, match="competing contract"):
        evaluate(inputs, {"OFF-A": 1, "OFF-B": 1})
    edit(inputs, "offers", 1, terms_id="TERM-A", tax_rate="0.10")
    edit(inputs, "supplier_terms", rounding_stage="INVOICE")
    with pytest.raises(ValueError, match="subtotal policy"):
        evaluate(inputs, {"OFF-A": 1, "OFF-B": 1})


def test_zero_budget_zero_demand_and_zero_price(inputs):
    edit(inputs, "policy", budget_remaining="0", opening_cash="0")
    edit(inputs, "targets", target_units=0, hard_min_units=0)
    change(inputs, "scenarios", "expected_units", "0")
    assert evaluate(inputs, {}).feasible
    assert {code for code, _ in evaluate(inputs, {"OFF-A": 1}).violations} == {"BUDGET", "LIQUIDITY"}
    edit(inputs, "offers", pack_price="0")
    free = evaluate(inputs, {"OFF-A": 1})
    assert free.feasible and free.committed_fils == 0 and free.stock[-1].closing_usable == 1


def test_quarantined_return_never_supplies_demand(inputs):
    edit(inputs, "lots", on_hand=2, quarantined=2)
    add_reconciled_return(inputs, "R", 2)
    result = evaluate(inputs, {})
    assert result.stock[-1].closing_usable == 0
    assert result.stock[-1].shortage == 4
    assert result.cash[0].receipts == 0


def test_quarantine_exit_cannot_predate_posting_or_be_reused(inputs):
    edit(inputs, "lots", on_hand=2, quarantined=0)
    for index, ref in enumerate(("R1", "R2")):
        add_reconciled_return(inputs, ref, 1)
        edit(inputs, "returns", index, event_at="2026-11-29T06:00:00Z")
        edit(inputs, "return_evidence", index, posting_at="2026-11-29T06:01:00Z",
             quarantine_exit_ref="SAME", quarantine_exit_units=1, quarantine_exit_at="2026-11-29T07:00:00Z")
    assert "DUPLICATE_RETURN_POSTING" in codes(run(inputs))
    edit(inputs, "return_evidence", 1, quarantine_exit_ref="OTHER", quarantine_exit_at="2026-11-29T06:00:00Z")
    assert "INVALID_QUARANTINE_EXIT" in codes(run(inputs))


def test_independent_payment_sum_detects_wrong_public_total(inputs, monkeypatch):
    from robocraft.basket import Invoice

    monkeypatch.setattr(Invoice, "total", property(lambda inv: inv.net + inv.tax + inv.fee + 1))
    with pytest.raises(VerificationError):
        evaluate(inputs, {"OFF-A": 1})


def test_xlsx_and_csv_normal_entry_points_evaluate_identically():
    options = {"draw_at": draws(), "scenario_id": "SCN-DEMO"}
    csv = evaluate_basket(run(TEMPLATES / "csv"), {"OFF-B": 1, "OFF-A": 1}, **options)
    xlsx = evaluate_basket(run(TEMPLATES / "purchasing.xlsx"), {"OFF-A": 1, "OFF-B": 1}, **options)
    assert xlsx.result == csv.result
    assert xlsx.result.committed_fils == 3000
    assert xlsx.evidence_refs != csv.evidence_refs


def test_fractional_price_at_max_supported_precision(inputs):
    edit(inputs, "supplier_terms", price_scale=18)
    edit(inputs, "offers", pack_price="1.234499999999999999")
    assert evaluate(inputs, {"OFF-A": 1}).committed_fils == 1234
    edit(inputs, "offers", pack_price="1.234500000000000001")
    assert evaluate(inputs, {"OFF-A": 1}).committed_fils == 1235
