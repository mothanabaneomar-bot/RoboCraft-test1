"""Application coordination. Monetary and inventory calculations belong to the reviewed engines."""

import re
from decimal import Decimal
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from fractions import Fraction
from typing import Mapping

from robocraft import assess, evaluate_basket, evaluate_profit, optimize
from robocraft.contracts import fils, Item, Offer, Policy, Sale, Scenario, Terms
from robocraft.financial_core import _merchandise
from robocraft.forecast import forecast
from robocraft.identity import zone_key
from robocraft.risk import Demand, ForecastAuthority, RiskScenario, scenario_snapshot

from .contracts import PurchaseBasis, Rejection
from .encoding import digest, dump
from .optimizer_policy import purchase_search


@dataclass(frozen=True)
class Inputs:
    """Host-imported report and confirmed computational inputs, outside the planner channel."""
    report: object
    terms: PurchaseBasis
    draw_at: Mapping
    max_age: Mapping
    warn_above: Mapping
    valid_until: datetime
    cost_policy: object = None
    applicable_policy: object = None
    scenarios: tuple | None = None
    required_scenarios: frozenset = frozenset()
    remainder: frozenset = frozenset()
    forecast_spec: dict | None = None
    forecast_confirmation: dict | None = None

    sheet_source: tuple | None = None

    # The source report stays immutable. Bind the human choice independently
    # of supplier refreshes and priority changes, in the snapshot digest.
    order_budget: tuple | None = None
    experiment: dict | None = None  # Immutable by snapshot digest. Local workbook simulation only.

    def budget(self):
        rows = [r.value for r in self.report.accepted if isinstance(r.value, Policy)]
        if len(rows) != 1:
            raise Rejection("BUDGET_DATA")
        policy = rows[0]
        period = fils(policy.budget_remaining)
        basis = (policy.policy_id, self.report.as_of, period)
        if self.order_budget is None:
            return policy, period, basis
        mode, limit, source = self.order_budget
        if (source != basis or mode not in ("manual", "advanced") or type(limit) is not int
                or not 0 <= limit <= period or mode == "advanced" and limit != period):
            raise Rejection("BUDGET_STALE")
        return policy, limit, basis

    def with_budget(self, mode, amount):
        _, _, basis = self.budget()
        period = basis[-1]
        if mode == "manual" and type(amount) is str:
            value = amount.strip().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩٫", "0123456789."))
            if not re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,3})?", value):
                raise Rejection("BUDGET_INVALID")
            limit = fils(Decimal(value))
            if limit > period:
                raise Rejection("BUDGET_EXCEEDED")
        elif mode == "advanced" and amount == "":
            limit = period
        else:
            raise Rejection("BUDGET_INVALID")
        return replace(self, order_budget=(mode, limit, basis))

    def for_order(self, report):
        if self.order_budget is None:
            return report
        policy, limit, basis = self.budget()
        if limit == basis[-1]:
            return report
        # Narrow only the validated policy amount. Keep the original input
        # and its readiness, issues and review decisions in the source snapshot.
        def capped(row):
            if not isinstance(row.value, Policy):
                return row
            if (row.value.policy_id != policy.policy_id or
                    row.value.budget_remaining != policy.budget_remaining):
                raise Rejection("BUDGET_STALE")
            value = Decimal(limit).scaleb(-3)
            raw = tuple((k, str(value) if k=="budget_remaining" else v) for k,v in row.raw)
            origin = replace(row.origin, digest=digest(dump((row.origin, self.order_budget))))
            return replace(row, origin=origin, value=replace(row.value, budget_remaining=value), raw=raw)
        return replace(report, accepted=tuple(map(capped, report.accepted)),
                       originals=tuple(map(capped, report.originals)))

    def risk_catalog(self):
        catalog = {s.scenario_id: s for s in self.scenarios or ()}
        if self.terms.basis == "forecast" and self.forecast_confirmation and self.forecast_spec:
            # Only the protected authority may resolve this handle into a statistical scenario.
            catalog[self.forecast_spec["scenario_id"]] = None
        scenario_id = self.terms.scenario_id
        if scenario_id and scenario_id not in catalog:
            rows = [r for r in self.report.accepted if isinstance(r.value, Scenario)
                    and r.value.scenario_id == scenario_id]
            if rows:
                ref = "basis-" + digest(dump(tuple(r.origin.ref for r in rows)))
                catalog[scenario_id] = RiskScenario(
                    self.report.tenant_id, scenario_id, ref, self.report.as_of, self.terms.policy_version,
                    "EXTERNAL", ("Imported daily units from the explicitly selected purchase demand scenario.",),
                    tuple(Demand(r.value.sku_id, r.value.demand_date, r.value.expected_units) for r in rows),
                    business_timezone=zone_key(self.report.business_tz))
        return catalog

    def check_contract(self):
        if self.experiment is not None:
            e = self.experiment
            policy = self.budget()[0]
            if (e["days"] != self.terms.horizon_days or e["cutoff"] != self.report.as_of.isoformat()
                    or e["end"] != policy.horizon_end.isoformat() or e["authority"] != str(policy.budget_remaining)
                    or not self.terms_match()):
                raise Rejection("SIMULATION_ONLY")
        if self.order_budget is not None:
            self.budget()
        r = self.report
        if self.forecast_spec is not None and (
                set(self.forecast_spec) - {"methods","history_start","scenario_id","rounding","calendar"}
                or not {"methods","history_start","scenario_id","rounding"} <= self.forecast_spec.keys()):
            raise Rejection("FORECAST_SPEC_INVALID")
        ids = [s.scenario_id for s in self.scenarios or ()]
        if len(ids) != len(set(ids)) or any(s.tenant_id != r.tenant_id for s in self.scenarios or ()):
            raise Rejection("SCENARIO_SCOPE_INVALID")
        if self.valid_until.utcoffset() is None or self.valid_until <= r.as_of:
            raise Rejection("FRESHNESS_WINDOW_REQUIRED")

    def terms_match(self):
        r = self.report
        policies = [x.value for x in r.accepted if isinstance(x.value, Policy)]
        if len(policies) != 1 or r.business_tz is None:
            return False
        p = policies[0]
        return (p.policy_id == self.terms.policy_version and
                (p.priority_1, p.priority_2, p.priority_3) == self.terms.confirmed_priority_order and
                p.basis.lower() == self.terms.basis and
                (p.horizon_end - r.as_of.astimezone(r.business_tz).date()).days + 1 == self.terms.horizon_days)

    def current(self, now):
        if not self.report.as_of <= now < self.valid_until:
            return False
        for row in self.report.accepted:
            table, value = row.origin.table, row.value
            if isinstance(value, Offer) and value.quote_valid_until <= now:
                return False
            if table == "sales" or table not in self.max_age:
                continue
            if value.effective_at is None or now - value.effective_at > self.max_age[table]:
                return False
        if self.terms.basis == "forecast" and self.forecast_spec:
            for sku in self.forecast_spec["methods"]:
                stamps = [r.value.effective_at for r in self.report.accepted
                          if isinstance(r.value, Sale) and r.value.sku_id == sku]
                if stamps and self.report.sales_max_age is not None and now - max(stamps) > self.report.sales_max_age:
                    return False
        return True

    def forecasts(self):
        """Independent analysis also works when liquidity is blocked."""
        if not self.forecast_spec:
            return ()
        spec = self.forecast_spec
        return tuple(forecast(self.report, sku, method=method, history_start=spec["history_start"],
                              horizon=self.terms.horizon_days, calendar=spec.get("calendar"))
                     for sku, method in sorted(spec["methods"].items()))

    def forecast_draft(self, authority):
        if not self.forecast_spec:
            raise Rejection("FORECAST_UNAVAILABLE")
        try:
            return authority.prepare(self.report, self.report, horizon=self.terms.horizon_days, **self.forecast_spec)
        except ValueError as exc:
            raise Rejection("FORECAST_UNAVAILABLE") from exc

    def confirmed_forecast(self):
        authority = ForecastAuthority()
        key, draft = self.forecast_draft(authority)
        consent = self.forecast_confirmation
        if not consent or consent["draft_hash"] != digest(dump(draft)):
            raise Rejection("FORECAST_CONFIRMATION_REQUIRED")
        scenario = authority.confirm(key, actor_ref=consent["actor"], decided_at=consent["at"],
                                     confirmation_ref=consent["ref"])
        return authority, scenario

    def basis(self):
        if self.terms.basis != "forecast":
            return self.report, self.terms.scenario_id, None
        authority, scenario = self.confirmed_forecast()
        derived = scenario_snapshot(self.report, scenario, max_age=self.max_age, warn_above=self.warn_above,
                                    forecast_authority=authority)
        return derived, scenario.scenario_id, scenario


