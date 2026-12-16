"""Verified lexicographic ranking, exhaustive reference and bounded greedy baseline."""

from dataclasses import dataclass, replace
from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime
from fractions import Fraction
from hashlib import sha256
from itertools import chain, product
from math import isfinite, lcm, prod
from time import monotonic
from typing import Literal

from .basket import BasketEvaluation, VerificationError, _prepare
from .contracts import ImportReport, Inbound, Lot, Objective, Offer, Terms, Target, Item, Policy
from .profit import CostPolicy, Profit, _verified_profit


@dataclass(frozen=True)
class ApplicablePolicy:
    tenant_id: str
    confirmation_ref: str
    objectives: tuple[Objective, ...]


@dataclass(frozen=True)
class Candidate:
    quantities: tuple[int, ...]
    evaluation: BasketEvaluation
    profit: Profit | None
    safety: int
    gaps: tuple[tuple[int, Fraction], ...]
    key: tuple
    identity: tuple


@dataclass(frozen=True)
class SearchResult:
    method: str
    status: str
    ranked: tuple[Candidate, ...]
    differences: tuple  # adjacent ranks: first differing metric, winner value, runner-up value
    evaluated: int
    elapsed: float
    limitations: tuple[str, ...]
    proven_ranks: int
    objectives: tuple[Objective, ...]
    cost_policy: CostPolicy | None
    applicable_policy: ApplicablePolicy | None
    first_feasible_seconds: float | None
    rank_proof_seconds: tuple[float, ...]
    proof_method: str | None


def choices(o):
    return chain((0,), range(max(1, o.min_line_packs), o.max_packs + 1))


def space_size(offers):
    return prod(1 + max(0, o.max_packs - max(1, o.min_line_packs) + 1) for o in offers)


def _common_denominator(values):
    """Resource bound for exact stage construction, independent of monetary precision."""
    denominator = 1
    for value in values:
        if value.denominator.bit_length() <= 4096:
            denominator = lcm(denominator, value.denominator)
            if denominator.bit_length() <= 4096:
                continue
        raise TimeoutError("Rational objective scaling exceeded the 4096-bit construction budget")
    return denominator


def availability(evaluation):
    case = evaluation.case
    targets = case.of(Target)
    tiers = {i.sku_id: i.service_tier for i in case.of(Item)}
    stock = {(d.sku, d.day): d for d in evaluation.result.stock}
    totals = {}
    stock_by_sku, reserve_by_sku = defaultdict(list), defaultdict(list)
    for d in stock.values():
        stock_by_sku[d.sku].append(d)
        counts = totals.setdefault(d.sku, [0, 0])
        counts[0] += d.shortage
        counts[1] += d.demand
    for t in targets:
        if t.target_kind == "END_STOCK":
            reserve_by_sku[t.sku_id].append(t)
            totals[t.sku_id][0] += max(0, t.target_units - stock[t.sku_id, t.due_date].closing_usable)
            totals[t.sku_id][1] += t.target_units
    gaps = {}
    for sku, (unmet, target) in totals.items():
        tier = tiers[sku]
        gaps[tier] = gaps.get(tier, Fraction(0)) + (Fraction(unmet, target) if target else 0)
    # Independent numerator: requested units minus issued movements, plus unmet dated stock targets.
    for tier, claimed in gaps.items():
        verified = Fraction(0)
        for sku in (s for s in totals if tiers[s] == tier):
            days = stock_by_sku[sku]
            reserves = reserve_by_sku[sku]
            required = sum(d.demand for d in days) + sum(t.target_units for t in reserves)
            filled = sum(n for d in days for _, _, n in d.issued)
            filled += sum(min(t.target_units, stock[sku, t.due_date].closing_usable) for t in reserves)
            if required:
                verified += 1 - Fraction(filled, required)
        if verified != claimed:
            raise VerificationError("Availability does not reconcile with verified dispensing")
    return tuple(sorted(gaps.items()))


