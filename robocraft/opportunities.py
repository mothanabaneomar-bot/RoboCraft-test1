"""Comparable post-horizon scenarios on independently replayed, feasible purchase baskets."""

from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction
from typing import Mapping

from .basket import VerificationError, evaluate_basket
from .contracts import ImportReport, Inbound, Item, Target
from .optimization import _identity
from .profit import CostPolicy, Profit, _verified_profit


@dataclass(frozen=True)
class ExpiryRecovery:
    """Confirmed net fils per unsold unit for this exact lot, including any held units."""
    sku: str
    kind: str
    ref: str
    net_unit_fils: int
    evidence_ref: str


@dataclass(frozen=True)
class Continuation:
    """Confirms the assumptions below, dated demand range and all listed recovery terms."""
    tenant_id: str
    confirmation_ref: str
    known_at: datetime
    sku: str
    sale_day: date
    max_demand: int
    recoveries: tuple[ExpiryRecovery, ...] = ()


@dataclass(frozen=True)
class TerminalOutcome:
    demand: int
    served: int
    sales_less_variable_cost_fils: Fraction
    expiry_recovery: Fraction
    cumulative_contribution: Fraction


@dataclass(frozen=True)
class RelativeOutcome:
    basket: TerminalOutcome
    comparator: TerminalOutcome

    @property
    def advantage_fils(self):
        return self.basket.cumulative_contribution - self.comparator.cumulative_contribution


@dataclass(frozen=True)
class Opportunity:
    basket: str
    comparator: str
    commitment_fils: int
    horizon: Profit
    comparator_commitment_fils: int
    comparator_horizon: Profit
    comparator_no_additional_demand: TerminalOutcome
    comparator_specified_demand: TerminalOutcome
    no_additional_demand: TerminalOutcome
    specified_demand: TerminalOutcome
    # Least and greatest relative contribution over the same confirmed integer demand range.
    downside: RelativeOutcome
    upside: RelativeOutcome
    # First integer demand at which this basket strictly beats the comparator.
    first_strict_win: TerminalOutcome | None
    comparator_at_first_win: TerminalOutcome | None
    scenario: Continuation
    valuation_end: date
    assumptions: tuple[str, ...]
    limitations: tuple[str, ...]


