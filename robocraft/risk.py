"""Confirmed what-if scenarios, revalidated before independent financial replay."""

from dataclasses import asdict, dataclass, fields, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from math import ceil, floor
from threading import Lock
from typing import Literal, Mapping
from uuid import uuid4

from .basket import BasketEvaluation, VerificationError, _prepare
from .contracts import ImportReport, Item, Policy, TABLES, Target
from .forecast import BusinessCalendar, Forecast, VERSION, forecast
from .identity import fingerprint, zone_key
from .ingestion import _sheet_rows
from .optimization import SearchResult, optimize
from .profit import CostPolicy, Profit, _verified_profit
from .validation import analyze


@dataclass(frozen=True)
class Change:
    table: str
    key: tuple[str, ...]
    field: str
    value: str


@dataclass(frozen=True)
class Demand:
    sku_id: str
    day: date
    units: int


@dataclass(frozen=True)
class RiskScenario:
    tenant_id: str
    scenario_id: str
    source_ref: str
    known_at: datetime
    confirmation_ref: str
    basis: Literal["PHARMACIST", "EXTERNAL", "STATISTICAL"]
    assumptions: tuple[str, ...]
    demand: tuple[Demand, ...]
    changes: tuple[Change, ...] = ()
    subjective_confidence: Literal["LOW", "MEDIUM", "HIGH"] | None = None
    business_timezone: str | None = None
    forecast_cutoff: datetime | None = None
    expected: tuple[tuple[str, tuple[tuple[date, Fraction], ...]], ...] = ()
    rounding: Literal["LOWER", "UPPER"] | None = None


def from_forecasts(predictions: tuple[Forecast, ...], *, scenario_id: str, confirmation_ref: str,
                   rounding: Literal["LOWER", "UPPER"]) -> RiskScenario:
    """Difference successive rounded exact cumulative amounts for each SKU."""
    if not predictions or not confirmation_ref.strip() or rounding not in {"LOWER", "UPPER"}:
        raise ValueError("Predictions and an explicitly confirmed timing path are required")
    first = predictions[0]
    if len({p.sku_id for p in predictions}) != len(predictions):
        raise ValueError("Duplicate forecast SKU")
    demand, assumptions, expected = [], [], []
    round_total = floor if rounding == "LOWER" else ceil
    for p in sorted(predictions, key=lambda item: item.sku_id):
        days = tuple(first.first_day + timedelta(days=i) for i in range(first.horizon))
        if (p.tenant_id != first.tenant_id or p.cutoff != first.cutoff or p.version != VERSION
                or p.business_timezone != first.business_timezone or p.first_day != first.first_day
                or p.horizon != first.horizon or p.calendar != first.calendar or not days
                or tuple(d for d, _ in p.points) != days):
            raise ValueError("Require eligible forecasts at one cutoff, timezone, calendar and horizon")
        total, previous = Fraction(0), 0
        for day, value in p.points:
            if not isinstance(value, Fraction) or value < 0:
                raise ValueError("Invalid forecast units")
            total += value
            units = round_total(total)
            demand.append(Demand(p.sku_id, day, units - previous))
            previous = units
        expected.append((p.sku_id, p.points))
        assumptions.extend((f"{p.sku_id} {p.method}/{VERSION} expected {total}, integer horizon total {previous}",
                            *p.limitations))
    ordered = tuple(sorted(predictions, key=lambda item: item.sku_id))
    digest = fingerprint((ordered, rounding))
    assumptions.extend((f"{rounding} cumulative rounding at each daily draw, including cutoff day",
                        "LOWER defers each fractional unit until accumulated. UPPER advances it to first exposure."))
    return RiskScenario(first.tenant_id, scenario_id, f"forecast:{digest}", first.cutoff,
                        confirmation_ref, "STATISTICAL", tuple(assumptions), tuple(demand),
                        business_timezone=first.business_timezone, forecast_cutoff=first.cutoff,
                        expected=tuple(expected), rounding=rounding)