def commercial_amounts(evaluation):
    """Project the verified supplier amounts. Never allocate invoice-level rounding across lines."""
    terms = {t.terms_id: t for t in evaluation.case.of(Terms)}
    totals, suppliers = {}, {}
    for invoice in evaluation.result.invoices:
        members = [(o, n) for o, n in evaluation.case.lines if o.terms_id == invoice.terms]
        suppliers[invoice.terms] = invoice.total
        if len(members) == 1:
            totals[members[0][0].offer_id] = invoice.net + invoice.tax
        elif terms[invoice.terms].rounding_stage == "LINE":
            # Use the locked engine's own merchandise operation at its contracted rounding boundary.
            # Final cents must also reconcile to the independently verified invoice before projection.
            group = {}
            for offer, n in members:
                amount = Fraction(offer.pack_price) * 1000 * n * (1 - Fraction(offer.discount_rate))
                net, tax = _merchandise(amount, offer.tax_basis, Fraction(offer.tax_rate), terms[invoice.terms])
                group[offer.offer_id] = net + tax
            if sum(group.values()) == invoice.net + invoice.tax:
                totals.update(group)
    return dict(lines=totals, suppliers=suppliers)


def card(evaluation, profit, *, rank=None, proven=False, for_dispatch=False):
    calculation = evaluation.result
    return dict(**({"commercial": commercial_amounts(evaluation)} if for_dispatch else {}), rank=rank, rank_proven=proven, packs={o.offer_id: n for o, n in evaluation.case.lines},
                lines=[dict(offer=o.offer_id, sku=o.sku_id, packs=n, units_per_pack=o.units_per_pack,
                            terms=o.terms_id, pack_price_jod=str(o.pack_price)) for o, n in evaluation.case.lines],
                status=calculation.status, commitment_fils=calculation.committed_fils, currency="JOD",
                base_units={i.sku_id: i.base_unit for i in evaluation.case.of(Item)},
                ledger=asdict(calculation), contribution_fils=profit.contribution if profit else None,
                profit_fils=asdict(profit) if profit else None, evidence=evaluation.evidence_refs)