def compare_opportunities(report: ImportReport, baskets: Mapping[str, Mapping[str, int]], *,
                          comparator: str, scenario_id: str, draw_at, cost_policy: CostPolicy,
                          continuation: Continuation, largest_remainder_terms=frozenset()):
    """Compare fixed baskets in caller order. Optimization ranks and approvals are separate."""
    c = continuation
    if (not 2 <= len(baskets) <= 4 or comparator not in baskets or not scenario_id
            or c.tenant_id != report.tenant_id or not c.confirmation_ref.strip()
            or c.known_at.utcoffset() is None or c.known_at > report.as_of
            or type(c.sale_day) is not date or type(c.max_demand) is not int or c.max_demand <= 0):
        raise ValueError("Require comparable baskets and a dated, tenant-confirmed continuation")
    rows = report.financial_inputs("scenario_profit")
    cost_policy.validate(report.tenant_id)
    scope = {r.sku_id for r in rows if isinstance(r, Target)}
    if c.sku not in scope:
        raise ValueError("Post-horizon demand must refer to a targeted SKU")
    item = next(r for r in rows if isinstance(r, Item) and r.sku_id == c.sku)
    margin = 1000 * (Fraction(item.net_sale_unit) - Fraction(item.variable_sale_unit))
    rates = {}
    for term in c.recoveries:
        key = term.sku, term.kind, term.ref
        if (key in rates or not term.evidence_ref.strip() or type(term.net_unit_fils) is not int
                or term.net_unit_fils < 0):
            raise ValueError("Require unique confirmed whole-fils net recovery terms")
        rates[key] = term.net_unit_fils
    profits, commitments, identities = {}, {}, set()
    for name, packs in baskets.items():
        evaluation = evaluate_basket(report, packs, draw_at=draw_at, scenario_id=scenario_id,
                                    largest_remainder_terms=largest_remainder_terms)
        case = evaluation.case
        if not evaluation.result.feasible or _identity(evaluation) in identities:
            raise ValueError("Conditional comparisons require distinct verified feasible baskets")
        identities.add(_identity(evaluation))
        end = case.policy.horizon_end
        if c.sale_day <= end:
            raise ValueError("Additional sales must follow the service horizon")
        if (any(o.arrival_at.astimezone(case.zone).date() > end for o, _ in case.lines)
            or any(r.sku_id in scope and r.status == "CONFIRMED" and
                   r.ordered_units > r.received_units + r.cancelled_units and
                   r.arrival_at.astimezone(case.zone).date() > end for r in case.of(Inbound))):
            raise ValueError("Post-horizon receipts need an extended verified inventory scenario")
        profits[name] = _verified_profit(evaluation, cost_policy)
        commitments[name] = evaluation.result.committed_fils
    exposures = [e for p in profits.values() for e in p.exposures]
    if rates.keys() - {(e.sku, e.kind, e.ref) for e in exposures}:
        raise ValueError("Recovery term does not identify a compared closing lot")
    terminal = max([c.sale_day] + [e.last_usable for e in exposures])

    def outcome(name, demand):
        profit = profits[name]
        remaining = demand
        recovery = sold_basis = written_off = Fraction(0)
        for e in profit.exposures:  # source-verified FEFO order, including lot-ID tie breaks
            sold = min(remaining, e.usable) if e.sku == c.sku and c.sale_day <= e.last_usable else 0
            remaining -= sold
            recovery += (e.units - sold) * rates.get((e.sku, e.kind, e.ref), 0)
            sold_basis += sold * e.unit_book_fils
            written_off += (e.units - sold) * e.unit_book_fils
        served = demand - remaining
        sales = margin * served
        cumulative = profit.contribution + sales + recovery - profit.closing_book_value
        if cumulative != profit.contribution + sales - sold_basis - written_off + recovery:
            raise VerificationError("Terminal inventory costs do not reconcile")
        return TerminalOutcome(demand, served, sales, recovery, cumulative)

    def changes(name):
        count = 0
        points = {0, c.max_demand}
        for e in profits[name].exposures:
            if e.sku == c.sku and c.sale_day <= e.last_usable:
                count += e.usable
                points.add(min(c.max_demand, count))
        return points

    assumptions = ("One common dated demand draw with unchanged net price and variable sale cost",
                   "No intervening demand, purchases, releases of held stock or other incremental costs",
                   "All residual units expire by the common valuation end",
                   "Only documented net recoveries apply; the confirmed scenario assigns zero to other lots")
    limitations = ("Future demand and realized recovery are conditional",
                   "Contribution comparison only; future sales do not fund current cash constraints")
    cards = []
    for name, profit in profits.items():
        if name == comparator:
            continue
        # Between FEFO lot exhaustion points both cumulative amounts are affine in demand.
        points = sorted(changes(name) | changes(comparator))
        outcomes = {q: RelativeOutcome(outcome(name, q), outcome(comparator, q)) for q in points}
        # Extrema of an affine segment occur at an endpoint. Sorted points select
        # the earliest demand quantity on ties, including a constant segment.
        downside = min(outcomes.values(), key=lambda pair: pair.advantage_fils)
        upside = max(outcomes.values(), key=lambda pair: pair.advantage_fils)
        first = None
        for left, right in zip(points, points[1:]):
            start, finish = outcomes[left].advantage_fils, outcomes[right].advantage_fils
            if start > 0:
                first = left
                break
            if finish > 0:
                slope = (finish - start) / (right - left)
                first = left + (-start // slope) + 1
                break
        cards.append(Opportunity(name, comparator, commitments[name], profit, commitments[comparator], profits[comparator],
                                 outcomes[0].comparator, outcomes[c.max_demand].comparator, outcomes[0].basket,
                                 outcomes[c.max_demand].basket, downside, upside, outcome(name, first) if first is not None else None,
                                 outcome(comparator, first) if first is not None else None,
                                 c, terminal, assumptions, limitations))
    return tuple(cards)
