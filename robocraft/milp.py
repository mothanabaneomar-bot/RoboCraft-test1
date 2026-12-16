"""Multiple-choice MILP with exact local FEFO/invoice patterns and shared cash constraints."""

from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from itertools import chain, product
from math import gcd, isfinite
from time import monotonic

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import csc_matrix

from .basket import VerificationError, _prepare
from .contracts import Objective, Terms, Installment, Target, fils
from .optimization import _bulk_seed, _common_denominator, choices, space_size
from .frontier import certify
from .financial_core import _payments


def _additive_contract(term, offers, schedule, remainder_terms):
    """Sufficient lattice conditions for exact per-SKU goods and dated payments."""
    shares = [Fraction(s.share_num, s.share_den) for s in schedule]
    split = any(s.denominator > 1 for s in shares)
    invoice = term.rounding_stage == "INVOICE"
    if not split and not invoice:
        return True
    if invoice and len({(o.tax_basis, o.tax_rate) for o in offers}) > 1:
        return False
    if split and term.terms_id not in remainder_terms and any(
        (fils(term.final_order_fee) * s).denominator != 1 for s in shares
    ):
        return False
    quantum = fils(term.rounding_quantum)
    for o in offers:
        price = Fraction(o.pack_price) * 1000 * (1 - Fraction(o.discount_rate))
        rate = Fraction(o.tax_rate)
        net = price / (1 + rate) if o.tax_basis == "INCLUSIVE" else price
        gross = net * (1 + rate)
        if (net / quantum).denominator != 1 or (gross / quantum).denominator != 1:
            return False
        if any((gross * s).denominator != 1 for s in shares):
            return False
    return True


def _components(search):
    """Connect any SKUs whose invoices cannot be safely split across local patterns."""
    parent = {r.sku_id: r.sku_id for r in search.rows if isinstance(r, Target)}

    def root(s):
        while parent[s] != s:
            parent[s] = parent[parent[s]]
            s = parent[s]
        return s

    terms = {r.terms_id: r for r in search.rows if isinstance(r, Terms)}
    suppliers = defaultdict(list)
    for o in search.offers:
        suppliers[terms[o.terms_id].supplier_id].append(o)
    shared = {}
    for offers in suppliers.values():
        ids = {o.terms_id for o in offers}
        key = offers[0].terms_id
        schedule = [s for s in search.rows if isinstance(s, Installment) and s.terms_id == key]
        if len(ids) > 1 or not _additive_contract(
            terms[key], offers, schedule, search.options["largest_remainder_terms"]
        ):
            for o in offers:
                parent[root(o.sku_id)] = root(offers[0].sku_id)
        elif len({o.sku_id for o in offers}) > 1:
            term = terms[offers[0].terms_id]
            shared[term.terms_id] = term
    groups = defaultdict(set)
    for sku in sorted(parent):
        groups[root(sku)].add(sku)
    return tuple(groups.values()), shared