def forecast_scenarios(predictions, *, scenario_id, confirmation_ref):
    return tuple(from_forecasts(predictions, scenario_id=f"{scenario_id}-{path}", rounding=path,
                                confirmation_ref=confirmation_ref) for path in ("LOWER", "UPPER"))


@dataclass(frozen=True)
class _ForecastDraft:
    base_id: str
    source_id: str
    forecasts: tuple[Forecast, ...]
    scenario: RiskScenario
    draft_payload_id: str


@dataclass(frozen=True)
class _ForecastApproval:
    draft: _ForecastDraft
    payload_id: str
    actor_ref: str
    decided_at: datetime


class ForecastAuthority:
    """Session-owned evidence store for the trusted application.

    Trusted code supplies validated snapshots and records the pharmacist's decision.
    Analysis callers may submit scenario data but must never own this authority.
    """

    def __init__(self):
        self._lock = Lock()
        self._drafts: dict[str, _ForecastDraft] = {}
        self._approvals: dict[str, _ForecastApproval] = {}

    def prepare(self, base: ImportReport, source: ImportReport, methods: Mapping[str, str], *,
                history_start: date, horizon: int, scenario_id: str,
                rounding: Literal["LOWER", "UPPER"], calendar: BusinessCalendar | None = None,
                changes: tuple[Change, ...] = ()) -> tuple[str, RiskScenario]:
        if (source.tenant_id != base.tenant_id or source.as_of != base.as_of
                or zone_key(source.business_tz) != zone_key(base.business_tz)):
            raise ValueError("Historical and financial snapshots must share tenant, cutoff and timezone")
        rows = base.financial_inputs("target_planning")
        policy, = (r for r in rows if isinstance(r, Policy))
        first_day = base.as_of.astimezone(base.business_tz).date()
        if (horizon != (policy.horizon_end - first_day).days + 1
                or set(methods) != {r.sku_id for r in rows if isinstance(r, Target)}):
            raise ValueError("Forecast must cover the targeted SKUs and the entire financial horizon")
        base_units = {r.sku_id: r.base_unit for r in rows if isinstance(r, Item)}
        history_units = {r.value.sku_id: r.value.base_unit for r in source.accepted if isinstance(r.value, Item)}
        if any(base_units[sku] != history_units.get(sku) for sku in methods):
            raise ValueError("Historical and financial SKU units must match")
        forecasts = tuple(forecast(source, sku, history_start=history_start, horizon=horizon,
                                   method=method, calendar=calendar) for sku, method in sorted(methods.items()))
        base_id, source_id = _base_identity(base), _base_identity(source)
        scenario = from_forecasts(forecasts, scenario_id=scenario_id, confirmation_ref="pending", rounding=rounding)
        scenario = replace(scenario, source_ref=f"forecast:{fingerprint((source_id, forecasts, rounding))}",
                           confirmation_ref="", changes=tuple(changes))
        draft_id = uuid4().hex
        with self._lock:
            self._drafts[draft_id] = _ForecastDraft(base_id, source_id, forecasts, scenario, fingerprint(scenario))
        return draft_id, scenario

    def confirm(self, draft_id: str, *, confirmation_ref: str, actor_ref: str,
                decided_at: datetime) -> RiskScenario:
        with self._lock:
            draft = self._drafts.get(draft_id)
            if (draft is None or fingerprint(draft.scenario) != draft.draft_payload_id
                    or not confirmation_ref.strip() or not actor_ref.strip()
                    or decided_at.utcoffset() is None or decided_at < draft.scenario.known_at
                    or confirmation_ref in self._approvals):
                raise ValueError("Require an issued draft and a new authenticated, dated confirmation")
            scenario = replace(draft.scenario, confirmation_ref=confirmation_ref)
            self._approvals[confirmation_ref] = _ForecastApproval(draft, fingerprint(scenario), actor_ref, decided_at)
            del self._drafts[draft_id]
        return scenario

    def verify(self, scenario: RiskScenario, base_id: str) -> None:
        approval = self._approvals.get(scenario.confirmation_ref)
        if (approval is None or approval.draft.base_id != base_id
                or approval.payload_id != fingerprint(scenario)):
            raise ValueError("Statistical scenario lacks a matching trusted forecast approval")


