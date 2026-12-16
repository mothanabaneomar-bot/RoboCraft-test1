from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from conftest import CUTOFF, SYNTHETIC_LIMITS, add_row, change, codes, read_table, run, states, write_table
from robocraft.contracts import CashEvent, Scenario
from test_validation import decision


def add_cash(inputs, event_id, event_type="EXISTING_PAYABLE", **overrides):
    add_row(inputs, "cash_events", **{
        "event_id": event_id, "event_type": event_type, "commitment_ref": "TX-1",
        "event_at": "2026-11-30T08:00:00Z", "amount": "1.000", "currency": "JOD",
        "source_ref": "LEDGER-1", **overrides,
    })


@pytest.mark.parametrize("kind", ["EXISTING_PAYABLE", "CONFIRMED_RECEIPT"])
def test_same_transaction_under_different_event_ids_is_counted_once(inputs, kind):
    add_cash(inputs, "EXPORT-A", kind)
    add_cash(inputs, "EXPORT-B", kind, event_at="2026-11-30T11:00:00+03:00")
    report = run(inputs)
    events = [row for row in report.financial_inputs("liquidity") if isinstance(row, CashEvent)]
    assert [event.amount for event in events] == [Decimal("1.000")]
    assert codes(report) == {"DUPLICATE"}


def test_cash_installments_remain_distinct_even_at_same_instant(inputs):
    add_cash(inputs, "A", installment_ref="INV-1/1", source_ref="LEDGER-1/LINE-1")
    add_cash(inputs, "B", installment_ref="INV-1/2", source_ref="LEDGER-1/LINE-2")
    add_cash(inputs, "B-REEXPORT", installment_ref="INV-1/2", source_ref="LEDGER-1/LINE-2")
    assert len([row for row in run(inputs).financial_inputs("liquidity") if isinstance(row, CashEvent)]) == 2
    add_cash(inputs, "WHOLE")
    assert "MIXED_COMMITMENT" in codes(run(inputs))


@pytest.mark.parametrize("altered,code", [
    ({"commitment_ref": "SECOND-ID"}, "CASH_IDENTITY_CONFLICT"),
    ({"amount": "2.000"}, "SOURCE_CONFLICT"),
    ({"installment_ref": "ALIAS"}, "CASH_IDENTITY_CONFLICT"),
])
def test_ambiguous_cash_evidence_blocks_projection(inputs, altered, code):
    add_cash(inputs, "A")
    add_cash(inputs, "B", **altered)
    report = run(inputs)
    assert code in codes(report)
    with pytest.raises(ValueError, match="liquidity is BLOCKED"):
        report.financial_inputs("liquidity")


def test_review_cannot_predate_anomaly_evidence(inputs):
    options = {"warn_above": {("offers", "pack_price"): Decimal("7")}}
    report = run(inputs, **options)
    issue = next(i for i in report.issues if i.code == "ANOMALY")
    review = decision(report, issue, "CONFIRM_ANOMALY")
    early = replace(review, decided_at=CUTOFF - timedelta(seconds=1))
    replay = run(inputs, reviews=[early], **options)
    assert {"ANOMALY", "INVALID_REVIEW"} <= codes(replay)
    assert run(inputs, reviews=[review], **options).applied_reviews == (review,)


def test_source_resolution_must_follow_all_competing_evidence(inputs, tmp_path):
    headers, rows = read_table(inputs, "offers")
    folder = tmp_path / "ledger"
    later = {**rows[0], "pack_price": "1.250", "known_at": CUTOFF.isoformat()}
    write_table(folder, "offers", headers, [later])
    early_time = CUTOFF - timedelta(hours=1)
    change(inputs, "offers", "known_at", early_time.isoformat())
    change(inputs, "offers", "effective_at", early_time.isoformat())
    paths = [inputs, folder / "offers.csv"]
    report = run(paths)
    issue = next(i for i in report.issues if i.code == "SOURCE_CONFLICT")
    early_source = next(r.origin.ref for r in report.originals if r.value.known_at == early_time)
    review = decision(report, issue, "SELECT_SOURCE", early_source)
    assert run(paths, reviews=[review]).applied_reviews == (review,)
    early = replace(review, decided_at=early_time)
    result = run(paths, reviews=[early])
    assert {"SOURCE_CONFLICT", "INVALID_REVIEW"} <= codes(result)


@pytest.mark.parametrize("opts,missing", [
    ({"max_age": {}}, "freshness_policy:cash_events"),
    ({"warn_above": {}}, "anomaly_policy:cash_events.amount"),
    ({"business_tz": None}, "missing pharmacy business timezone"),
])
def test_missing_safeguards_block_financial_inputs(inputs, opts, missing):
    report = run(inputs, **opts)
    assert report.accepted
    assert any(missing in row.limitations for row in report.readiness if row.capability == "liquidity")
    with pytest.raises(ValueError, match="liquidity is BLOCKED"):
        report.financial_inputs("liquidity")


def test_missing_only_profit_limit_preserves_target_planning(inputs):
    limits = dict(SYNTHETIC_LIMITS)
    del limits["items", "net_sale_unit"]
    report = run(inputs, warn_above=limits)
    assert report.financial_inputs("target_planning")
    with pytest.raises(ValueError, match=r"anomaly_policy:items\.net_sale_unit"):
        report.financial_inputs("scenario_profit")


