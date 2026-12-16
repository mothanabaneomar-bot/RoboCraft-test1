from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from conftest import CUTOFF, SYNTHETIC_LIMITS, run
from test_financial_core import cash_event, draws, edit
from test_profit import POLICY
from robocraft.contracts import TABLES
from robocraft.forecast import forecast
from robocraft.risk import ForecastAuthority, Change, Demand, RiskScenario, assess, differences, from_forecasts, scenario_snapshot
from tools.forecast_fixtures import snapshot

MAX_AGE = {t: timedelta(days=400) for t in TABLES}


def scenario(name="base", units=4, changes=()):
    return RiskScenario("demo", name, "SYNTH-RISK", CUTOFF, "confirmed-test", "PHARMACIST",
                        ("Fixed daily demand supplied by pharmacist",),
                        tuple(Demand("SKU-DEMO", d, units if i else 0) for i, d in enumerate(draws())), changes)


def check(inputs, scenarios, baskets=None, **kw):
    return assess(run(inputs), scenarios, baskets or {"recommended": {"OFF-A": 1, "OFF-B": 1},
                                                   "alternative": {"OFF-C": 1}},
                  cost_policy=POLICY, draw_at=draws(), max_age=MAX_AGE,
                  warn_above=SYNTHETIC_LIMITS, **kw)


def test_fixed_basket_reference_and_price_differences(inputs):
    base = run(inputs)
    results = check(inputs, (scenario(), scenario("price", changes=(Change("offers", ("OFF-A",), "pack_price", "2"),))))
    a, b = results
    assert a.mode == b.mode == "FIXED_BASKETS" and a.search is None
    assert [x.profit.contribution for x in a.baskets] == [6000, 2000]
    assert [x.shortage_units for x in a.baskets] == [1, 0]
    delta = differences(results, "base")
    assert (delta[0].contribution_fils, delta[0].commitment_fils, delta[0].minimum_surplus_fils) == (-1000, 1000, -1000)
    assert delta[1].contribution_fils == 0
    assert run(inputs) == base


@pytest.mark.parametrize("confidence", [None, "LOW", "MEDIUM", "HIGH"])
def test_subjective_confidence_has_no_financial_weight(inputs, confidence):
    result, = check(inputs, (replace(scenario(), subjective_confidence=confidence),))
    assert result.baskets[0].profit.contribution == 6000


def test_delay_shortage_expiry_and_unverified_constraints(inputs):
    delay = scenario("delay", changes=(Change("offers", ("OFF-A",), "arrival_at", "2026-12-01T08:00:00Z"),))
    low = scenario("low", 0, (Change("offers", ("OFF-A",), "last_usable_date", "2026-11-30"),))
    delayed, expired = check(inputs, (delay, low))
    assert delayed.baskets[0].shortage_units == 2
    assert delayed.baskets[0].profit.contribution == 4000
    assert expired.baskets[0].expired_units == 1
    assert expired.baskets[0].profit.expiry_loss == 1000
    ledger = expired.baskets[0].evaluation.result
    assert ledger.feasible and [(d.demand, d.required_service) for d in ledger.stock] == [(0, 0), (0, 0)]
    assert ledger.stock[-1].closing_expired == 1 and ledger.stock[-1].closing_physical == 3


def test_payment_timing_detects_first_liquidity_breach(inputs):
    edit(inputs, "policy", opening_cash="2")
    cash_event(inputs, "CASH", "CONFIRMED_RECEIPT", "10", "2026-11-30T08:00:00Z")
    early = scenario("early", changes=(Change("installments", ("TERM-A", "1"), "due_at", CUTOFF.isoformat()),
                                        Change("installments", ("TERM-B", "1"), "due_at", CUTOFF.isoformat())))
    delayed_receipt = scenario("late-receipt", changes=(Change("cash_events", ("CONFIRMED_RECEIPT", "CASH", ""),
                                                              "event_at", "2026-12-10T08:00:00Z"),))
    normal, changed = check(inputs, (scenario(), early))
    assert normal.baskets[0].minimum_surplus_fils == 2000
    assert changed.baskets[0].minimum_surplus_fils == -1000
    assert changed.baskets[0].first_liquidity_breach == CUTOFF
    # Use the actual commitment identity from the existing fixture helper.
    cash = next(r.value for r in run(inputs).accepted if r.origin.table == "cash_events")
    change = replace(delayed_receipt.changes[0], key=(cash.event_type, cash.commitment_ref, ""))
    late, = check(inputs, (replace(delayed_receipt, changes=(change,)),))
    assert late.baskets[0].minimum_surplus_fils == -1000


@pytest.mark.parametrize("field,value", [("pack_price", "-1"), ("pack_price", "NaN"),
                                         ("arrival_at", "2026-11-01T00:00:00Z")])
def test_scenario_reuses_schema_and_business_validation(inputs, field, value):
    result, = check(inputs, (scenario(changes=(Change("offers", ("OFF-A",), field, value),)),))
    assert not result.baskets and result.limitations


def test_missing_policy_missing_margin_and_anomalies_block(inputs):
    s = scenario()
    result = scenario_snapshot(run(inputs), s, max_age={}, warn_above={})
    with pytest.raises(ValueError):
        result.financial_inputs("scenario_profit")
    edit(inputs, "items", variable_sale_unit="")
    result, = check(inputs, (s,))
    assert not result.baskets