ALLOWED_CHANGES = {
    "offers": {"arrival_at", "last_usable_date", "pack_price"},
    "inbound": {"arrival_at", "last_usable_date"},
    "lots": {"last_usable_date"},
    "installments": {"due_at"},
    "cash_events": {"event_at"},
}


def _text(value):
    if value is None:
        return ""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def scenario_snapshot(base: ImportReport, scenario: RiskScenario, *, max_age: Mapping[str, timedelta],
                      warn_above: Mapping[tuple[str, str], Decimal], reviews=(),
                      forecast_authority: ForecastAuthority | None = None) -> ImportReport:
    return _scenario_snapshot(base, scenario, max_age=max_age, warn_above=warn_above, reviews=reviews,
                              base_id=_base_identity(base), forecast_authority=forecast_authority)


def _scenario_snapshot(base, scenario, *, max_age, warn_above, reviews, base_id, forecast_authority):
    base.financial_inputs("target_planning")
    if (scenario.tenant_id != base.tenant_id or not scenario.scenario_id.strip()
            or not scenario.source_ref.strip() or not scenario.confirmation_ref.strip()
            or scenario.known_at.utcoffset() is None or scenario.known_at > base.as_of
            or scenario.basis not in {"PHARMACIST", "EXTERNAL", "STATISTICAL"}
            or scenario.subjective_confidence not in {None, "LOW", "MEDIUM", "HIGH"}
            or not scenario.assumptions or not all(a.strip() for a in scenario.assumptions)):
        raise ValueError("Scenario requires tenant-bound dated evidence, assumptions and confirmation")
    # Legacy direct human inputs use their dated evidence clock. An independent
    # scenario cutoff and business zone can be declared for earlier evidence.
    clock = scenario.business_timezone or zone_key(scenario.known_at.tzinfo)
    cutoff = scenario.forecast_cutoff or scenario.known_at
    if (clock != zone_key(base.business_tz) or cutoff != base.as_of
            or scenario.basis == "STATISTICAL" and (scenario.business_timezone is None
                                                    or scenario.forecast_cutoff is None)):
        raise ValueError("Scenario forecast context differs from the financial cutoff or timezone")
    policy = next(r.value for r in base.accepted if isinstance(r.value, Policy))
    start = base.as_of.astimezone(base.business_tz).date()
    days = tuple(start + timedelta(days=i) for i in range((policy.horizon_end - start).days + 1))
    skus = {r.value.sku_id for r in base.accepted if isinstance(r.value, Target)}
    expected = {(sku, day) for sku in skus for day in days}
    if (len(scenario.demand) != len(expected) or {(d.sku_id, d.day) for d in scenario.demand} != expected
            or any(type(d.units) is not int or d.units < 0 for d in scenario.demand)):
        raise ValueError("Scenario must cover the common horizon once per targeted SKU with integer units")
    if scenario.basis != "STATISTICAL" and (scenario.expected or scenario.rounding or
            scenario.source_ref.startswith("forecast:")):
        raise ValueError("Manual scenarios cannot claim statistical provenance")
    if scenario.basis == "STATISTICAL":
        if forecast_authority is None:
            raise ValueError("Statistical scenario requires a trusted forecast authority")
        forecast_authority.verify(scenario, base_id)
        if (scenario.rounding not in {"LOWER", "UPPER"} or len(scenario.expected) != len(skus)
                or {sku for sku, _ in scenario.expected} != skus):
            raise ValueError("Statistical scenarios require exact daily expectations and a rounding rule")
        quantities = {(d.sku_id, d.day): d.units for d in scenario.demand}
        round_total = floor if scenario.rounding == "LOWER" else ceil
        for sku, points in scenario.expected:
            if tuple(d for d, _ in points) != days:
                raise ValueError("Statistical expectation dates differ from the financial horizon")
            total = Fraction(0)
            for day, value in points:
                if not isinstance(value, Fraction) or value < 0:
                    raise ValueError("Invalid statistical expectation")
                if quantities[sku, day] != round_total(total + value) - round_total(total):
                    raise ValueError("Statistical scenario units differ from the confirmed conversion")
                total += value
    changes = {}
    for change in scenario.changes:
        key = change.table, change.key, change.field
        if (change.table not in ALLOWED_CHANGES or change.field not in ALLOWED_CHANGES[change.table]
                or key in changes or type(change.value) is not str):
            raise ValueError("Unsupported or duplicate scenario change")
        changes[key] = change.value
    sources = {}
    grouped = {table: [] for table in TABLES}
    matched = set()
    for record in sorted(base.accepted, key=lambda r: r.origin.ref):
        table = record.origin.table
        if table in {"scenarios", "sales"}:
            continue
        values = {k: _text(v) for k, v in asdict(record.value).items()}
        if table == "policy":
            values["basis"] = "SCENARIO"
        identity = tuple(values[k] for k in TABLES[table][1])
        for field in ALLOWED_CHANGES.get(table, ()):
            key = table, identity, field
            if key in changes:
                values[field] = changes[key]
                matched.add(key)
        sources[table, len(grouped[table]) + 2] = record
        grouped[table].append(values)
    if matched != changes.keys():
        raise ValueError("Scenario change refers to absent evidence")
    for d in sorted(scenario.demand, key=lambda d: (d.sku_id, d.day)):
        grouped["scenarios"].append(dict(scenario_id=scenario.scenario_id, sku_id=d.sku_id,
            demand_date=d.day.isoformat(), expected_units=str(d.units),
            confidence_label=scenario.subjective_confidence or "", tenant_id=base.tenant_id,
            source_ref=scenario.source_ref, effective_at=scenario.known_at.isoformat(),
            known_at=scenario.known_at.isoformat()))
    # Reuse both schema parsing and business validation; changed assumptions cannot waive constraints.
    normalized = replace(scenario, demand=tuple(sorted(scenario.demand, key=lambda d: (d.sku_id, d.day))),
                         changes=tuple(sorted(scenario.changes, key=lambda c: (c.table, c.key, c.field))))
    digest = fingerprint((base_id, normalized, warn_above, max_age))
    records, issues, present = [], [], set()
    for table, values in grouped.items():
        header = tuple(f.name for f in fields(TABLES[table][0]))
        rows = [header] + [tuple(v[k] for k in header) for v in values]
        _sheet_rows(table, rows, "confirmed-scenario", digest, records, issues, present, base.tenant_id)

    def validate(decisions):
        return analyze(records, issues, base.tenant_id, base.as_of, dict(max_age), dict(warn_above),
                       decisions, present, business_tz=base.business_tz)

    checked = validate(tuple(reviews))
    if not base.applied_reviews:
        return checked
    original_decisions = {d.issue_id: d for d in base.applied_reviews if d.action == "CONFIRM_ANOMALY"}
    confirmed = {}
    for old in base.issues:
        decision = original_decisions.get(old.identity(base.tenant_id, base.as_of))
        if old.code == "ANOMALY" and decision and len(old.origins) == 1:
            confirmed[old.origins[0], old.field, old.values, old.message] = decision
    inherited = []
    for issue in checked.issues:
        if issue.code != "ANOMALY" or issue.severity == "INFO":
            continue
        origin, = issue.origins
        source = sources.get((origin.table, origin.row))
        if source is None:
            continue
        # Only the field sourced from this original row is within the base approval.
        row_key = tuple(_text(getattr(source.value, k)) for k in TABLES[origin.table][1])
        if (origin.table, row_key, issue.field) in changes:
            continue
        decision = confirmed.get((source.origin, issue.field, issue.values, issue.message))
        if decision:
            inherited.append(replace(decision, issue_id=issue.identity(base.tenant_id, base.as_of),
                                     inherited_from_issue_id=decision.issue_id))
    return validate((*reviews, *inherited)) if inherited else checked