def add_reconciled_return(inputs, movement_id, units, *, original_units=2, posting_ref=None, credit_ref=None):
    add_row(inputs, "returns", movement_id=movement_id, sale_or_order_ref="ORIGINAL-1",
            sku_id="SKU-DEMO", lot_id="LOT-OPEN", return_type="CUSTOMER",
            event_at=CUTOFF.isoformat(), units=units, stock_disposition="QUARANTINE",
            credit_ref=credit_ref)
    add_row(inputs, "return_evidence", movement_id=movement_id, original_line_ref="ORIGINAL-1",
            original_at="2026-11-28T08:00:00Z", original_units=original_units, return_type="CUSTOMER",
            sku_id="SKU-DEMO", lot_id="LOT-OPEN", posting_ref=posting_ref or movement_id,
            stock_snapshot_ref="SYNTHETIC-lots-1", posting_at=CUTOFF.isoformat(),
            posted_units=units, stock_disposition="QUARANTINE")


def test_returns_reconcile_cumulatively_and_do_not_reapply_stock_movements(inputs):
    change(inputs, "lots", "on_hand", "2")
    change(inputs, "lots", "quarantined", "2")
    add_reconciled_return(inputs, "R1", 1)
    add_reconciled_return(inputs, "R2", 1)
    report = run(inputs)
    assert not report.has_blockers
    projected = report.financial_inputs("target_planning")
    assert not any(hasattr(row, "movement_id") for row in projected)
    assert [row.on_hand for row in projected if hasattr(row, "on_hand")] == [2]
    add_reconciled_return(inputs, "R3", 1)
    assert "RETURN_QUANTITY" in codes(run(inputs))
    assert states(run(inputs))["target_planning"] == "BLOCKED"


@pytest.mark.parametrize("field,bad", [
    ("posted_units", 2), ("stock_snapshot_ref", "OTHER"), ("original_line_ref", "OTHER"),
])
def test_return_quantity_and_evidence_must_match(inputs, field, bad):
    add_reconciled_return(inputs, "R1", 1)
    change(inputs, "return_evidence", field, bad)
    assert "RETURN_UNRECONCILED" in codes(run(inputs))


def test_return_posting_cannot_be_reused(inputs):
    add_reconciled_return(inputs, "A", 1, posting_ref="DUP")
    add_reconciled_return(inputs, "B", 1, posting_ref="DUP")
    assert "DUPLICATE_RETURN_POSTING" in codes(run(inputs))


def test_credit_claim_never_becomes_a_verified_receipt(inputs):
    add_reconciled_return(inputs, "A", 1, credit_ref="CREDIT-1")
    add_cash(inputs, "R", "CONFIRMED_RECEIPT", commitment_ref="CREDIT-1")
    report = run(inputs)
    assert "UNVERIFIED_RETURN_CREDIT" in codes(report)
    assert not any(isinstance(row.value, CashEvent) for row in report.accepted)
    with pytest.raises(ValueError, match="liquidity is BLOCKED"):
        report.financial_inputs("liquidity")


def test_incomplete_profit_does_not_leak_into_financial_input_projection(inputs):
    change(inputs, "items", "variable_sale_unit", "")
    report = run(inputs)
    assert all(not isinstance(row, Scenario) for row in report.financial_inputs("target_planning"))
    with pytest.raises(ValueError, match="missing scenario sales or margin inputs"):
        report.financial_inputs("scenario_profit")
    change(inputs, "items", "variable_sale_unit", "0")
    assert any(isinstance(row, Scenario) for row in run(inputs).financial_inputs("scenario_profit"))


def test_pharmacy_midnight_and_expiry_are_invariant_to_cutoff_spelling(inputs):
    zone = timezone(timedelta(hours=3))
    cutoff = datetime.fromisoformat("2026-11-29T21:00:00+00:00")
    change(inputs, "policy", "as_of", cutoff.isoformat())
    change(inputs, "offers", "arrival_at", cutoff.isoformat())
    change(inputs, "offers", "last_usable_date", "2026-11-29")
    change(inputs, "targets", "due_date", "2026-11-29")
    as_utc = run(inputs, as_of=cutoff, business_tz=zone)
    local = run(inputs, as_of=cutoff.astimezone(zone), business_tz=zone)
    assert {"OFFER_TIMING", "OUTSIDE_HORIZON"} <= codes(as_utc)
    assert as_utc.to_dict() == local.to_dict()
    change(inputs, "offers", "last_usable_date", "2026-11-30")
    assert "OFFER_TIMING" not in codes(run(inputs, as_of=cutoff, business_tz=zone))


def test_daily_forecast_uses_closed_days_and_only_available_evidence(inputs):
    zone = timezone(timedelta(hours=3))
    midnight = datetime.fromisoformat("2026-11-29T21:00:00+00:00")
    add_row(inputs, "sales", sku_id="SKU-DEMO", sales_date="2026-11-29", units_sold=2,
            availability_state="AVAILABLE", day_complete="false")
    add_row(inputs, "sales", sku_id="SKU-DEMO", sales_date="2026-11-29", units_sold=3,
            availability_state="AVAILABLE", day_complete="true", known_at=midnight.isoformat(),
            effective_at=midnight.isoformat())
    assert run(inputs, as_of=midnight - timedelta(seconds=1), business_tz=zone).forecast_observations() == ()
    assert [s.units_sold for s in run(inputs, as_of=midnight, business_tz=zone).forecast_observations()] == [3]
    change(inputs, "sales", "known_at", (midnight - timedelta(seconds=1)).isoformat(), 1)
    report = run(inputs, as_of=midnight, business_tz=zone)
    assert "PREMATURE_DAILY_CLOSE" in codes(report)
    assert report.forecast_observations() == ()


def test_decision_record_points_to_current_scope():
    root = Path(__file__).resolve().parents[1]
    decisions = (root / "CURRENT_DECISIONS.md").read_text(encoding="utf-8")
    assert "(docs/test1_RoboCraft_Dual_Track.docx)" not in decisions
    assert "[approved architecture](docs/DESIGN_DRAFT.md)" in decisions
    assert (root / "docs" / "DESIGN_DRAFT.md").is_file()