def test_scenario_confirmation_cannot_bypass_anomaly(inputs):
    result, = check(inputs, (scenario(changes=(Change("offers", ("OFF-A",), "pack_price", "1000001"),)),))
    assert not result.baskets and "ANOMALY" in result.limitations


def test_tenant_unknown_changes_and_incomplete_demand_rejected(inputs):
    for s in (replace(scenario(), tenant_id="other"), replace(scenario(), confirmation_ref=""),
              replace(scenario(), demand=scenario().demand[:1]),
              scenario(changes=(Change("offers", ("ABSENT",), "pack_price", "2"),)),
              scenario(changes=(Change("policy", ("POL-DEMO",), "budget_remaining", "100"),))):
        blocked, = check(inputs, (s,))
        assert blocked.status == "BLOCKED" and not blocked.baskets
        assert blocked.errors[0].code == "SCENARIO_INVALID"


def test_reoptimization_is_explicit_and_independently_ranked(inputs):
    fixed, = check(inputs, (scenario(),))
    replanned, = check(inputs, (scenario(),), reoptimize=True, method="exhaustive")
    assert fixed.search is None and replanned.mode == "REOPTIMIZED"
    assert replanned.search.proven_ranks == 4
    assert all(b.evaluation.result.feasible for b in replanned.baskets)
    assert replanned.baskets[0].profit.contribution == 6000
    with pytest.raises(ValueError):
        differences((fixed, replanned), "base")


def test_forecast_adapter_rounding_and_cold_start_targets(inputs):
    start = CUTOFF - timedelta(days=35)
    report = snapshot([1, 2] * 17 + [1], 35, start=start, sku_ids=("SKU-DEMO",))
    authority = ForecastAuthority()
    artifact, _ = authority.prepare(run(inputs), report, {"SKU-DEMO": "historical"}, history_start=start.date(),
                                    horizon=2, scenario_id="STAT", rounding="UPPER")
    assumed = authority.confirm(artifact, confirmation_ref="earlier-confirmed", actor_ref="fixture", decided_at=CUTOFF)
    assert [d.units for d in assumed.demand] == [2, 1]
    assert assumed.expected[0][1][0][1] == Fraction(52, 35)
    result, = check(inputs, (assumed,), forecast_authority=authority)
    assert result.baskets and result.scenario.basis == "STATISTICAL"
    assert result.baskets[0].shortage_units == 2  # first day's demand precedes arrival
    # No history is fabricated for target planning, already supported by Phase 2B.
    assert run(inputs).forecast_observations() == ()
    assert run(inputs).financial_inputs("target_planning")


def test_risk_entry_point_preserves_invoice_rounding_and_post_horizon_installments(inputs):
    from test_financial_core import installment
    edit(inputs, "supplier_terms", rounding_stage="INVOICE", price_scale=4, final_order_fee="0.001")
    edit(inputs, "offers", pack_price="1.2345")
    edit(inputs, "offers", 1, terms_id="TERM-A", pack_price="1.2345")
    edit(inputs, "installments", share_den=2)
    installment(inputs, 2, "2026-12-15T08:00:00Z", 1, 2)
    result, = check(inputs, (scenario(),), largest_remainder_terms={"TERM-A"})
    b = result.baskets[0]
    invoice, = b.evaluation.result.invoices
    assert invoice.net == 2469 and invoice.total == 2470
    assert [n for _, _, n in invoice.payments] == [1235, 1235]
    assert b.evaluation.result.cash[-1].at.day == 15
    assert b.profit.contribution == 9000 - 2470


def test_risk_blocks_corrupted_primary_calculation(inputs, monkeypatch):
    from robocraft import VerificationError, financial_core
    original = financial_core.calculate
    def corrupt(*args):
        value = original(*args)
        return replace(value, invoices=())
    monkeypatch.setattr(financial_core, "calculate", corrupt)
    with pytest.raises(VerificationError):
        check(inputs, (scenario(),))


@pytest.mark.parametrize("demand,arrival,short,expired", [(2,29,0,0),(2,30,2,2),(1,29,0,3),(3,29,3,0),(3,30,3,0)])
def test_f4_risk_entry_point_matches_manual_financial_reference(inputs, demand, arrival, short, expired):
    edit(inputs, "policy", horizon_end="2026-12-01")
    edit(inputs, "items", capacity_units=6)
    edit(inputs, "offers", units_per_pack=6, pack_price="3", arrival_at="2026-11-29T08:00:00Z",
         last_usable_date="2026-12-01")
    s = replace(scenario(), demand=tuple(Demand("SKU-DEMO", d, demand) for d in draws(3)),
                changes=(Change("offers", ("OFF-A",), "arrival_at", f"2026-11-{arrival}T08:00:00Z"),))
    result, = assess(run(inputs), (s,), {"basket": {"OFF-A": 1}}, cost_policy=POLICY,
                     draw_at=draws(3), max_age=MAX_AGE, warn_above=SYNTHETIC_LIMITS)
    b, = result.baskets
    assert (b.shortage_units, b.expired_units) == (short, expired)
    assert b.profit.contribution == (3 * demand - short) * 3000 - 3000