def _base_identity(base):
    # Preserve the membership of original and accepted evidence independently of iteration order.
    return fingerprint(("risk-base-v2", base.tenant_id, base.as_of, base.business_tz,
                        sorted(map(fingerprint, base.originals)), sorted(map(fingerprint, base.accepted)),
                        sorted(map(fingerprint, base.applied_reviews)), sorted(map(fingerprint, base.issues)),
                        sorted(map(fingerprint, base.readiness)), base.sales_max_age))


@dataclass(frozen=True)
class BasketRisk:
    name: str
    evaluation: BasketEvaluation
    profit: Profit
    shortage_units: int
    expired_units: int
    closing_units: int
    minimum_surplus_fils: int
    first_liquidity_breach: datetime | None


@dataclass(frozen=True)
class RiskError:
    code: str
    field: str
    reason: str
    status: str = "BLOCKED"
    basket: str | None = None
    evidence_refs: tuple[str, ...] = ()
    retryable: bool = False


class RiskVerificationError(VerificationError):
    """Hard failure. Independently completed results remain available for inspection."""

    def __init__(self, results):
        self.partial_results = tuple(results)
        reasons = [f"{r.scenario.scenario_id}/{e.basket or 'scenario'}: {e.reason}"
                   for r in results for e in r.errors if e.code == "VERIFICATION_FAILED"]
        super().__init__("; ".join(reasons))