def evaluate(inputs, method=None, edited=None):
    inputs.check_contract()
    if not inputs.terms_match():
        raise Rejection("CONFIRMED_BASIS_REQUIRED")
    report, scenario, prediction = inputs.basis()
    report = inputs.for_order(report)
    options = dict(draw_at=inputs.draw_at, scenario_id=scenario, largest_remainder_terms=inputs.remainder)
    if edited is not None:
        e = evaluate_basket(report, edited, **options)
        if not e.result.feasible:
            raise Rejection("HARD_CONSTRAINT_BLOCK")
        if scenario is None or inputs.cost_policy is None:
            raise Rejection("PROFIT_BASIS_REQUIRED")
        profit = evaluate_profit(report, edited, policy=inputs.cost_policy, **options)
        return dict(status="FIXED_EDIT_RESTUDIED", proven_ranks=0, cards=[card(e, profit, for_dispatch=bool(inputs.sheet_source))], warnings=(),
                    evidence_basis=inputs.terms, method="fixed", evaluated=1, forecast=prediction)
    options.update(cost_policy=inputs.cost_policy, applicable_policy=inputs.applicable_policy)
    fallback = None
    if method is None:
        search, fallback = purchase_search(report, **options)
    else:
        # Explicit engine comparisons are local benchmark calls, outside the purchase action.
        search = optimize(report, method={"mip": "milp", "greedy": "greedy"}[method], **options)
    cards = [card(c.evaluation, c.profit, rank=index, proven=index <= search.proven_ranks,
                  for_dispatch=bool(inputs.sheet_source))
             for index, c in enumerate(search.ranked, 1)]
    warnings = []
    if inputs.terms.basis == "forecast":
        warnings.append("LIMITED_EVIDENCE")
    if cards and search.proven_ranks < len(cards):
        warnings.append("ORDERING_UNPROVEN")
    disclosure = []
    if fallback:
        disclosure.append("GREEDY_FALLBACK_USED" if fallback["accepted"] else "GREEDY_FALLBACK_DISCARDED")
    if cards and len(cards) < 4:
        disclosure.append("FEWER_THAN_FOUR_RETURNED")
    coverage = dict(method=search.method, returned=len(cards), proven_ranks=search.proven_ranks,
                    requested_ranks=4, fallback=fallback, disclosure=tuple(disclosure))
    return dict(status=search.status, proven_ranks=search.proven_ranks, cards=cards, warnings=tuple(warnings),
                optimization=coverage,
                evidence_basis=inputs.terms, method=search.method, evaluated=search.evaluated,
                objectives=search.objectives, differences=search.differences, limitations=search.limitations,
                proof_method=search.proof_method, elapsed_seconds=search.elapsed,
                forecast=prediction, forecast_limitations=prediction.assumptions if prediction else ())


def fixed_risk(inputs, ids, cards):
    if not inputs.cost_policy:
        raise Rejection("PROFIT_BASIS_REQUIRED")
    scenarios = inputs.risk_catalog()
    authority = None
    if any(scenarios[k] is None for k in ids):
        authority, forecast_scenario = inputs.confirmed_forecast()
        scenarios[forecast_scenario.scenario_id] = forecast_scenario
    baskets = {("selected" if i == 0 else f"alternative-{i}"): c["packs"] for i, c in enumerate(cards)}
    results = assess(inputs.for_order(inputs.report), tuple(scenarios[k] for k in ids), baskets,
                     cost_policy=inputs.cost_policy, draw_at=inputs.draw_at, max_age=inputs.max_age,
                     warn_above=inputs.warn_above, largest_remainder_terms=inputs.remainder,
                     forecast_authority=authority, reoptimize=False)
    return {r.scenario.scenario_id: r.to_dict() for r in results}

