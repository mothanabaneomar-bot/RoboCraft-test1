"""Evaluate an explicitly supplied basket from a capability-validated snapshot."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone, tzinfo
from types import MappingProxyType

from .contracts import CashEvent, ImportReport, Inbound, Item, Lot, Offer, Policy, Scenario, SourceRow, Target, Terms


@dataclass(frozen=True, slots=True)
class BasketCase:
    tenant_id: str
    policy: Policy
    zone: tzinfo
    rows: tuple[SourceRow, ...]
    lines: tuple[tuple[Offer, int], ...]
    draws: tuple[tuple[date, datetime], ...]
    scenario_id: str | None
    remainder_terms: frozenset[str]
    index: Mapping[type[SourceRow], tuple[SourceRow, ...]] | None = field(default=None, repr=False, compare=False)

    def of[T](self, kind: type[T]) -> tuple[T, ...]:
        if self.index is not None:
            return self.index.get(kind, ())
        return tuple(row for row in self.rows if isinstance(row, kind))


def _index(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[type(row)].append(row)
    return MappingProxyType({kind: tuple(values) for kind, values in grouped.items()})


class _StockMemo:
    """Replay unchanged SKU inputs once per request, independently for each engine."""

    def __init__(self, case, replay):
        self.replay = replay
        self.memo = {}
        grouped = defaultdict(list)
        for kind in (Item, Target, Scenario, Inbound, Lot):
            for row in case.of(kind):
                grouped[row.sku_id].append(row)
        self.cases = {}
        for sku in sorted({t.sku_id for t in case.of(Target)}):
            rows = tuple(grouped[sku])
            self.cases[sku] = replace(case, rows=rows, index=_index(rows))

    def __call__(self, case, violations):
        selected = defaultdict(list)
        for offer, n in case.lines:
            selected[offer.sku_id].append((offer, n))
        stock, bounds = [], []
        for sku, local in self.cases.items():
            lines = tuple(selected[sku])
            key = sku, lines
            cached = self.memo.get(key)
            if cached is None:
                failures = set()
                days, capacity = self.replay(replace(local, lines=lines), failures)
                cached = days, capacity, frozenset(failures)
                if len(self.memo) < 4096:
                    self.memo[key] = cached
            days, capacity, failures = cached
            stock.extend(days)
            bounds.extend(capacity)
            violations.update(failures)
        return tuple(stock), tuple(bounds)


@dataclass(frozen=True, slots=True)
class Invoice:
    supplier: str
    terms: str
    net: int
    tax: int
    fee: int
    payments: tuple[tuple[int, datetime, int], ...]

    @property
    def total(self) -> int:
        return self.net + self.tax + self.fee


@dataclass(frozen=True, slots=True)
class StockDay:
    sku: str
    day: date
    demand: int
    # Source type, source line or opening lot identifier, quantity dispensed.
    issued: tuple[tuple[str, str, int], ...]
    shortage: int
    expired_physical: int
    peak_physical: int
    closing_usable: int
    closing_expired: int
    closing_physical: int
    closing_reserved: int
    closing_damaged: int
    closing_quarantined: int
    required_service: int
    required_end_stock: int


@dataclass(frozen=True, slots=True)
class CashPoint:
    at: datetime
    receipts: int
    existing_payables: int
    basket_payments: int
    balance: int
    reserve: int

    @property
    def surplus(self) -> int:
        return self.balance - self.reserve


@dataclass(frozen=True, slots=True)
class Calculation:
    invoices: tuple[Invoice, ...]
    stock: tuple[StockDay, ...]
    cash: tuple[CashPoint, ...]
    # Machine-readable constraint and affected supplier, SKU, date or target.
    violations: tuple[tuple[str, str], ...]
    # SKU, confirmed future arrival instant, simultaneous incoming units, upper occupancy bound.
    future_capacity: tuple[tuple[str, datetime, int, int], ...]

    @property
    def status(self) -> str:
        if any(code != "CAPACITY_UNCONFIRMED" for code, _ in self.violations):
            return "INFEASIBLE"
        return "INDETERMINATE" if self.violations else "FEASIBLE"

    @property
    def committed_fils(self) -> int:
        return sum(i.total for i in self.invoices)

    @property
    def feasible(self) -> bool:
        return not self.violations


@dataclass(frozen=True, slots=True)
class BasketEvaluation:
    case: BasketCase
    result: Calculation
    evidence_refs: tuple[str, ...]


class VerificationError(ValueError):
    """A calculation disagrees with its independent replay."""


def _prepare(report, *, draw_at, scenario_id, largest_remainder_terms, reuse_stock=False):
    capability = "scenario_inventory" if scenario_id is not None else "target_planning"
    rows = report.financial_inputs(capability)
    policy, = (r for r in rows if isinstance(r, Policy))
    expected_basis = "SCENARIO" if scenario_id is not None else "TARGET"
    if policy.basis != expected_basis:
        raise ValueError("Demand basis must match the confirmed policy")
    zone = report.business_tz
    if zone is None:
        raise ValueError("Missing pharmacy zone")
    start = report.as_of.astimezone(zone).date()
    count = (policy.horizon_end - start).days + 1
    if len(draw_at) != count:
        raise ValueError("Require one explicit draw instant per service date")
    draws = []
    for offset in range(count):
        day = start + timedelta(days=offset)
        stamp = draw_at.get(day)
        if (not isinstance(stamp, datetime) or stamp.utcoffset() is None
                or stamp.astimezone(zone).date() != day or stamp.astimezone(timezone.utc) < report.as_of):
            raise ValueError("Invalid or missing dated draw instant")
        draws.append((day, stamp.astimezone(timezone.utc)))
    targets = tuple(r for r in rows if isinstance(r, Target))
    scope = {r.sku_id for r in targets}
    if len({(r.sku_id, r.due_date, r.target_kind) for r in targets}) != len(targets):
        raise ValueError("Overlapping targets require a confirmed resolution")
    if scenario_id is not None:
        covered = {(r.sku_id, r.demand_date) for r in rows
                   if isinstance(r, Scenario) and r.scenario_id == scenario_id}
        if any((sku, day) not in covered for sku in scope for day, _ in draws):
            raise ValueError("Selected scenario has incomplete coverage")
    terms = {r.terms_id: r for r in rows if isinstance(r, Terms)}
    if not set(largest_remainder_terms) <= terms.keys():
        raise ValueError("Unrecognized payment allocation terms")
    reserves = {}
    for event in (r for r in rows if isinstance(r, CashEvent) and r.event_type == "RESERVE_SET"):
        if reserves.setdefault(event.event_at, event.amount) != event.amount:
            raise ValueError("Conflicting reserves at the same instant")
    case = BasketCase(report.tenant_id, policy, zone, rows, (), tuple(draws),
                      scenario_id, frozenset(largest_remainder_terms), _index(rows))
    offers = MappingProxyType({r.offer_id: r for r in case.of(Offer) if r.sku_id in scope})
    return _PreparedBasket(case, offers, MappingProxyType(terms),
                           tuple(r.origin.ref for r in report.accepted), reuse_stock and len(scope) > 1)


class _PreparedBasket:
    def __init__(self, template, offers, terms, evidence, memoize):
        self.template, self.offers, self.terms, self.evidence = template, offers, terms, evidence
        self.primary_stock = self.audit_stock = None
        if memoize:
            from .financial_core import _stock
            from .financial_verifier import _stock_replay

            self.primary_stock = _StockMemo(template, _stock)
            self.audit_stock = _StockMemo(template, _stock_replay)

    def evaluate(self, packs):
        from .financial_core import calculate
        from .financial_verifier import verify

        lines = []
        for key, qty in packs.items():
            if type(qty) is not int or qty < 0 or key not in self.offers:
                raise ValueError("Unknown, out-of-scope or non-integer basket line")
            if qty:
                lines.append((self.offers[key], qty))
        lines.sort(key=lambda pair: pair[0].offer_id)
        used = {o.terms_id for o, _ in lines}
        if len({self.terms[key].supplier_id for key in used}) != len(used):
            raise ValueError("Resolve competing contract terms for the same supplier")
        bases = defaultdict(set)
        for offer, _ in lines:
            if self.terms[offer.terms_id].rounding_stage == "INVOICE":
                bases[offer.terms_id].add((offer.tax_basis, offer.tax_rate))
        if any(len(values) > 1 for values in bases.values()):
            raise ValueError("Mixed invoice tax bases or rates require a documented subtotal policy")
        case = replace(self.template, lines=tuple(lines))
        result = calculate(case) if self.primary_stock is None else calculate(case, self.primary_stock)
        valid = verify(case, result) if self.audit_stock is None else verify(case, result, self.audit_stock)
        if not valid:
            raise VerificationError("Independent financial replay disagreed with the calculation")
        return BasketEvaluation(case, result, self.evidence)


def evaluate_basket(report: ImportReport, packs: Mapping[str, int], *,
                    draw_at: Mapping[date, datetime], scenario_id: str | None = None,
                    largest_remainder_terms: frozenset[str] = frozenset()) -> BasketEvaluation:
    """Compare one fixed purchase against the validated policy. Never authorizes a purchase."""
    return _prepare(report, draw_at=draw_at, scenario_id=scenario_id,
                    largest_remainder_terms=largest_remainder_terms).evaluate(packs)
