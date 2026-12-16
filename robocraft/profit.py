"""Accrual contribution for a verified FEFO scenario, in exact (possibly fractional) fils."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction

from .basket import VerificationError, evaluate_basket
from .contracts import Inbound, Item, Lot, Terms
from .financial_core import _merchandise


@dataclass(frozen=True)
class CostPolicy:
    """Confirmation of proportional invoice allocation, expensed fees and zero expiry recovery."""

    tenant_id: str
    confirmation_ref: str
    recoverable_input_tax: bool

    def validate(self, tenant):
        if (
            self.tenant_id != tenant
            or not self.confirmation_ref.strip()
            or type(self.recoverable_input_tax) is not bool
        ):
            raise ValueError("An applicable confirmed cost policy is required")


@dataclass(frozen=True, order=True)
class InventoryExposure:
    sku: str
    last_usable: date
    arrival: datetime
    lot: str
    kind: str
    ref: str
    usable: int
    reserved: int
    damaged: int
    quarantined: int
    unit_book_fils: Fraction

    @property
    def units(self):
        return self.usable + self.reserved + self.damaged + self.quarantined


@dataclass(frozen=True)
class Profit:
    revenue: Fraction
    variable: Fraction
    sold_cost: Fraction
    expiry_loss: Fraction
    order_fees: int
    closing_book_value: Fraction
    opening_expired_book: Fraction
    expired_reserved_book: Fraction
    expired_damaged_book: Fraction
    expired_quarantined_book: Fraction
    exposures: tuple[InventoryExposure, ...]

    @property
    def phase2c_contribution(self):
        """Historical comparison including the pre-cutoff charge made by Phase 2C."""
        return self.contribution - self.opening_expired_book

    @property
    def contribution(self):
        return self.revenue - self.variable - self.sold_cost - self.expiry_loss - self.order_fees


def _purchase_costs(evaluation, policy):
    case = evaluation.case
    terms = {t.terms_id: t for t in case.of(Terms)}
    costs = {}
    for invoice in evaluation.result.invoices:
        t = terms[invoice.terms]
        group = [
            (o, n, Fraction(o.pack_price) * n * (1 - Fraction(o.discount_rate)) * 1000)
            for o, n in case.lines
            if o.terms_id == invoice.terms
        ]
        weight = sum(a for _, _, a in group)
        for o, n, a in group:
            if t.rounding_stage == "LINE":
                net, tax = _merchandise(a, o.tax_basis, Fraction(o.tax_rate), t)
                amount = net if policy.recoverable_input_tax else net + tax
            else:
                goods = invoice.net if policy.recoverable_input_tax else invoice.net + invoice.tax
                amount = goods * a / weight if weight else 0
            costs[o.offer_id] = Fraction(amount, n * o.units_per_pack)
    return costs


def _calculate_profit(evaluation, policy):
    case = evaluation.case
    items = {i.sku_id: i for i in case.of(Item)}
    scope = {day.sku for day in evaluation.result.stock}
    # Physical quantities include held units, which can expire without ever being dispensed.
    ledger = {}
    attributes = {}
    for lot in case.of(Lot):
        if lot.sku_id in scope and lot.on_hand:
            attributes[lot.sku_id, "lot", lot.lot_id] = (
                lot.available_from, lot.lot_id, lot.reserved, lot.damaged, lot.quarantined)
            ledger[lot.sku_id, "lot", lot.lot_id] = (
                lot.on_hand,
                lot.last_usable_date,
                Fraction(lot.unit_book_cost) * 1000,
            )
    for r in case.of(Inbound):
        n = r.ordered_units - r.received_units - r.cancelled_units
        if (
            r.sku_id in scope
            and r.status == "CONFIRMED"
            and n
            and r.arrival_at.astimezone(case.zone).date() <= case.policy.horizon_end
        ):
            attributes[r.sku_id, "inbound", r.inbound_line_id] = (r.arrival_at, r.lot_ref, 0, 0, 0)
            ledger[r.sku_id, "inbound", r.inbound_line_id] = (
                n,
                r.last_usable_date,
                Fraction(r.unit_book_cost) * 1000,
            )
    costs = _purchase_costs(evaluation, policy)
    for o, n in case.lines:
        if o.arrival_at.astimezone(case.zone).date() <= case.policy.horizon_end:
            attributes[o.sku_id, "offer", o.offer_id] = (o.arrival_at, o.offer_id, 0, 0, 0)
            ledger[o.sku_id, "offer", o.offer_id] = (
                o.units_per_pack * n,
                o.last_usable_date,
                costs[o.offer_id],
            )
    sold = defaultdict(int)
    served_units = defaultdict(int)
    cogs = expiry = closing = Fraction(0)
    for day in evaluation.result.stock:
        served_units[day.sku] += day.demand - day.shortage
        for kind, ref, n in day.issued:
            key = day.sku, kind, ref
            sold[key] += n
            cogs += n * ledger[key][2]
    opening_expired = reserved_loss = damaged_loss = quarantined_loss = Fraction(0)
    exposures = []
    for key, (received, last, unit_cost) in ledger.items():
        balance = (received - sold[key]) * unit_cost
        if last < case.draws[0][0]:
            opening_expired += balance
        elif last <= case.policy.horizon_end:
            expiry += balance
            _, _, reserved, damaged, quarantined = attributes[key]
            reserved_loss += reserved * unit_cost
            damaged_loss += damaged * unit_cost
            quarantined_loss += quarantined * unit_cost
        else:
            closing += balance
            count = received - sold[key]
            if count:
                at, lot, reserved, damaged, quarantined = attributes[key]
                sku, kind, ref = key
                exposures.append(InventoryExposure(sku, last, at, lot, kind, ref,
                    count - reserved - damaged - quarantined, reserved, damaged, quarantined, unit_cost))
    revenue = sum((n * Fraction(items[sku].net_sale_unit) * 1000 for sku, n in served_units.items()), Fraction(0))
    variable = sum((n * Fraction(items[sku].variable_sale_unit) * 1000 for sku, n in served_units.items()), Fraction(0))
    return Profit(
        revenue, variable, cogs, expiry, sum(i.fee for i in evaluation.result.invoices), closing,
        opening_expired, reserved_loss, damaged_loss, quarantined_loss, tuple(sorted(exposures))
    )


def _verified_profit(evaluation, policy):
    from .profit_verifier import verify_profit

    result = _calculate_profit(evaluation, policy)
    if not verify_profit(evaluation, policy, result):
        raise VerificationError("Independent profit reconciliation failed")
    return result


def evaluate_profit(
    report, packs, *, policy: CostPolicy, scenario_id: str, draw_at, largest_remainder_terms=frozenset()
):
    policy.validate(report.tenant_id)
    report.financial_inputs("scenario_profit")
    if not scenario_id:
        raise ValueError("Profit requires an explicit sales scenario")
    evaluation = evaluate_basket(
        report,
        packs,
        scenario_id=scenario_id,
        draw_at=draw_at,
        largest_remainder_terms=largest_remainder_terms,
    )
    return _verified_profit(evaluation, policy)
