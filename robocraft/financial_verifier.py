"""Reference replay from the frozen input rows. No primary engine functions are called."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction
from math import floor

from .basket import BasketCase, Calculation, CashPoint, Invoice, StockDay
from .contracts import CashEvent, Inbound, Installment, Item, Lot, Scenario, Target, Terms


def _money(value):
    exact = Fraction(value) * 1000
    if exact.denominator != 1:
        raise ValueError("Non-integral money at verification boundary")
    return exact.numerator


def _audit_invoice(case, terms, lines, violations):
    step = _money(terms.rounding_quantum)

    def rounded(amount_jod):
        ticks = amount_jod * 1000 / step
        units = round(ticks) if terms.rounding_mode == "HALF_EVEN" else floor(ticks + Fraction(1, 2))
        return units * step

    groups = [lines] if terms.rounding_stage == "INVOICE" else [[line] for line in lines]
    net = gross = 0
    for group in groups:
        quoted = sum(n * Fraction(o.pack_price) - n * Fraction(o.pack_price) * Fraction(o.discount_rate)
                     for o, n in group)
        offer = group[0][0]
        rate = Fraction(offer.tax_rate)
        if offer.tax_basis == "INCLUSIVE":
            gross += rounded(quoted)
            net += rounded(quoted / (1 + rate))
        else:
            base = rounded(quoted)
            net += base
            gross += base + rounded(Fraction(base, 1000) * rate)
    if (gross if terms.min_basis == "MERCHANDISE_GROSS" else net) < _money(terms.min_goods):
        violations.add(("SUPPLIER_MINIMUM", terms.supplier_id))
    fee = _money(terms.final_order_fee)
    total = gross + fee
    schedule = sorted((s for s in case.of(Installment) if s.terms_id == terms.terms_id), key=lambda s: s.seq)
    fractions = {s.seq: Fraction(s.share_num, s.share_den) * total for s in schedule}
    residual = total - sum(floor(f) for f in fractions.values())
    if residual and terms.terms_id not in case.remainder_terms:
        raise ValueError("Unconfirmed payment allocation")
    # Rank each fractional claim against its peers; sequence resolves equal remainders.
    payments = []
    for s in schedule:
        rem = fractions[s.seq] % 1
        rank = sum((v % 1 > rem or (v % 1 == rem and seq < s.seq)) for seq, v in fractions.items())
        payments.append((s.seq, s.due_at, floor(fractions[s.seq]) + int(rank < residual)))
    return Invoice(terms.supplier_id, terms.terms_id, net, gross - net, fee, tuple(payments))


@dataclass(frozen=True, order=True)
class _Receipt:
    last_day: date
    at: datetime
    lot: str
    source: str
    ref: str
    physical: int
    usable: int
    cleared_before: datetime | None = None


def _stock_replay(case, violations):
    rows = []
    bounds = []
    requirements = case.of(Target)
    for sku in sorted({t.sku_id for t in requirements}):
        receipts = []
        for lot in case.of(Lot):
            if lot.sku_id == sku and lot.on_hand:
                free = lot.on_hand - sum((lot.reserved, lot.damaged, lot.quarantined))
                receipts.append(_Receipt(lot.last_usable_date, lot.available_from, lot.lot_id, "lot",
                                         lot.lot_id, lot.on_hand, free, lot.cleared_before))
        for source in case.of(Inbound):
            count = source.ordered_units - (source.cancelled_units + source.received_units)
            if source.sku_id == sku and source.status == "CONFIRMED" and count > 0:
                receipts.append(_Receipt(source.last_usable_date, source.arrival_at, source.lot_ref, "inbound",
                                         source.inbound_line_id, count, count))
        for offer, packs in case.lines:
            if offer.sku_id == sku:
                count = packs * offer.units_per_pack
                receipts.append(_Receipt(offer.last_usable_date, offer.arrival_at, offer.offer_id, "offer",
                                         offer.offer_id, count, count))
        capacity = next(item.capacity_units for item in case.of(Item) if item.sku_id == sku)
        opening_holds = {r.lot_id:r for r in case.of(Lot) if r.sku_id == sku}
        consumed = defaultdict(int)
        dated_targets = [t for t in requirements if t.sku_id == sku]
        scenarios = {s.demand_date: s.expected_units for s in case.of(Scenario)
                     if s.sku_id == sku and s.scenario_id == case.scenario_id}
        for day, stamp in case.draws:
            targets = [t for t in dated_targets if t.due_date == day]
            demand = (scenarios[day] if case.scenario_id is not None else
                      sum(t.target_units for t in targets if t.target_kind == "SERVICE"))
            available_today = [r for r in receipts if r.at.astimezone(case.zone).date() <= day <= r.last_day]
            eligible = sorted(r for r in available_today if r.at <= stamp)
            arrived = [r for r in receipts if r.at.astimezone(case.zone).date() <= day]
            present = [r for r in arrived if r.cleared_before is None or
                       day < r.cleared_before.astimezone(case.zone).date()]
            prior = consumed.copy()
            # FEFO allocation is the overlap of demand [0,demand) with successive free-stock intervals.
            prefix = 0
            issues = []
            for r in eligible:
                free = r.usable - consumed[r]
                take = min(demand, prefix + free) - min(demand, prefix)
                if take > 0:
                    issues.append((r.source, r.ref, take))
                    consumed[r] += take
                prefix += free
            served = min(prefix, demand)
            physical = sum(r.physical - consumed[r] for r in present)
            expired_balance = sum(r.physical - consumed[r] for r in present if r.last_day <= day)
            # Occupancy can increase only at receipt instants. Snapshot the opening
            # level and each such instant before a coincident demand draw.
            peak = sum(r.physical - prior[r] for r in arrived if r.at.astimezone(case.zone).date() < day
                       and (r.cleared_before is None or r.cleared_before.astimezone(case.zone).date() >= day))
            for at in {r.at for r in arrived if r.at.astimezone(case.zone).date() == day}:
                issues_by_then = consumed if stamp < at else prior
                peak = max(peak, sum(r.physical - issues_by_then[r] for r in arrived if
                           r.at <= at and (r.cleared_before is None or at < r.cleared_before)))
            closing = sum(r.usable - consumed[r] for r in available_today if r.last_day > day)
            expired = sum(r.physical - consumed[r] for r in present if r.last_day == day)
            if peak > capacity:
                violations.add(("CAPACITY", f"{sku}@{day}"))
            required_service = required_stock = 0
            for t in targets:
                floor = t.hard_min_units
                if t.target_kind == "SERVICE":
                    if case.scenario_id is not None and demand < floor:
                        floor = demand
                    required_service = floor
                else:
                    required_stock = floor
                if (served if t.target_kind == "SERVICE" else closing) < floor:
                    violations.add(("TARGET_FLOOR", t.target_id))
            held = [opening_holds[r.ref] for r in present if r.source == "lot" and r.last_day > day]
            reserved = sum(r.reserved for r in held)
            damaged = sum(r.damaged for r in held)
            quarantined = sum(r.quarantined for r in held)
            rows.append(StockDay(sku, day, demand, tuple(issues), demand - served, expired, peak, closing,
                                 expired_balance, physical, reserved, damaged, quarantined, required_service, required_stock))
        future_receipts = defaultdict(int)
        for receipt in receipts:
            if receipt.at.astimezone(case.zone).date() > case.policy.horizon_end:
                future_receipts[receipt.at] += receipt.physical
        for stamp, arriving in sorted(future_receipts.items()):
            candidates = [r for r in receipts if r.at <= stamp and (r.cleared_before is None or stamp < r.cleared_before)]
            maximum = sum(r.physical for r in candidates) - sum(consumed[r] for r in candidates)
            bounds.append((sku, stamp, arriving, maximum))
            retained_expired = sum(r.physical - consumed[r] for r in candidates
                                   if r.last_day <= case.policy.horizon_end)
            if arriving + retained_expired > capacity:
                violations.add(("CAPACITY", f"{sku}@{stamp.isoformat()}"))
            elif maximum > capacity:
                violations.add(("CAPACITY_UNCONFIRMED", f"{sku}@{stamp.isoformat()}"))
    return tuple(rows), tuple(bounds)


def verify(case: BasketCase, claimed: Calculation, stock_replay=_stock_replay) -> bool:
    violations = set()
    orders = defaultdict(list)
    for offer, packs in case.lines:
        orders[offer.terms_id].append((offer, packs))
        if packs < offer.min_line_packs or packs > offer.max_packs:
            violations.add(("PACK_LIMIT", offer.offer_id))
    invoices = tuple(_audit_invoice(case, t, orders[t.terms_id], violations)
                     for t in sorted(case.of(Terms), key=lambda row: row.terms_id) if t.terms_id in orders)
    if invoices != claimed.invoices:
        return False
    total_due = sum(amount for invoice in invoices for _, _, amount in invoice.payments)
    if claimed.committed_fils != total_due:
        return False
    if total_due > _money(case.policy.budget_remaining):
        violations.add(("BUDGET", case.policy.policy_id))
    events = tuple(e for e in case.of(CashEvent) if e.event_at != case.policy.as_of
                   or e.event_type == "RESERVE_SET" or e.included_in_opening_cash is False)
    dues = [(at, amount) for i in invoices for _, at, amount in i.payments]
    times = {case.policy.as_of} | {e.event_at for e in events} | {at for at, _ in dues}
    points = []
    for at in sorted(times):
        current = [e for e in events if e.event_at == at]
        known = [e for e in events if e.event_at <= at]
        balance = _money(case.policy.opening_cash)
        balance += sum(_money(e.amount) for e in known if e.event_type == "CONFIRMED_RECEIPT")
        balance -= sum(_money(e.amount) for e in known if e.event_type == "EXISTING_PAYABLE")
        balance -= sum(amount for due, amount in dues if due <= at)
        updates = [e for e in known if e.event_type == "RESERVE_SET"]
        reserve = _money(max(updates, key=lambda e: e.event_at).amount if updates else case.policy.reserve_cash)
        points.append(CashPoint(at, sum(_money(e.amount) for e in current if e.event_type == "CONFIRMED_RECEIPT"),
                                sum(_money(e.amount) for e in current if e.event_type == "EXISTING_PAYABLE"),
                                sum(amount for due, amount in dues if due == at), balance, reserve))
        if balance < reserve:
            violations.add(("LIQUIDITY", at.isoformat()))
    stock, bounds = stock_replay(case, violations)
    if any(code != "CAPACITY_UNCONFIRMED" for code, _ in violations):
        status = "INFEASIBLE"
    else:
        status = "INDETERMINATE" if violations else "FEASIBLE"
    return (stock == claimed.stock and tuple(points) == claimed.cash
            and claimed.status == status and claimed.feasible == (status == "FEASIBLE")
            and bounds == claimed.future_capacity and tuple(sorted(violations)) == claimed.violations)