def _identity(e):
    # Aggregate identical operational lines. Internal IDs, input order and evidence labels
    # are not a reason to present a second basket. Actual payments distinguish rounded terms.
    tmap = {t.terms_id: t for t in e.case.of(Terms)}
    lines = {}
    for o, n in e.case.lines:
        t = tmap[o.terms_id]
        key = (
            t.supplier_id,
            o.sku_id,
            o.units_per_pack,
            o.pack_price,
            o.discount_rate,
            o.tax_rate,
            o.tax_basis,
            o.arrival_at,
            o.last_usable_date,
        )
        lines[key] = lines.get(key, 0) + n
    bills = tuple(
        sorted(
            (i.supplier, i.net, i.tax, i.fee, tuple(sorted((at, n) for _, at, n in i.payments)))
            for i in e.result.invoices
        )
    )
    return tuple(sorted(lines.items())), bills


class _Search:
    def __init__(self, report, draw_at, scenario_id, cost_policy, applicable, remainder, limit, seconds):
        if type(limit) is not int or limit < 1 or not isfinite(seconds) or seconds <= 0:
            raise ValueError("Positive finite search limits required")
        self.started = monotonic()
        self.deadline = self.started + seconds
        self.max_candidates = limit
        self.report = report
        self.options = dict(
            draw_at=dict(draw_at), scenario_id=scenario_id, largest_remainder_terms=frozenset(remainder)
        )
        rows = report.financial_inputs(
            "scenario_inventory" if scenario_id is not None else "target_planning"
        )
        self.rows = rows
        (policy,) = (r for r in rows if isinstance(r, Policy))
        confirmed = (policy.priority_1, policy.priority_2, policy.priority_3)
        self.objectives = confirmed
        self.notes = set()
        try:
            if scenario_id is None or cost_policy is None:
                raise ValueError("Profit needs a sales scenario and confirmed cost policy")
            cost_policy.validate(report.tenant_id)
            report.financial_inputs("scenario_profit")
        except ValueError as exc:
            remaining = tuple(o for o in confirmed if o != Objective.PROFIT)
            if (
                applicable is None
                or applicable.tenant_id != report.tenant_id
                or not applicable.confirmation_ref.strip()
                or applicable.objectives != remaining
            ):
                raise ValueError(f"{exc}. Confirm applicable priorities {remaining}") from exc
            self.objectives = remaining
            self.notes.add(f"{applicable.confirmation_ref}: {exc}")
        else:
            if applicable is not None and (
                applicable.objectives != confirmed
                or applicable.tenant_id != report.tenant_id
                or not applicable.confirmation_ref.strip()
            ):
                raise ValueError("Applicable policy conflicts with calculable confirmed priorities")
        self.cost_policy = cost_policy
        self.applicable_policy = applicable
        scope = {r.sku_id for r in rows if isinstance(r, Target)}
        suppliers = {r.terms_id: r.supplier_id for r in rows if isinstance(r, Terms)}
        self.offers = tuple(
            sorted(
                (r for r in rows if isinstance(r, Offer) and r.sku_id in scope),
                key=lambda o: (o.sku_id, suppliers[o.terms_id], o.offer_id),
            )
        )
        self.best = {}
        self.first_feasible = None
        self.rank_times = []
        self.proof_method = None
        self.prepared = None
        self.cached = {}
        self.violations = {}
        self.evaluated = 0
        self.uncertain = False

    def check(self):
        if monotonic() >= self.deadline or self.evaluated >= self.max_candidates:
            raise TimeoutError("Search time or candidate limit reached")

    def replay_incumbent(self, previous: Candidate):
        """Only the offer quantities carry over. Establish feasibility and the key afresh."""
        self.prepared = _prepare(self.report, reuse_stock=True, **self.options)
        prior = previous.evaluation
        if (replace(prior.case, lines=()) != self.prepared.template
                or prior.evidence_refs != self.prepared.evidence):
            raise ValueError("Prior basket belongs to different evidence or search inputs")
        packs = {o.offer_id: n for o, n in prior.case.lines}
        if len(packs) != len(prior.case.lines) or not packs.keys() <= self.prepared.offers.keys():
            raise ValueError("Invalid prior basket offer lines")
        candidate = self.score(tuple(packs.get(o.offer_id, 0) for o in self.offers),
                               returned_incumbent=True)
        if candidate is None or not candidate.evaluation.result.feasible:
            raise ValueError("Prior basket could not be independently reverified")

    def score(self, quantities, *, prepared=None, offers=None, retain=True, returned_incumbent=False):
        if not returned_incumbent:
            self.check()
        if prepared is None and quantities in self.cached:
            return self.cached[quantities]
        self.evaluated += 1
        offers = self.offers if offers is None else offers
        basket = {o.offer_id: n for o, n in zip(offers, quantities, strict=True) if n}
        try:
            if prepared is None and self.prepared is None:
                self.prepared = _prepare(self.report, reuse_stock=True, **self.options)
            e = (self.prepared if prepared is None else prepared).evaluate(basket)
        except VerificationError:
            raise
        except ValueError as exc:
            self.notes.add(str(exc))
            self.uncertain = True
            return None
        if e.result.status == "INDETERMINATE":
            self.uncertain = True
            self.notes.add("Unresolved future warehouse occupancy")
        for code, reference in e.result.violations:
            self.violations.setdefault(code, reference)
        p = _verified_profit(e, self.cost_policy) if Objective.PROFIT in self.objectives else None
        safety = min(point.surplus for point in e.result.cash)
        if safety != min(point.balance - point.reserve for point in e.result.cash):
            raise VerificationError("Financial safety does not reconcile with the cash ledger")
        gaps = availability(e)
        key = []
        for obj in self.objectives:
            if obj == Objective.SAFETY:
                key.append(-safety)
            elif obj == Objective.PROFIT:
                key.append(-p.contribution)
            else:
                key.extend(value for _, value in gaps)
        key.extend((e.result.committed_fils, len(e.result.invoices), sum(quantities)))
        key.extend(-n for n in quantities)
        candidate = Candidate(quantities, e, p, safety, gaps, tuple(key), _identity(e))
        if prepared is None:
            if len(self.cached) == 16:
                del self.cached[next(iter(self.cached))]
            self.cached[quantities] = candidate
        if retain and e.result.feasible:
            if self.first_feasible is None:
                self.first_feasible = monotonic() - self.started
            old = self.best.get(candidate.identity)
            if old is None or candidate.key < old.key:
                self.best[candidate.identity] = candidate
            if len(self.best) > 4:
                del self.best[max(self.best, key=lambda identity: self.best[identity].key)]
        return candidate

    def finish(self, method, complete, proven=0, *, limited=False):
        ranked = tuple(sorted(self.best.values(), key=lambda c: c.key))
        labels = []
        if ranked:
            for obj in self.objectives:
                labels.extend(
                    [f"G[{tier}]" for tier, _ in ranked[0].gaps]
                    if obj == Objective.AVAILABILITY
                    else [obj.value]
                )
            labels.extend(("commitment_fils", "supplier_count", "pack_count"))
            labels.extend(o.offer_id for o in self.offers)
        differences = []
        for a, b in zip(ranked, ranked[1:]):
            i = next(i for i, (x, y) in enumerate(zip(a.key, b.key)) if x != y)
            label = labels[i]
            negate = label in ("SAFETY", "PROFIT") or i >= len(labels) - len(self.offers)
            differences.append(
                (label, -a.key[i] if negate else a.key[i], -b.key[i] if negate else b.key[i])
            )
        certified = complete and not self.uncertain
        proofs = len(ranked) if certified else min(max(proven, len(self.rank_times)), len(ranked))
        if self.uncertain:
            proofs = 0
        if ranked:
            status = "OPTIMAL" if proofs else "FEASIBLE_UNPROVEN"
        elif certified:
            status = "INFEASIBLE"
            self.notes.add("No combination satisfies all mandatory constraints")
            self.notes.update(f"Observed {code}: {ref}" for code, ref in self.violations.items())
        else:
            status = "LIMIT" if (limited or method == "milp") and not self.uncertain else "INDETERMINATE"
        elapsed = monotonic() - self.started
        return SearchResult(
            method,
            status,
            ranked,
            tuple(differences),
            self.evaluated,
            elapsed,
            tuple(sorted(self.notes)),
            proofs,
            self.objectives,
            self.cost_policy if Objective.PROFIT in self.objectives else None,
            self.applicable_policy,
            self.first_feasible,
            tuple(self.rank_times[:proofs]) if method != "exhaustive" else
                (elapsed,) * proofs,
            ("exhaustive" if method == "exhaustive" else self.proof_method)
            if proofs or status == "INFEASIBLE" else None,
        )


