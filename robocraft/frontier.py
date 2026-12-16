"""Exact k-best relaxation for component patterns with a binding terminal cash floor."""

from heapq import nsmallest
from operator import add
from time import monotonic

from .basket import VerificationError
from .contracts import Objective, fils
from .optimization import _common_denominator


def certify(search, base, patterns, blocks, shared):
    """Prove ranks from complete SKU blocks and the shared contracts proven additive by _components.

    At/after the last payable date, every selected invoice is paid. If base safety is
    attained there, earlier cash can never be lower than base safety minus total cost:
    every payment is nonnegative. Thus this ranking uses the exact full cash minimum.
    Hard constraints relaxed across blocks are rechecked on each original full basket.
    """
    if len(blocks) < 2 or search.uncertain:
        return False
    suppliers = sorted({i.supplier for c, _ in patterns for i in c.evaluation.result.invoices})
    if len(suppliers) > 4:
        return False
    cash = base.evaluation.result.cash
    last_due = max((at for c, _ in patterns for i in c.evaluation.result.invoices
                    for _, at, _ in i.payments), default=cash[0].at)
    terminal = next(p.surplus for p in reversed(cash) if p.at <= last_due)
    if min([terminal] + [p.surplus for p in cash if p.at > last_due]) != base.safety:
        return False

    bits = {name: 1 << k for k, name in enumerate(suppliers)}
    fees = {bits[t.supplier_id]: fils(t.final_order_fee) for t in shared.values()
            if t.supplier_id in bits}
    radices = [o.max_packs + 1 for o in search.offers]
    place = 1
    places = [0] * len(radices)
    for i in reversed(range(len(radices))):
        places[i] = place
        place *= radices[i]
    tiers = [tier for tier, _ in base.gaps]

    def key(cost, negative_profit, gaps, safety_cost, packs, canonical):
        result = []
        for obj in search.objectives:
            if obj == Objective.SAFETY:
                result.append(safety_cost)
            elif obj == Objective.PROFIT:
                result.append(negative_profit)
            else:
                result.extend(gaps.get(tier, 0) for tier in tiers)
        return (*result, cost, packs, canonical)

    options = []
    for c, lines in patterns:
        result = c.evaluation.result
        mask = sum(bits[i.supplier] for i in result.invoices)
        value = key(result.committed_fils, -c.profit.contribution if c.profit else 0,
                    dict(c.gaps), result.committed_fils, sum(n for _, n in lines),
                    -sum(places[i] * n for i, n in lines))
        options.append((mask, value))
    # Common integer units per coordinate, preserving exact lexicographic order.
    scales = tuple(_common_denominator(column) for column in
                   zip(*(v for _, v in options)))
    def scale(v):
        return tuple(int(x * s) for x, s in zip(v, scales, strict=True))
    options = [(m, scale(v)) for m, v in options]
    width = 8
    frontier = {0: [(0,) * len(scales)]}
    truncated = set()
    for block in blocks:
        search.check()
        merged = {}
        next_truncated = set()
        for j in block:
            bits_used, delta = options[j]
            for old, prefixes in frontier.items():
                mask = old | bits_used
                dest = merged.setdefault(mask, [])
                dest.extend(tuple(map(add, prefix, delta)) for prefix in prefixes)
                if old in truncated or len(dest) > width:
                    next_truncated.add(mask)
        frontier = {mask: nsmallest(width, entries) for mask, entries in merged.items()}
        truncated = next_truncated

    candidates = []
    unseen_bound = None
    for mask, entries in frontier.items():
        fee = sum(amount for bit, amount in fees.items() if mask & bit)
        extra = scale(key(fee, fee, {}, fee - base.safety, 0, 0))
        for entry in entries:
            v = tuple(map(add, entry, extra))
            full = (*v[:-2], mask.bit_count(), *v[-2:])
            candidates.append(full)
        # For each discarded prefix there were width better prefixes in its exact
        # supplier mask. Any common suffix adds the same lexicographic vector and
        # mask-dependent fee. The last kept entry bounds all unseen entries here.
        if mask in truncated:
            unseen_bound = full if unseen_bound is None else min(unseen_bound, full)
    proven = set()
    for full in sorted(candidates):
        if unseen_bound is not None and full > unseen_bound:
            break
        encoded = -full[-1]
        quantities = []
        for radix in reversed(radices):
            encoded, n = divmod(encoded, radix)
            quantities.append(n)
        c = search.score(tuple(reversed(quantities)))
        if search.uncertain:
            return False
        if not c.evaluation.result.feasible:
            continue
        prefix = c.key[:-len(radices)] if radices else c.key
        metric_scales = (*scales[:-2], 1, scales[-2])
        if tuple(x * s for x, s in zip(prefix, metric_scales, strict=True)) != full[:-1]:
            raise VerificationError("Component frontier failed exact full-basket objective replay")
        if c.identity not in proven:
            proven.add(c.identity)
            search.rank_times.append(monotonic() - search.started)
            search.proof_method = "component_frontier"
        if len(proven) == 4:
            return True
    if unseen_bound is None:
        # Includes exact exhaustion when no complete basket met the hard constraints.
        search.proof_method = "component_frontier"
        return True
    return False
