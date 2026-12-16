import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from conftest import CUTOFF, add_row, change, codes, read_table, run, states, write_table
from robocraft import ReviewDecision
from robocraft.contracts import TABLES


CASES = json.loads((Path(__file__).parent / "fixtures" / "invalid_cells.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("table,field,value,code", CASES, ids=[f"{t}-{f}-{v}" for t, f, v, c in CASES])
def test_invalid_cells(inputs, table, field, value, code):
    change(inputs, table, field, value)
    report = run(inputs)
    assert code in codes(report)
    assert report.has_blockers
    assert states(report)["financial_approval"] == "BLOCKED"


def test_duplicate_counts_once_and_preserves_both(inputs):
    report = run([inputs, inputs / "offers.csv"])
    assert len(report.originals) == 18 and len(report.accepted) == 15
    assert codes(report) == {"DUPLICATE"}
    assert not report.has_blockers


def decision(report, issue, action, selected_ref=None):
    return ReviewDecision(
        report.tenant_id,
        issue.identity(report.tenant_id, report.as_of),
        action,
        "synthetic-pharmacist",
        CUTOFF,
        "Checked source document",
        selected_ref,
    )


def test_review_conflict_shows_values_sources_and_times(inputs, tmp_path):
    other = tmp_path / "second"
    header, rows = read_table(inputs, "offers")
    changed = {**rows[0], "source_ref": "SYNTHETIC-SECOND", "pack_price": "1.500"}
    write_table(other, "offers", header, [changed])
    paths = [inputs, other / "offers.csv"]
    report = run(paths)
    conflict = next(i for i in report.issues if i.code == "SOURCE_CONFLICT")
    entry = next(i for i in report.to_dict()["issues"] if i["code"] == "SOURCE_CONFLICT")
    assert {e["source_ref"] for e in entry["evidence"]} == {"SYNTHETIC-offers-1", "SYNTHETIC-SECOND"}
    assert {e["value"] for e in entry["evidence"]} == {"pack_price=1.000", "pack_price=1.500"}
    assert all(e["effective_at"] and e["known_at"] for e in entry["evidence"])
    chosen = next(e["ref"] for e in entry["evidence"] if e["source_ref"] == "SYNTHETIC-SECOND")
    review = decision(report, conflict, "SELECT_SOURCE", chosen)
    resolved = run(paths, reviews=[review])
    assert not resolved.has_blockers and resolved.applied_reviews == (review,)
    assert len(resolved.originals) == 16 and len(resolved.accepted) == 15
    assert next(r.value.pack_price for r in resolved.accepted if r.origin.ref == chosen) == Decimal("1.5")
    assert "INVALID_REVIEW" in codes(run(paths, tenant_id="other", reviews=[review]))
    assert "INVALID_REVIEW" in codes(run(paths, reviews=[replace(review, selected_ref="invalid")]))
    change(other, "offers", "pack_price", "1.600")
    assert "INVALID_REVIEW" in codes(run(paths, reviews=[review]))


def test_unusual_valid_requires_confirmation_and_cannot_waive_constraint(inputs):
    options = {"warn_above": {("offers", "pack_price"): Decimal("7")}}
    report = run(inputs, **options)
    issue = next(i for i in report.issues if i.code == "ANOMALY")
    approved = decision(report, issue, "CONFIRM_ANOMALY")
    assert report.has_blockers and len(report.accepted) == 14
    valid = run(inputs, reviews=[approved], **options)
    assert not valid.has_blockers and len(valid.accepted) == 15
    assert valid.applied_reviews == (approved,)
    assert any(dict(r.raw).get("pack_price") == "10.000" for r in valid.originals)
    for invalid in (replace(approved, reason=""), replace(approved, decided_at=CUTOFF + timedelta(hours=1))):
        assert "INVALID_REVIEW" in codes(run(inputs, reviews=[invalid], **options))
    change(inputs, "offers", "units_per_pack", "0", 2)
    result = run(inputs, reviews=[approved], **options)
    assert {"PACK_CONSTRAINT", "INVALID_REVIEW"} <= codes(result)
    assert result.applied_reviews == ()


def test_dated_snapshot_ignores_future_revision(inputs, tmp_path):
    headers, rows = read_table(inputs, "offers")
    folder = tmp_path / "revisions"
    write_table(
        folder, "offers", headers, [{**rows[0], "pack_price": "222", "known_at": "2026-12-01T00:00:00Z"}]
    )
    result = run([inputs, folder / "offers.csv"])
    assert codes(result) == {"EXCLUDED_EVIDENCE"}
    assert not result.has_blockers and len(result.originals) == 16
    assert [r.value for r in result.accepted] == [r.value for r in run(inputs).accepted]


def test_freshness_is_explicit_and_partial(inputs):
    change(inputs, "scenarios", "effective_at", "2026-11-01T00:00:00Z")
    result = run(inputs, max_age={table: timedelta(days=7) for table in TABLES})
    assert codes(result) == {"STALE"}
    assert states(result)["target_planning"] == "READY" and states(result)["scenario_profit"] == "BLOCKED"
    assert states(result)["financial_approval"] == "BLOCKED"


def test_expiry_and_outstanding_inbound(inputs):
    add_row(
        inputs,
        "inbound",
        inbound_line_id="I",
        sku_id="SKU-DEMO",
        lot_ref="L",
        status="CONFIRMED",
        ordered_units=5,
        received_units=1,
        cancelled_units=1,
        arrival_at="2026-11-30T10:00:00Z",
        last_usable_date="2026-11-30",
        currency="JOD",
    )
    report = run(inputs)
    assert not report.has_blockers and states(report)["scenario_profit"] == "BLOCKED"
    change(inputs, "inbound", "last_usable_date", "2026-11-29")
    assert "UNUSABLE_INBOUND" in codes(run(inputs))
    change(inputs, "inbound", "received_units", "5")
    assert "INBOUND_BALANCE" in codes(run(inputs))
    change(inputs, "lots", "on_hand", "1")
    change(inputs, "lots", "last_usable_date", "")
    assert "UNKNOWN_EXPIRY" in codes(run(inputs))


def test_returns_are_separate_movements(inputs):
    add_row(
        inputs,
        "returns",
        movement_id="R1",
        sale_or_order_ref="S1",
        sku_id="SKU-DEMO",
        lot_id="LOT-OPEN",
        return_type="CUSTOMER",
        event_at=CUTOFF.isoformat(),
        units=1,
        stock_disposition="QUARANTINE",
    )
    assert "RETURN_UNRECONCILED" in codes(run(inputs))
    add_row(
        inputs, "return_evidence", movement_id="R1", original_line_ref="S1",
        original_at="2026-11-28T08:00:00Z", original_units=1,
        return_type="CUSTOMER", sku_id="SKU-DEMO", lot_id="LOT-OPEN",
        posting_ref="POST-1", stock_snapshot_ref="SYNTHETIC-lots-1",
        posting_at=CUTOFF.isoformat(), posted_units=1, stock_disposition="QUARANTINE",
    )
    change(inputs, "lots", "on_hand", "1")
    change(inputs, "lots", "quarantined", "1")
    good = run(inputs)
    assert not good.has_blockers
    assert next(r.value for r in good.accepted if r.origin.table == "returns").credit_ref is None
    change(inputs, "returns", "stock_disposition", "REMOVED")
    assert "RETURN_MOVEMENT" in codes(run(inputs))
    change(inputs, "returns", "return_type", "SUPPLIER")
    change(inputs, "returns", "lot_id", "UNKNOWN")
    assert "UNKNOWN_LOT" in codes(run(inputs))


def test_payment_fractions_after_horizon_and_obligations(inputs):
    headers, rows = read_table(inputs, "installments")
    split = {**rows[0], "share_num": "1", "share_den": "3"}
    deferred = {**split, "seq": "2", "share_num": "2", "due_at": "2027-01-03T08:00:00Z"}
    write_table(inputs, "installments", headers, [split, deferred, *rows[1:]])
    add_row(
        inputs,
        "cash_events",
        event_id="E1",
        commitment_ref="OLD",
        event_type="EXISTING_PAYABLE",
        event_at="2027-01-02T08:00:00Z",
        amount="0.001",
        currency="JOD",
    )
    report = run(inputs)
    assert not report.has_blockers and states(report)["liquidity"] == "READY"
    assert [r.value.amount for r in report.accepted if r.origin.table == "cash_events"] == [Decimal("0.001")]
    change(inputs, "cash_events", "amount", "0.0001")
    assert "FRACTIONAL_FILS" in codes(run(inputs))


def test_forecasting_never_certified_by_synthetic_sales(inputs):
    add_row(
        inputs,
        "sales",
        sku_id="SKU-DEMO",
        sales_date="2026-11-28",
        units_sold=0,
        availability_state="STOCKOUT",
        day_complete="true",
    )
    assert states(run(inputs))["forecast"] == "BLOCKED"
    change(inputs, "sales", "availability_state", "AVAILABLE")
    assert states(run(inputs))["forecast"] == "LIMITED"
    change(inputs, "sales", "availability_state", "CLOSED")
    change(inputs, "sales", "units_sold", 1)
    assert "CLOSED_SALE" in codes(run(inputs))


def test_missing_scenario_day_is_not_zero(inputs):
    headers, rows = read_table(inputs, "scenarios")
    write_table(inputs, "scenarios", headers, rows[:1])
    report = run(inputs)
    assert states(report)["scenario_profit"] == "BLOCKED"
    assert states(report)["target_planning"] == "READY"


def test_unreconciled_past_cash_never_counted_again(inputs):
    add_row(
        inputs,
        "cash_events",
        event_id="E",
        commitment_ref="C",
        event_type="CONFIRMED_RECEIPT",
        event_at="2026-11-28T08:00:00Z",
        amount="400.000",
        currency="JOD",
    )
    report = run(inputs)
    assert "PAST_CASH_EVENT" in codes(report)
    assert states(report)["liquidity"] == "BLOCKED"


def test_conflicting_sku_units_never_converted_implicitly(inputs, tmp_path):
    headers, rows = read_table(inputs, "items")
    other = tmp_path / "second"
    write_table(other, "items", headers, [{**rows[0], "base_unit": "BOX", "effective_at": ""}])
    paths = [inputs, other / "items.csv"]
    report = run(paths)
    conflict = next(i for i in report.to_dict()["issues"] if i["code"] == "SOURCE_CONFLICT")
    assert {e["value"] for e in conflict["evidence"]} == {"base_unit=UNIT", "base_unit=BOX"}
    assert any(e["effective_at"] is None for e in conflict["evidence"])
    assert states(report)["target_planning"] == "BLOCKED"
    assert run(reversed(paths)).to_dict()["issues"] == report.to_dict()["issues"]


def test_expired_physical_stock_retained_and_quote_expiry_inclusive(inputs):
    change(inputs, "lots", "last_usable_date", "2026-11-28")
    change(inputs, "lots", "on_hand", "1")
    change(inputs, "offers", "last_usable_date", "2026-11-30")
    report = run(inputs)
    assert not report.has_blockers
    lot = next(r.value for r in report.accepted if r.origin.table == "lots")
    assert lot.on_hand == 1 and lot.last_usable_date < CUTOFF.date()


def test_generated_workbook_reimports_and_retains_empty_tables(tmp_path):
    from tools.build_template import build
    from conftest import TEMPLATES

    output = tmp_path / "regenerated.xlsx"
    build(output)
    expected = run(TEMPLATES / "csv")
    actual = run(output)
    assert actual.issues == ()
    assert [r.value for r in expected.accepted] == [r.value for r in actual.accepted]
    assert actual.readiness == expected.readiness