def _bulk_seed(search, base):
    """Probe one multi-SKU basket early, then rely on exact replay and ranking."""
    if base is None:
        return None
    dates = {}
    needs = defaultdict(int)
    for day in base.evaluation.result.stock:
        if day.shortage:
            dates.setdefault(day.sku, day.day)
            needs[day.sku] += day.shortage
        dates.setdefault((day.sku, day.day), day.closing_usable)
    for target in base.evaluation.case.of(Target):
        if target.target_kind == "END_STOCK":
            missing = max(0, target.target_units - dates[target.sku_id, target.due_date])
            if missing:
                needs[target.sku_id] += missing
                dates[target.sku_id] = min(dates.get(target.sku_id, target.due_date), target.due_date)
    picked = {}
    zone = base.evaluation.case.zone
    for i, offer in enumerate(search.offers):
        wanted = needs[offer.sku_id]
        minimum = max(1, offer.min_line_packs)
        if not wanted or minimum > offer.max_packs:
            continue
        arrival = offer.arrival_at.astimezone(zone).date()
        if arrival > dates[offer.sku_id]:
            continue
        order = (Fraction(offer.pack_price) * (1 - Fraction(offer.discount_rate)) / offer.units_per_pack,
                 offer.arrival_at, i)
        quantity = min(offer.max_packs, max(minimum, (wanted + offer.units_per_pack - 1) // offer.units_per_pack))
        if offer.sku_id not in picked or order < picked[offer.sku_id][0]:
            picked[offer.sku_id] = order, quantity
    if len(picked) < 2:
        return None
    quantities = [0] * len(search.offers)
    for (_, _, i), n in picked.values():
        quantities[i] = n
    candidate = search.score(tuple(quantities))
    if candidate is None or candidate.evaluation.result.feasible:
        return candidate
    # Expensive full-coverage seeds may exceed budget or dated liquidity. Try
    # geometrically smaller subsets in stable SKU hash order, verifying each.
    if any(code in {"BUDGET", "LIQUIDITY"} for code, _ in candidate.evaluation.result.violations):
        selected = sorted(picked, key=lambda sku: sha256(sku.encode()).digest())
        while len(selected) > 1:
            cut = (len(selected) + 1) // 2
            for sku in selected[cut:]:
                quantities[picked[sku][0][-1]] = 0
            selected = selected[:cut]
            trial = search.score(tuple(quantities))
            if trial and trial.evaluation.result.feasible:
                return trial
    return candidate


def _additions_dominated(offers, candidate):
    """Check whether any single addition could improve a fully covered seed."""
    if any(gap for _, gap in candidate.gaps):
        return False
    case = candidate.evaluation.case
    used = {invoice.supplier for invoice in candidate.evaluation.result.invoices}
    terms = {t.terms_id: t.supplier_id for t in case.of(Terms)}
    additions = [o for o, n in zip(offers, candidate.quantities, strict=True) if n < o.max_packs]
    if any(terms[o.terms_id] in used for o in additions):
        return False  # Extra goods might redistribute the cost of the existing invoice.
    priority = {(o.sku_id, "offer", o.offer_id): (o.last_usable_date, o.arrival_at) for o, _ in case.lines}
    priority.update({(r.sku_id, "lot", r.lot_id): (r.last_usable_date, r.available_from)
                     for r in case.of(Lot)})
    priority.update({(r.sku_id, "inbound", r.inbound_line_id): (r.last_usable_date, r.arrival_at)
                     for r in case.of(Inbound)})
    last = {}
    for day in candidate.evaluation.result.stock:
        for kind, ref, _ in day.issued:
            p = priority[day.sku, kind, ref]
            last[day.sku] = max(last.get(day.sku, p), p)
    # Strict priority avoids relying on lot-ID tie breaks. No existing issue moves,
    # new costs/payments are nonnegative, and the pack-count tie break grows.
    return all(o.sku_id not in last or last[o.sku_id] < (o.last_usable_date, o.arrival_at)
               for o in additions)


def _greedy(search):
    current = search.score((0,) * len(search.offers))
    bulk = _bulk_seed(search, current)

    def progress(c):
        stock = {(d.sku, d.day): d for d in c.evaluation.result.stock}
        deficit = 0
        for t in c.evaluation.case.of(Target):
            d = stock[t.sku_id, t.due_date]
            supplied = d.closing_usable if t.target_kind == "END_STOCK" else d.demand - d.shortage
            floor = d.required_end_stock if t.target_kind == "END_STOCK" else d.required_service
            deficit += max(0, floor - supplied)
        return deficit, c.key

    # Sample every part of the stable offer domain before descending into a SKU.
    # Ranking of evaluated baskets still uses the exact confirmed key.
    by_sku = defaultdict(list)
    for i, offer in enumerate(search.offers):
        by_sku[offer.sku_id].append(i)
    sku_order = sorted(by_sku, key=lambda sku: sha256(sku.encode()).digest())
    visit_order = [by_sku[sku][(rank + wave) % len(by_sku[sku])]
                   for wave in range(max(map(len, by_sku.values()), default=0))
                   for rank, sku in enumerate(sku_order) if wave < len(by_sku[sku])]
    if bulk and bulk.evaluation.result.feasible and progress(bulk) < progress(current):
        current = bulk
        if _additions_dominated(search.offers, bulk):
            search.notes.add("Full verified coverage; no single addition can improve the seed")
            return
    while current is not None:
        q = current.quantities
        winner = current
        for i in visit_order:
            o = search.offers[i]
            n = max(1, o.min_line_packs) if q[i] == 0 else q[i] + 1
            if n > o.max_packs:
                continue
            c = search.score(q[:i] + (n,) + q[i + 1 :])
            if (
                c
                and all(code == "TARGET_FLOOR" for code, _ in c.evaluation.result.violations)
                and progress(c) < progress(winner)
            ):
                winner = c
        if winner is current:
            break
        current = winner


def optimize(
    report: ImportReport,
    *,
    method: Literal["milp", "greedy", "exhaustive"],
    draw_at: Mapping[date, datetime],
    scenario_id: str | None = None,
    cost_policy: CostPolicy | None = None,
    applicable_policy: ApplicablePolicy | None = None,
    largest_remainder_terms=frozenset(),
    max_candidates: int = 10000,
    time_limit: float = 20.0,
    prior_incumbent: Candidate | None = None,
) -> SearchResult:
    """Run one bounded search. An explicit follow-up can replay its previous best basket."""
    search = _Search(
        report,
        draw_at,
        scenario_id,
        cost_policy,
        applicable_policy,
        largest_remainder_terms,
        max_candidates,
        time_limit,
    )
    if prior_incumbent is not None:
        search.replay_incumbent(prior_incumbent)
    try:
        if method == "exhaustive":
            if space_size(search.offers) > max_candidates:
                raise TimeoutError("Enumeration domain exceeds configured small-case limit")
            for vector in product(*(choices(o) for o in search.offers)):
                search.score(vector)
            return search.finish(method, True)
        if method == "greedy":
            search.notes.add("Greedy search visits selected neighbors and cannot certify global ranks or infeasibility")
            _greedy(search)
        elif method == "milp":
            try:
                from .milp import solve
            except ModuleNotFoundError as exc:
                if exc.name not in {"scipy", "numpy"}:
                    raise
                search.notes.add(f"Missing pinned optimization dependency: {exc.name}")
                search.uncertain = True
                return search.finish(method, False)

            return solve(search)
        else:
            raise ValueError("Unknown optimization method")
    except TimeoutError as exc:
        search.notes.add(str(exc))
        return search.finish(method, False, limited=True)
    return search.finish(method, False)