class ComparisonError(ValueError):
    def __init__(self, code, field, reason):
        super().__init__(reason)
        self.detail = RiskError(code, field, reason)


@dataclass(frozen=True)
class RiskResult:
    scenario: RiskScenario
    snapshot: ImportReport | None
    mode: Literal["FIXED_BASKETS", "REOPTIMIZED"]
    baskets: tuple[BasketRisk, ...]
    search: SearchResult | None
    limitations: tuple[str, ...]
    tenant_id: str
    cutoff: datetime
    business_timezone: str
    horizon_end: date | None
    base_snapshot_id: str
    comparison_id: str
    basket_identities: tuple[tuple[str, tuple], ...]
    errors: tuple[RiskError, ...] = ()

    def to_dict(self):
        """JSON-ready scenario evidence and exact fixed-basket or ranked financial outcomes."""
        s = self.scenario
        return {
            "schema_version": 2, "scenario_id": s.scenario_id, "source_ref": s.source_ref,
            "confirmation_ref": s.confirmation_ref, "tenant_id": self.tenant_id,
            "base_snapshot_id": self.base_snapshot_id, "comparison_id": self.comparison_id,
            "cutoff": self.cutoff.isoformat(), "mode": self.mode,
            "horizon_end": self.horizon_end.isoformat() if self.horizon_end is not None else None,
            "basis": s.basis, "business_timezone": self.business_timezone,
            "status": self.status, "rounding": s.rounding, "assumptions": list(s.assumptions),
            "expected_units": {sku: [[d.isoformat(), str(v)] for d,v in points] for sku,points in s.expected},
            "demand": [[d.sku_id, d.day.isoformat(), d.units] for d in s.demand],
            "errors": [asdict(e) for e in self.errors], "limitations": list(self.limitations),
            "search_status": self.search.status if self.search else None,
            "proven_ranks": self.search.proven_ranks if self.search else None,
            "baskets": [{
                "name": b.name, "status": b.evaluation.result.status,
                "packs": {o.offer_id: n for o,n in b.evaluation.case.lines},
                "violations": b.evaluation.result.violations,
                "contribution_fils": str(b.profit.contribution),
                "commitment_fils": b.evaluation.result.committed_fils,
                "shortage_units": b.shortage_units, "expired_units": b.expired_units,
                "closing_units": b.closing_units, "minimum_surplus_fils": b.minimum_surplus_fils,
                "first_liquidity_breach": b.first_liquidity_breach.isoformat() if b.first_liquidity_breach else None,
            } for b in self.baskets],
        }

    @property
    def status(self):
        if self.errors:
            return "PARTIAL" if self.baskets else self.errors[0].status
        if self.search:
            return self.search.status
        statuses = {b.evaluation.result.status for b in self.baskets}
        return statuses.pop() if len(statuses) == 1 else "MIXED"


