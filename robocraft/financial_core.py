"""Primary exact pricing, daily FEFO and chronological cash ledger."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction

from .basket import BasketCase, Calculation, CashPoint, Invoice, StockDay
from .contracts import CashEvent, Inbound, Installment, Item, Lot, Scenario, Target, Terms, fils


def _round_fils(value: Fraction, terms: Terms) -> int:
    quantum = fils(terms.rounding_quantum)
    units, tail = divmod(value, quantum)
    double = tail * 2
    up = double > quantum or (double == quantum and (terms.rounding_mode == "HALF_UP" or units % 2))
    return (units + int(bool(up))) * quantum


def _merchandise(discounted, basis, rate, terms):
    if basis == "INCLUSIVE":
        gross = _round_fils(discounted, terms)
        net = _round_fils(discounted / (1 + rate), terms)
        return net, gross - net
    net = _round_fils(discounted, terms)
    return net, _round_fils(net * rate, terms)


def _payments(total, schedule, permit_remainder):
    shares = {s.seq: Fraction(total * s.share_num, s.share_den) for s in schedule}
    whole = {seq: int(part) for seq, part in shares.items()}
    left = total - sum(whole.values())
    if left and not permit_remainder:
        raise ValueError("Fractional installment allocation requires confirmed residual-fils terms")
    order = sorted(shares, key=lambda seq: (-(shares[seq] - whole[seq]), seq))
    for seq in order[:left]:
        whole[seq] += 1
    return tuple((s.seq, s.due_at, whole[s.seq]) for s in sorted(schedule, key=lambda s: s.seq))


def _price(case, violations):
    terms = {t.terms_id: t for t in case.of(Terms)}
    groups = defaultdict(list)
    for offer, packs in case.lines:
        if not offer.min_line_packs <= packs <= offer.max_packs:
            violations.add(("PACK_LIMIT", offer.offer_id))
        amount = Fraction(offer.pack_price) * 1000 * packs * (1 - Fraction(offer.discount_rate))
        groups[offer.terms_id].append((amount, offer.tax_basis, Fraction(offer.tax_rate)))
    invoices = []
    for key, lines in sorted(groups.items()):
        t = terms[key]
        if t.rounding_stage == "INVOICE":
            lines = [(sum(line[0] for line in lines), lines[0][1], lines[0][2])]
        components = [_merchandise(amount, basis, rate, t) for amount, basis, rate in lines]
        net = sum(part[0] for part in components)
        tax = sum(part[1] for part in components)
        eligible = net if t.min_basis == "MERCHANDISE_NET" else net + tax
        if eligible < fils(t.min_goods):
            violations.add(("SUPPLIER_MINIMUM", t.supplier_id))
        fee = fils(t.final_order_fee)
        schedule = [s for s in case.of(Installment) if s.terms_id == key]
        payments = _payments(net + tax + fee, schedule, key in case.remainder_terms)
        invoices.append(Invoice(t.supplier_id, key, net, tax, fee, payments))
    if sum(i.total for i in invoices) > fils(case.policy.budget_remaining):
        violations.add(("BUDGET", case.policy.policy_id))
    return tuple(invoices)


@dataclass
class _Batch:
    expiry: date
    arrival: datetime
    lot: str
    kind: str
    ref: str
    free: int
    held: int
    cleared_before: datetime | None = None


def _stock(case, violations):
    batches = defaultdict(list)
    held_lots = defaultdict(list)
    for lot in case.of(Lot):
        if lot.on_hand:
            held = lot.reserved + lot.quarantined + lot.damaged
            if held:
                held_lots[lot.sku_id].append(lot)
            batches[lot.sku_id].append(_Batch(lot.last_usable_date, lot.available_from, lot.lot_id,
                                              "lot", lot.lot_id, lot.on_hand - held, held, lot.cleared_before))
    for inbound in case.of(Inbound):
        remaining = inbound.ordered_units - inbound.received_units - inbound.cancelled_units
        if inbound.status == "CONFIRMED" and remaining:
            batches[inbound.sku_id].append(_Batch(inbound.last_usable_date, inbound.arrival_at,
                inbound.lot_ref, "inbound", inbound.inbound_line_id, remaining, 0))
    for offer, packs in case.lines:
        batches[offer.sku_id].append(_Batch(offer.last_usable_date, offer.arrival_at, offer.offer_id,
            "offer", offer.offer_id, packs * offer.units_per_pack, 0))
    targets = case.of(Target)
    demand = {(s.sku_id, s.demand_date): s.expected_units for s in case.of(Scenario)
              if s.scenario_id == case.scenario_id}
    target_map = {(t.sku_id, t.due_date, t.target_kind): t for t in targets}
    capacity = {i.sku_id: i.capacity_units for i in case.of(Item)}
    output = []
    future_capacity = []
    for sku in sorted({t.sku_id for t in targets}):
        lots = sorted(batches[sku], key=lambda b: (b.expiry, b.arrival, b.lot, b.kind, b.ref))
        physical = 0
        for day, draw in case.draws:
            service = target_map.get((sku, day, "SERVICE"))
            end_stock = target_map.get((sku, day, "END_STOCK"))
            requested = demand[sku, day] if case.scenario_id is not None else (service.target_units if service else 0)
            short = requested
            expired = closing = expired_balance = 0
            movements = defaultdict(int)
            issued = []
            for batch in lots:
                arrival_day = batch.arrival.astimezone(case.zone).date()
                if arrival_day > day:
                    continue
                quantity = batch.free + batch.held
                if arrival_day == day:
                    movements[batch.arrival] += quantity
                elif day == case.draws[0][0]:
                    physical += quantity
                if batch.cleared_before:
                    cleared_day = batch.cleared_before.astimezone(case.zone).date()
                    if cleared_day == day:
                        movements[batch.cleared_before] -= quantity
                    if cleared_day <= day:
                        continue
                if batch.expiry < day:
                    retained = batch.free + batch.held
                    expired_balance += retained
                    continue
                if batch.arrival <= draw:
                    used = min(short, batch.free)
                    if used:
                        issued.append((batch.kind, batch.ref, used))
                        short -= used
                        batch.free -= used
                if batch.expiry == day:
                    expired += batch.free + batch.held
                    expired_balance += batch.free + batch.held
                else:
                    closing += batch.free
            movements[draw] += 0
            peak = physical
            for instant, movement in sorted(movements.items()):
                physical += movement
                peak = max(peak, physical)
                if instant == draw:
                    physical -= requested - short
            if peak > capacity[sku]:
                violations.add(("CAPACITY", f"{sku}@{day}"))
            service_floor = service.hard_min_units if service else 0
            if case.scenario_id is not None:
                service_floor = min(service_floor, requested)
            stock_floor = end_stock.hard_min_units if end_stock else 0
            for target, actual, floor in ((service, requested - short, service_floor), (end_stock, closing, stock_floor)):
                if target and actual < floor:
                    violations.add(("TARGET_FLOOR", target.target_id))
            held_today = [r for r in held_lots[sku] if r.last_usable_date > day]
            output.append(StockDay(sku, day, requested, tuple(issued), short, expired, peak, closing,
                                   expired_balance, physical, sum(r.reserved for r in held_today),
                                   sum(r.damaged for r in held_today), sum(r.quarantined for r in held_today),
                                   service_floor, stock_floor))
        later = sorted({b.arrival for b in lots if b.arrival.astimezone(case.zone).date() > case.policy.horizon_end})
        for at in later:
            day = at.astimezone(case.zone).date()
            incoming = sum(b.free + b.held for b in lots if b.arrival == at)
            upper = sum(b.free + b.held for b in lots if b.arrival <= at and (not b.cleared_before or b.cleared_before > at))
            future_capacity.append((sku, at, incoming, upper))
            if upper > capacity[sku]:
                already_expired = sum(b.free + b.held for b in lots if b.expiry <= case.policy.horizon_end
                                      and (not b.cleared_before or b.cleared_before > at))
                code = "CAPACITY" if incoming + already_expired > capacity[sku] else "CAPACITY_UNCONFIRMED"
                violations.add((code, f"{sku}@{at.isoformat()}"))
    return tuple(output), tuple(future_capacity)


def _cash(case, invoices, violations):
    # At one instant all confirmed receipts are available and the new reserve is effective.
    receipts, debts, installments = (defaultdict(int) for _ in range(3))
    reserves = {}
    for event in case.of(CashEvent):
        if event.included_in_opening_cash is True:
            continue
        amount = fils(event.amount)
        if event.event_type == "RESERVE_SET":
            reserves[event.event_at] = amount
        elif event.event_type == "EXISTING_PAYABLE":
            debts[event.event_at] += amount
        else:
            receipts[event.event_at] += amount
    for invoice in invoices:
        for _, due, amount in invoice.payments:
            installments[due] += amount
    times = {case.policy.as_of} | receipts.keys() | debts.keys() | installments.keys() | reserves.keys()
    balance = fils(case.policy.opening_cash)
    reserve = fils(case.policy.reserve_cash)
    points = []
    for at in sorted(times):
        balance += receipts[at] - debts[at] - installments[at]
        reserve = reserves.get(at, reserve)
        points.append(CashPoint(at, receipts[at], debts[at], installments[at], balance, reserve))
        if balance < reserve:
            violations.add(("LIQUIDITY", at.isoformat()))
    return tuple(points)


def calculate(case: BasketCase, stock_replay=_stock) -> Calculation:
    violations = set()
    invoices = _price(case, violations)
    stock, future_capacity = stock_replay(case, violations)
    cash = _cash(case, invoices, violations)
    return Calculation(invoices, stock, cash, tuple(sorted(violations)), future_capacity)
