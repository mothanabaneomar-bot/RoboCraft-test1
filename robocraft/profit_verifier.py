"""Independent monetary reconciliation against the verified quantity ledger and invoices."""

from collections import Counter
from fractions import Fraction as F
from math import floor

from .contracts import Inbound, Item, Lot, Terms


def verify_profit(evaluation, policy, claimed):
    case, result = evaluation.case, evaluation.result
    sold = Counter()
    demand_served = Counter()
    for d in result.stock:
        for kind, key, n in d.issued:
            sold[d.sku, kind, key] += n
            demand_served[d.sku] += n
    scope = {d.sku for d in result.stock}
    holdings = []
    horizon = case.policy.horizon_end
    for item in case.of(Lot):
        if item.sku_id in scope and item.on_hand:
            holdings.append(
                (
                    (item.sku_id, "lot", item.lot_id),
                    item.on_hand,
                    F(item.unit_book_cost) * 1000,
                    item.last_usable_date,
                )
            )
    for item in case.of(Inbound):
        qty = item.ordered_units - (item.cancelled_units + item.received_units)
        if (
            qty
            and item.sku_id in scope
            and item.status == "CONFIRMED"
            and item.arrival_at.astimezone(case.zone).date() <= horizon
        ):
            holdings.append(
                (
                    (item.sku_id, "inbound", item.inbound_line_id),
                    qty,
                    F(item.unit_book_cost) * 1000,
                    item.last_usable_date,
                )
            )
    contracts = {t.terms_id: t for t in case.of(Terms)}
    for invoice in result.invoices:
        lines = [(o, n) for o, n in case.lines if o.terms_id == invoice.terms]
        weights = {o.offer_id: F(o.pack_price) * (1 - F(o.discount_rate)) * n for o, n in lines}
        basis = invoice.net if policy.recoverable_input_tax else invoice.total - invoice.fee
        allocated = 0
        t = contracts[invoice.terms]

        def rnd(jod):
            step = F(t.rounding_quantum)
            ticks = jod / step
            units = round(ticks) if t.rounding_mode == "HALF_EVEN" else floor(ticks + F(1, 2))
            return units * step * 1000

        for o, n in lines:
            quoted = weights[o.offer_id]
            if t.rounding_stage == "INVOICE":
                cost = (F(basis) / sum(weights.values()) * quoted) if quoted else F(0)
            elif o.tax_basis == "INCLUSIVE":
                cost = rnd(quoted / (1 + F(o.tax_rate))) if policy.recoverable_input_tax else rnd(quoted)
            else:
                cost = rnd(quoted)
                if not policy.recoverable_input_tax:
                    cost += rnd(cost * F(o.tax_rate) / 1000)
            allocated += cost
            if o.arrival_at.astimezone(case.zone).date() <= horizon:
                units = n * o.units_per_pack
                holdings.append(
                    ((o.sku_id, "offer", o.offer_id), units, cost / units, o.last_usable_date)
                )
        if allocated != basis:
            return False
    total = sum(n * c for _, n, c, _ in holdings)
    sold_value = sum(sold[key] * c for key, _, c, _ in holdings)
    remaining = sum((n - sold[key]) * c for key, n, c, last in holdings if last > horizon)
    preperiod = sum(n * c for _, n, c, last in holdings if last < case.draws[0][0])
    writeoff = total - remaining - sold_value - preperiod
    expected = {key: (n - sold[key], c, last) for key, n, c, last in holdings
                if last > horizon and n > sold[key]}
    order = [(e.sku, e.last_usable, e.arrival, e.lot, e.kind, e.ref) for e in claimed.exposures]
    if order != sorted(order):
        return False
    entries = {(e.sku, e.kind, e.ref): e for e in claimed.exposures}
    if entries.keys() != expected.keys() or len(entries) != len(claimed.exposures):
        return False
    origins = {(r.sku_id, "lot", r.lot_id): (r.available_from, r.lot_id, r.reserved, r.damaged, r.quarantined)
               for r in case.of(Lot)}
    origins.update({(r.sku_id, "inbound", r.inbound_line_id): (r.arrival_at, r.lot_ref, 0, 0, 0)
                    for r in case.of(Inbound)})
    origins.update({(o.sku_id, "offer", o.offer_id): (o.arrival_at, o.offer_id, 0, 0, 0)
                    for o, _ in case.lines})
    for key, e in entries.items():
        if (e.units, e.unit_book_fils, e.last_usable) != expected[key] or e.usable < 0:
            return False
        if (e.arrival, e.lot, e.reserved, e.damaged, e.quarantined) != origins[key]:
            return False
    within = [r for r in case.of(Lot) if r.sku_id in scope and r.on_hand and
              case.draws[0][0] <= r.last_usable_date <= horizon]
    for field, amount in (("reserved", claimed.expired_reserved_book), ("damaged", claimed.expired_damaged_book),
                          ("quarantined", claimed.expired_quarantined_book)):
        if sum(getattr(r, field) * F(r.unit_book_cost) * 1000 for r in within) != amount:
            return False
    if claimed.opening_expired_book != preperiod:
        return False
    items = [i for i in case.of(Item) if i.sku_id in scope]
    sales = sum(F(i.net_sale_unit) * 1000 * demand_served[i.sku_id] for i in items)
    expenses = sum(F(i.variable_sale_unit) * 1000 * demand_served[i.sku_id] for i in items)
    fees = sum(F(contracts[i.terms].final_order_fee) * 1000 for i in result.invoices)
    return (sales, expenses, sold_value, writeoff, fees, remaining) == (
        claimed.revenue,
        claimed.variable,
        claimed.sold_cost,
        claimed.expiry_loss,
        claimed.order_fees,
        claimed.closing_book_value,
    ) and claimed.contribution == sales - expenses - fees - total + remaining + preperiod