def _basket_risk(name, packs, prepared, cost_policy):
    evaluation = prepared.evaluate(packs)
    profit = _verified_profit(evaluation, cost_policy)
    ledger = evaluation.result
    end = evaluation.case.policy.horizon_end
    return BasketRisk(name, evaluation, profit, sum(d.shortage for d in ledger.stock),
                      sum(d.expired_physical for d in ledger.stock),
                      sum(d.closing_usable for d in ledger.stock if d.day == end),
                      min(c.surplus for c in ledger.cash),
                      next((c.at for c in ledger.cash if c.surplus < 0), None))


def assess(base: ImportReport, scenarios: tuple[RiskScenario, ...], baskets: Mapping[str, Mapping[str, int]] | None = None,
           *, cost_policy: CostPolicy, draw_at, max_age, warn_above, reviews=None,
           forecast_authority: ForecastAuthority | None = None,
           largest_remainder_terms=frozenset(), reoptimize: bool = False,
           method: Literal["milp", "exhaustive", "greedy"] = "milp",
           time_limit: float = 20, max_candidates: int = 10000) -> tuple[RiskResult, ...]:
    """Each fixed basket is independently replayed. Verifier disagreement is fatal."""
    cost_policy.validate(base.tenant_id)
    if (not scenarios or len({s.scenario_id for s in scenarios}) != len(scenarios)
            or type(reoptimize) is not bool):
        raise ValueError("Require distinct scenario identities and explicit analysis mode")
    if not reoptimize and (not baskets or len(baskets) > 4 or any(not n.strip() for n in baskets)):
        raise ValueError("Require one to four named fixed baskets")
    if reviews and set(reviews) - {s.scenario_id for s in scenarios}:
        raise ValueError("Unrecognized scenario review scope")
    mode = "REOPTIMIZED" if reoptimize else "FIXED_BASKETS"
    identities = () if reoptimize else tuple(sorted(
        (name, tuple(sorted((k, n) for k, n in packs.items() if n != 0))) for name, packs in baskets.items()))
    base_id = _base_identity(base)
    horizon_ends = [r.value.horizon_end for r in base.accepted if isinstance(r.value, Policy)]
    horizon_end = horizon_ends[0] if len(horizon_ends) == 1 else None
    context = fingerprint((base_id, cost_policy, draw_at, max_age, warn_above, frozenset(largest_remainder_terms), mode))
    output = []
    for scenario in scenarios:
        snapshot, search = None, None
        errors, results = [], []
        notes = ["Conditional scenario outcomes. No probabilities assigned.",
                 "Each scenario requires new decision review before action."]
        try:
            snapshot = _scenario_snapshot(base, scenario, max_age=max_age, warn_above=warn_above,
                                        reviews=(reviews or {}).get(scenario.scenario_id, ()), base_id=base_id,
                                          forecast_authority=forecast_authority)
            readiness = next(r for r in snapshot.readiness if r.capability == "scenario_profit")
            if readiness.state != "READY":
                notes.extend(readiness.limitations)
                for reason in readiness.limitations:
                    matching = [i for i in snapshot.issues if i.code == reason and i.severity != "INFO"]
                    if matching:
                        errors.extend(RiskError(i.code, i.field, i.message,
                                                evidence_refs=tuple(o.ref for o in i.origins)) for i in matching)
                    else:
                        errors.append(RiskError("READINESS", "scenario_profit", reason))
            else:
                options = dict(draw_at=draw_at, scenario_id=scenario.scenario_id,
                               largest_remainder_terms=largest_remainder_terms)
                selected = baskets
                if reoptimize:
                    search = optimize(snapshot, method=method, cost_policy=cost_policy, time_limit=time_limit,
                                      max_candidates=max_candidates, **options)
                    selected = {f"rank-{i+1}": {o.offer_id: n for o, n in c.evaluation.case.lines}
                                for i, c in enumerate(search.ranked)}
                    notes.extend(search.limitations)
                prepared = _prepare(snapshot, reuse_stock=True, **options)
                for name, packs in selected.items():
                    try:
                        results.append(_basket_risk(name, packs, prepared, cost_policy))
                    except VerificationError as error:
                        errors.append(RiskError("VERIFICATION_FAILED", "verification", str(error), basket=name))
                    except ValueError as error:
                        errors.append(RiskError("BASKET_UNRESOLVED", "packs", str(error), "INDETERMINATE", name))
        except VerificationError as error:
            errors.append(RiskError("VERIFICATION_FAILED", "verification", str(error)))
        except ValueError as error:
            errors.append(RiskError("SCENARIO_INVALID", "scenario", str(error)))
        output.append(RiskResult(scenario, snapshot, mode, tuple(results), search,
                                 tuple(notes), base.tenant_id, base.as_of, zone_key(base.business_tz),
                                 horizon_end, base_id, context, identities, tuple(errors)))
    if any(e.code == "VERIFICATION_FAILED" for result in output for e in result.errors):
        raise RiskVerificationError(output)
    return tuple(output)