def _integer_scale(values):
    numbers = list(map(Fraction, values))
    den = _common_denominator(numbers)
    ints = [int(n * den) for n in numbers]
    unit = gcd(*ints) or 1
    return [v // unit for v in ints], Fraction(unit, den)


class _Model:
    def __init__(self, upper):
        if any(type(v) is not int or v < 0 for v in upper):
            raise ValueError("Finite nonnegative integer variable bounds required")
        self.upper = tuple(upper)
        self.rows = []
        self.lo = []
        self.hi = []

    def add(self, row, low=-np.inf, high=np.inf):
        if (low != -np.inf and type(low) is not int) or (high != np.inf and type(high) is not int):
            raise ValueError("Exact integer row bounds required")
        self.rows.append(self._integer_row(row))
        self.lo.append(low)
        self.hi.append(high)

    def _integer_row(self, row):
        if any(type(j) is not int or not 0 <= j < len(self.upper) or type(v) is not int
               for j, v in row.items()):
            raise ValueError("Integer coefficients and valid variable indices required")
        return {j: v for j, v in row.items() if v}

    def _candidate(self, obj, deadline, retain):
        # This bound only controls conversion to the binary64 candidate generator.
        # Even below it a floating optimum or dual bound can be one fil wrong.
        if (not self.upper or any(hi >= 2**42 for hi in self.upper)
                or any(sum(abs(a) for a in row.values()) >= 2**42 for row in [obj, *self.rows])
                or any(abs(b) >= 2**42 for b in self.lo if b != -np.inf)
                or any(abs(b) >= 2**42 for b in self.hi if b != np.inf)):
            return None
        n = len(self.upper)
        ri, ci, data = [], [], []
        for i, row in enumerate(self.rows):
            for j, v in row.items():
                ri.append(i)
                ci.append(j)
                data.append(v)
        constraints = LinearConstraint(
            csc_matrix((data, (ri, ci)), shape=(len(self.rows), n)), self.lo, self.hi
        )
        objective = np.zeros(n)
        for j, v in obj.items():
            objective[j] = v
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("MILP time limit")
        result = milp(
            objective,
            integrality=np.ones(n),
            bounds=Bounds(np.zeros(n), self.upper),
            constraints=constraints,
            options={"mip_rel_gap": 0.0, "time_limit": remaining},
        )
        x = None
        if result.x is not None:
            x = self._checked_assignment(result.x)
            retain(x)
        if result.status == 1:
            raise TimeoutError(f"MILP stopped: {result.message}")
        return x

    def minimum(self, obj, deadline, retain):
        """Return a certified exact minimum, or None only after proving the domain empty."""
        if deadline <= monotonic():
            raise TimeoutError("MILP time limit before integer certification")
        objective = self._integer_row(obj)
        best = self._candidate(objective, deadline, retain)
        best_value = None if best is None else sum(a * best[j] for j, a in objective.items())
        rows = []
        for row, low, high in zip(self.rows, self.lo, self.hi, strict=True):
            if high != np.inf:
                rows.append((tuple(row.items()), high))
            if low != -np.inf:
                rows.append((tuple((j, -a) for j, a in row.items()), -low))
        terms = tuple(objective.items())
        stack = [([0] * len(self.upper), list(self.upper))]
        while stack:
            lower, upper = stack.pop()
            # With integer coefficients, an improvement has objective <= best - 1.
            constraints = rows if best is None else chain(rows, ((terms, best_value - 1),))
            if not self._propagate(lower, upper, constraints, deadline):
                continue
            j = next((i for i, (lo, hi) in enumerate(zip(lower, upper)) if lo < hi), None)
            if j is None:
                best = tuple(lower)
                best_value = sum(a * best[i] for i, a in terms)
                retain(best)
                continue
            mid = (lower[j] + upper[j]) // 2
            left_hi, right_lo = upper.copy(), lower.copy()
            left_hi[j], right_lo[j] = mid, mid + 1
            left, right = (lower, left_hi), (right_lo, upper)
            stack.extend((left, right) if objective.get(j, 0) < 0 else (right, left))
        return best

    @staticmethod
    def _propagate(lower, upper, constraints, deadline):
        """Intersect a box with necessary bounds from each integer inequality."""
        constraints = tuple(constraints)
        changed = True
        while changed:
            if monotonic() >= deadline:
                raise TimeoutError("Exact integer certificate search reached its time limit")
            changed = False
            for terms, bound in constraints:
                minimum = sum(a * (lower[j] if a > 0 else upper[j]) for j, a in terms)
                slack = bound - minimum
                if slack < 0:
                    return False
                for j, a in terms:
                    if a > 0:
                        hi = lower[j] + slack // a
                        if hi < upper[j]:
                            upper[j] = hi
                            changed = True
                    else:
                        lo = upper[j] - slack // -a
                        if lo > lower[j]:
                            lower[j] = lo
                            changed = True
        return True

    def _checked_assignment(self, values):
        if len(values) != len(self.upper) or not all(isfinite(v) for v in values):
            raise TimeoutError("Invalid solver assignment")
        x = tuple(round(float(v)) for v in values)
        if any(not 0 <= v <= hi for v, hi in zip(x, self.upper)):
            raise TimeoutError("Invalid solver integer assignment")
        for row, lo, hi in zip(self.rows, self.lo, self.hi):
            if not lo <= sum(v * x[j] for j, v in row.items()) <= hi:
                raise TimeoutError("Solver assignment failed exact constraint replay")
        return x


def _patterns(search):
    patterns, blocks = [], []
    subsets, shared = _components(search)
    indexes = {o.offer_id: i for i, o in enumerate(search.offers)}
    by_sku = defaultdict(list)
    global_rows = []
    for row in search.report.accepted:
        if row.origin.table in {"sales", "returns", "return_evidence"}:
            continue
        if hasattr(row.value, "sku_id"):
            by_sku[row.value.sku_id].append(row)
        elif isinstance(row.value, Terms) and row.value.terms_id in shared:
            # The master applies the original order minimum and charges the fee once.
            global_rows.append(replace(row, value=replace(row.value, min_goods=Decimal(0),
                                                          final_order_fee=Decimal(0))))
        else:
            global_rows.append(row)
    seed = [0] * len(search.offers)
    for subset in subsets:
        search.check()
        offers = tuple(o for o in search.offers if o.sku_id in subset)
        if space_size(offers) > search.max_candidates - search.evaluated:
            raise TimeoutError("Component pattern domain exceeds the configured limit")
        records = tuple(chain(global_rows, *(by_sku[sku] for sku in sorted(subset))))
        local = replace(search.report, accepted=records)
        prepared = _prepare(local, reuse_stock=True, **search.options)
        indices = []
        for q in product(*(choices(o) for o in offers)):
            c = search.score(q, prepared=prepared, offers=offers, retain=False)
            if c is None or not c.evaluation.result.feasible:
                continue
            indices.append(len(patterns))
            patterns.append((c, tuple((indexes[o.offer_id], n) for o, n in zip(offers, q) if n)))
        if not indices:
            # A later component can still expose an unresolved policy. Preserve that
            # evidence before distinguishing an empty domain from incomplete analysis.
            blocks.append(indices)
            continue
        blocks.append(indices)
        _, lines = min((patterns[j] for j in indices), key=lambda pattern: pattern[0].key)
        for i, n in lines:
            seed[i] = n
        count = len(blocks)
        if any(seed) and (count == len(subsets) or count & (count - 1) == 0):
            search.score(tuple(seed))
    return (patterns, blocks, shared) if all(blocks) else None


def _canonical_stages(pack_rows, offers):
    """Encode consecutive canonical digits exactly, with bounded integer coefficients."""
    stage, span = {}, 0
    for row, offer in zip(pack_rows, offers, strict=True):
        if not row:
            continue
        radix = offer.max_packs + 1
        combined = {j: v * radix for j, v in stage.items()}
        for j, value in row.items():
            combined[j] = combined.get(j, 0) + value
        if stage and (span * radix + radix - 1 >= 2**20 or sum(map(abs, combined.values())) >= 2**26):
            yield stage
            stage, span = row, radix - 1
        else:
            stage, span = combined, span * radix + radix - 1
    if stage:
        yield stage


def solve(search):
    base = search.score((0,) * len(search.offers))
    if base is None:
        return search.finish("milp", False)
    _bulk_seed(search, base)
    generated = _patterns(search)
    if generated is None:
        if search.best:
            raise VerificationError("Empty component conflicts with a known feasible basket")
        search.proof_method = "component_exhaustion"
        return search.finish("milp", True)
    patterns, blocks, shared = generated

    if certify(search, base, patterns, blocks, shared):
        return search.finish("milp", True)
    model, stages, safety, overhead, cost, profits, tier_rows = _build_model(search, base, patterns, blocks, shared)
    return _rank(search, patterns, model, stages, safety, overhead, cost, profits, tier_rows)


def _build_model(search, base, patterns, blocks, shared):
    k = len(patterns)
    supplier_names = sorted({i.supplier for c, _ in patterns for i in c.evaluation.result.invoices})
    used = {name: k + j for j, name in enumerate(supplier_names)}
    safety = k + len(used)
    base_cash = base.evaluation.result.cash
    max_safe = max(0, max(p.surplus for p in base_cash))
    model = _Model([1] * safety + [max_safe])
    block_ids = {}
    for block, indices in enumerate(blocks):
        model.add(dict.fromkeys(indices, 1), 1, 1)
        block_ids.update(dict.fromkeys(indices, block))
    sums = defaultdict(list)
    pack_rows = [dict() for _ in search.offers]
    installments = []
    tier_rows = defaultdict(dict)
    profits = []
    for j, (c, lines) in enumerate(patterns):
        inv = c.evaluation.result.invoices
        for i in inv:
            sums[i.supplier].append(j)
        installments.append([(at, v) for i in inv for _, at, v in i.payments])
        for i, n in lines:
            pack_rows[i][j] = -n
        profits.append(-c.profit.contribution if c.profit else 0)
        for tier, g in c.gaps:
            tier_rows[tier][j] = g
    for supplier, var in used.items():
        cols = sums[supplier]
        activation = defaultdict(dict)
        for j in cols:
            activation[block_ids[j]][j] = 1
        for row in activation.values():
            model.add({**row, var: -1}, high=0)
        model.add({**dict.fromkeys(cols, -1), var: 1}, high=0)
    cost = {j: c.evaluation.result.committed_fils for j, (c, _) in enumerate(patterns)}
    overhead = {}
    fee_payments = {}
    for key, t in shared.items():
        if t.supplier_id not in used:
            continue
        var = used[t.supplier_id]
        overhead[var] = cost[var] = fils(t.final_order_fee)
        schedule = [r for r in search.rows if isinstance(r, Installment) and r.terms_id == key]
        fee_payments[var] = _payments(cost[var], schedule, key in search.options["largest_remainder_terms"])
        eligible = {
            j: (i.net if t.min_basis == "MERCHANDISE_NET" else i.net + i.tax)
            for j, (c, _) in enumerate(patterns)
            for i in c.evaluation.result.invoices
            if i.terms == key
        }
        model.add({**eligible, var: -fils(t.min_goods)}, low=0)
    model.add(cost, high=fils(base.evaluation.case.policy.budget_remaining))
    for at in sorted({p.at for p in base_cash} | {t for group in installments for t, _ in group}):
        cash = next(p.surplus for p in reversed(base_cash) if p.at <= at)
        row = {j: sum(v for t, v in group if t <= at) for j, group in enumerate(installments)}
        row.update({var: sum(n for _, due, n in pay if due <= at) for var, pay in fee_payments.items()})
        model.add({**row, safety: 1}, high=cash)
    stages = []
    for objective in search.objectives:
        if objective == Objective.SAFETY:
            stages.append({safety: -1})
        elif objective == Objective.PROFIT:
            values = {**dict(enumerate(profits)), **overhead}
            if len(blocks) == 1:
                # Exactly one column is chosen: the order of exact rational values is
                # sufficient and avoids an enormous least common denominator.
                full = [
                    p + sum(overhead.get(used[i.supplier], 0) for i in c.evaluation.result.invoices)
                    for p, (c, _) in zip(profits, patterns)
                ]
                order = {value: rank for rank, value in enumerate(sorted(set(full)))}
                stages.append({j: order[value] for j, value in enumerate(full)})
            else:
                stages.append(dict(zip(values, _integer_scale(values.values())[0])))
        else:
            for _, row in sorted(tier_rows.items()):
                vals, _ = _integer_scale(row.values())
                stages.append(dict(zip(row, vals)))
    stages.extend(
        [
            cost,
            dict.fromkeys(used.values(), 1),
            {j: sum(n for _, n in lines) for j, (_, lines) in enumerate(patterns)},
        ]
    )
    stages.extend(_canonical_stages(pack_rows, search.offers))
    return model, stages, safety, overhead, cost, profits, tier_rows


def _rank(search, patterns, model, stages, safety, overhead, cost, profits, tier_rows):
    k = len(patterns)
    proven = 0
    certified_ids = set()

    def quantities(x):
        selected = [j for j in range(k) if x[j]]
        q = [0] * len(search.offers)
        for j in selected:
            for i, n in patterns[j][1]:
                q[i] = n
        return selected, tuple(q)

    def retain(x):
        _, q = quantities(x)
        if q not in search.cached and search.evaluated >= search.max_candidates:
            raise TimeoutError("Candidate limit reached during exact certification")
        candidate = search.score(q, returned_incumbent=True)
        if candidate is None or not candidate.evaluation.result.feasible:
            raise VerificationError("MILP incumbent failed full basket replay")
        return candidate

    try:
        while proven < 4:
            # Fix each optimum by exact equality. Reopen all levels for each alternative.
            frozen = len(model.rows)
            x = None
            for obj in stages:
                obj = {j: v for j, v in obj.items() if v}
                if not obj and x is not None:
                    continue
                assignment = model.minimum(obj, search.deadline, retain)
                if assignment is None:
                    if x is not None:
                        raise VerificationError(
                            "Solver rejected its previously verified feasible assignment"
                        )
                    if any(identity not in certified_ids for identity in search.best):
                        raise VerificationError("Solver rejected a known feasible basket")
                    if search.proof_method is None:
                        search.proof_method = "exact_integer_search"
                    return search.finish("milp", True)
                x = assignment
                value = sum(v * x[j] for j, v in obj.items())
                model.add(obj, value, value)
            del model.rows[frozen:]
            del model.lo[frozen:]
            del model.hi[frozen:]
            selected, q = quantities(x)
            c = retain(x)
            if c is None or not c.evaluation.result.feasible:
                raise VerificationError("MILP solution failed full basket replay")
            fees = sum(v * x[j] for j, v in overhead.items())
            if (
                c.safety != x[safety]
                or c.evaluation.result.committed_fils != sum(cost[j] for j in selected) + fees
                or (c.profit and c.profit.contribution != -sum(profits[j] for j in selected) - fees)
                or any(g != sum(tier_rows[tier].get(j, 0) for j in selected) for tier, g in c.gaps)
            ):
                raise VerificationError("MILP objective failed exact full basket replay")
            model.add(dict.fromkeys(selected, 1), high=len(selected) - 1)
            # The base incumbent may have been present before its rank was proven.
            certified_ids.add(c.identity)
            if len(certified_ids) > len(search.rank_times) and not search.uncertain:
                search.rank_times.append(monotonic() - search.started)
                search.proof_method = ("component_frontier+exact_integer_search"
                                       if search.proof_method and "component_frontier" in search.proof_method
                                       else "exact_integer_search")
            proven = len(certified_ids)
        return search.finish("milp", True)
    except TimeoutError as exc:
        search.notes.add(str(exc))
        return search.finish("milp", False, proven)