@dataclass(frozen=True)
class RiskDifference:
    scenario_id: str
    basket: str
    contribution_fils: Fraction | None
    commitment_fils: int | None
    shortage_units: int | None
    expiry_units: int | None
    minimum_surplus_fils: int | None
    status_before: str
    status_after: str
    errors: tuple[RiskError, ...] = ()

    @property
    def feasible_before(self):
        return self.status_before == "FEASIBLE"

    @property
    def feasible_after(self):
        return self.status_after == "FEASIBLE"


def differences(results: tuple[RiskResult, ...], reference_id: str) -> tuple[RiskDifference, ...]:
    """Paired changes for fixed baskets, with missing quantities explicitly unavailable."""
    by_id = {r.scenario.scenario_id: r for r in results}
    if reference_id not in by_id or len(by_id) != len(results):
        raise ComparisonError("REFERENCE", "scenario_id", "Require distinct scenarios and one reference")
    reference = by_id[reference_id]
    output = []
    for result in results:
        if result.mode != "FIXED_BASKETS" or result.comparison_id != reference.comparison_id:
            raise ComparisonError("CONTEXT", "comparison_id", "Require identical financial context and fixed mode")
        if result.basket_identities != reference.basket_identities:
            raise ComparisonError("BASKETS", "packs", "Fixed basket names and offer quantities must match")
        if result is reference:
            continue
        before = {b.name: b for b in reference.baskets}
        after = {b.name: b for b in result.baskets}
        for name in dict.fromkeys([*before, *(n for n, _ in reference.basket_identities)]):
            a, b = before.get(name), after.get(name)
            left = tuple(e for e in reference.errors if e.basket in (None, name))
            right = tuple(e for e in result.errors if e.basket in (None, name))
            sa = a.evaluation.result.status if a else left[0].status
            sb = b.evaluation.result.status if b else right[0].status
            values = (None,) * 5
            if a and b:
                values = (b.profit.contribution - a.profit.contribution,
                          b.evaluation.result.committed_fils - a.evaluation.result.committed_fils,
                          b.shortage_units - a.shortage_units, b.expired_units - a.expired_units,
                          b.minimum_surplus_fils - a.minimum_surplus_fils)
            output.append(RiskDifference(result.scenario.scenario_id, name, *values, sa, sb, left + right))
    return tuple(output)
