"""Phase-one input contracts. All quantities use the named SKU's base unit."""

from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import Literal


class Objective(StrEnum):
    SAFETY = "SAFETY"
    PROFIT = "PROFIT"
    AVAILABILITY = "AVAILABILITY"


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceRow:
    tenant_id: str
    source_ref: str
    effective_at: datetime | None
    known_at: datetime | None


@dataclass(frozen=True, slots=True)
class Policy(SourceRow):
    policy_id: str
    currency: str
    as_of: datetime
    horizon_end: date
    basis: Literal["FORECAST", "TARGET", "SCENARIO"]
    opening_cash: Decimal
    reserve_cash: Decimal
    budget_remaining: Decimal
    priority_1: Objective
    priority_2: Objective
    priority_3: Objective
    inventory_complete: bool
    inbound_complete: bool
    obligations_complete: bool


@dataclass(frozen=True, slots=True)
class Item(SourceRow):
    sku_id: str
    base_unit: str
    capacity_units: int
    service_tier: int
    net_sale_unit: Decimal | None
    variable_sale_unit: Decimal | None
    currency: str


@dataclass(frozen=True, slots=True)
class Target(SourceRow):
    target_id: str
    sku_id: str
    due_date: date
    target_kind: Literal["SERVICE", "END_STOCK"]
    target_units: int
    hard_min_units: int


@dataclass(frozen=True, slots=True)
class Lot(SourceRow):
    lot_id: str
    sku_id: str
    available_from: datetime
    last_usable_date: date | None
    on_hand: int
    reserved: int
    quarantined: int
    damaged: int
    unit_book_cost: Decimal | None
    currency: str
    cleared_before: datetime | None = None
    clearance_ref: str | None = None


@dataclass(frozen=True, slots=True)
class Inbound(SourceRow):
    inbound_line_id: str
    sku_id: str
    lot_ref: str
    status: Literal["CONFIRMED", "PENDING", "CANCELLED"]
    ordered_units: int
    received_units: int
    cancelled_units: int
    arrival_at: datetime
    last_usable_date: date | None
    unit_book_cost: Decimal | None
    currency: str
    business_line_ref: str | None = None


@dataclass(frozen=True, slots=True)
class Terms(SourceRow):
    terms_id: str
    supplier_id: str
    currency: str
    min_goods: Decimal
    min_basis: Literal["MERCHANDISE_NET", "MERCHANDISE_GROSS"]
    final_order_fee: Decimal
    price_scale: int
    rounding_quantum: Decimal
    rounding_mode: Literal["HALF_UP", "HALF_EVEN"]
    rounding_stage: Literal["LINE", "INVOICE"]
    min_remaining_days: int
    reference_invoice: str


@dataclass(frozen=True, slots=True)
class Offer(SourceRow):
    offer_id: str
    terms_id: str
    sku_id: str
    units_per_pack: int
    max_packs: int
    min_line_packs: int
    pack_price: Decimal
    discount_rate: Decimal
    tax_rate: Decimal
    tax_basis: Literal["INCLUSIVE", "EXCLUSIVE"]
    arrival_at: datetime
    last_usable_date: date
    quote_valid_until: datetime
    business_line_ref: str | None = None


@dataclass(frozen=True, slots=True)
class Installment(SourceRow):
    terms_id: str
    seq: int
    due_at: datetime
    share_num: int
    share_den: int


@dataclass(frozen=True, slots=True)
class CashEvent(SourceRow):
    event_id: str
    commitment_ref: str
    event_type: Literal["EXISTING_PAYABLE", "CONFIRMED_RECEIPT", "RESERVE_SET"]
    event_at: datetime
    amount: Decimal
    currency: str
    installment_ref: str | None = None
    included_in_opening_cash: bool | None = None


@dataclass(frozen=True, slots=True)
class Sale(SourceRow):
    sku_id: str
    sales_date: date
    units_sold: int
    availability_state: Literal["AVAILABLE", "STOCKOUT", "CLOSED", "UNKNOWN"]
    day_complete: bool | None = None


@dataclass(frozen=True, slots=True)
class Return(SourceRow):
    movement_id: str
    sale_or_order_ref: str
    sku_id: str
    lot_id: str
    return_type: Literal["CUSTOMER", "SUPPLIER"]
    event_at: datetime
    units: int
    stock_disposition: Literal["QUARANTINE", "REMOVED"]
    credit_ref: str | None


@dataclass(frozen=True, slots=True)
class ReturnEvidence(SourceRow):
    movement_id: str
    original_line_ref: str
    original_at: datetime
    original_units: int
    return_type: Literal["CUSTOMER", "SUPPLIER"]
    sku_id: str
    lot_id: str
    posting_ref: str
    stock_snapshot_ref: str
    posting_at: datetime
    posted_units: int
    stock_disposition: Literal["QUARANTINE", "REMOVED"]
    quarantine_exit_ref: str | None = None
    quarantine_exit_at: datetime | None = None
    quarantine_exit_units: int | None = None


@dataclass(frozen=True, slots=True)
class Scenario(SourceRow):
    scenario_id: str
    sku_id: str
    demand_date: date
    expected_units: int
    confidence_label: Literal["LOW", "MEDIUM", "HIGH"] | None


# Logical keys are scoped to the requesting pharmacy. Input order is immaterial.
TABLES: dict[str, tuple[type[SourceRow], tuple[str, ...]]] = {
    "policy": (Policy, ("policy_id",)),
    "items": (Item, ("sku_id",)),
    "targets": (Target, ("target_id",)),
    "lots": (Lot, ("sku_id", "lot_id")),
    "inbound": (Inbound, ("inbound_line_id",)),
    "supplier_terms": (Terms, ("terms_id",)),
    "offers": (Offer, ("offer_id",)),
    "installments": (Installment, ("terms_id", "seq")),
    "cash_events": (CashEvent, ("event_type", "commitment_ref", "installment_ref")),
    "sales": (Sale, ("sku_id", "sales_date")),
    "returns": (Return, ("movement_id",)),
    "return_evidence": (ReturnEvidence, ("movement_id",)),
    "scenarios": (Scenario, ("scenario_id", "sku_id", "demand_date")),
}

FINANCIAL_TABLES = {
    "liquidity": frozenset({"policy", "cash_events"}),
    "target_planning": frozenset({
        "policy", "cash_events", "items", "lots", "targets", "inbound",
        "supplier_terms", "offers", "installments",
    }),
}
FINANCIAL_TABLES["scenario_profit"] = FINANCIAL_TABLES["target_planning"] | {"scenarios"}
FINANCIAL_TABLES["scenario_inventory"] = FINANCIAL_TABLES["scenario_profit"]


def columns(table: str) -> tuple[str, ...]:
    return tuple(f.name for f in fields(TABLES[table][0]))


def fils(amount: Decimal) -> int:
    """Convert a final JOD amount exactly; rounding belongs to supplier policy."""
    if not amount.is_finite():
        raise ValueError("non-finite money")
    numerator, denominator = amount.as_integer_ratio()
    whole, remainder = divmod(numerator * 1000, denominator)
    if remainder:
        raise ValueError("fractional fils")
    return whole


@dataclass(frozen=True, slots=True)
class Origin:
    filename: str
    digest: str
    table: str
    row: int

    @property
    def ref(self) -> str:
        return f"{self.digest}/{self.table}/{self.row}"


@dataclass(frozen=True, slots=True)
class Record:
    origin: Origin
    value: SourceRow
    raw: tuple[tuple[str, str], ...]


class Severity(StrEnum):
    ERROR = "ERROR"
    REVIEW = "REVIEW"
    INFO = "INFO"


@dataclass(frozen=True, slots=True)
class Issue:
    code: str
    severity: Severity
    field: str
    message: str
    origins: tuple[Origin, ...]
    values: tuple[str, ...] = ()
    effective_times: tuple[datetime | None, ...] = ()

    def identity(self, tenant_id: str, as_of: datetime) -> str:
        parts = (
            tenant_id,
            as_of.astimezone(timezone.utc).isoformat(),
            self.code,
            self.field,
            tuple(sorted(o.ref for o in self.origins)),
            self.message,
        )
        return sha256(repr(parts).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class ReviewDecision:
    tenant_id: str
    issue_id: str
    action: Literal["CONFIRM_ANOMALY", "SELECT_SOURCE"]
    actor_ref: str
    decided_at: datetime
    reason: str
    selected_ref: str | None = None
    inherited_from_issue_id: str | None = None


@dataclass(frozen=True, slots=True)
class Readiness:
    capability: str
    state: Literal["READY", "LIMITED", "BLOCKED"]
    limitations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ImportReport:
    tenant_id: str
    as_of: datetime
    originals: tuple[Record, ...]
    accepted: tuple[Record, ...]
    issues: tuple[Issue, ...]
    applied_reviews: tuple[ReviewDecision, ...]
    readiness: tuple[Readiness, ...]
    business_tz: tzinfo | None = None

    sales_max_age: timedelta | None = None

    def financial_inputs(self, capability: Literal["liquidity", "target_planning", "scenario_inventory", "scenario_profit"]) -> tuple[SourceRow, ...]:
        """Return the validated calculation inputs for a READY capability."""
        tables = FINANCIAL_TABLES[capability]
        status = next(entry for entry in self.readiness if entry.capability == capability)
        if status.state != "READY":
            raise ValueError(f"{capability} is {status.state}: {', '.join(status.limitations)}")
        values = (r.value for r in self.accepted if r.origin.table in tables)
        if capability == "scenario_profit":
            values = (
                value for value in values
                if not (isinstance(value, Lot) and not value.on_hand)
                and not (isinstance(value, Inbound) and (
                    value.status != "CONFIRMED" or value.ordered_units == value.received_units + value.cancelled_units
                ))
            )
        return tuple(values)

    def forecast_observations(self) -> tuple[Sale, ...]:
        """Only final available days from a usable sales snapshot."""
        if next(entry for entry in self.readiness if entry.capability == "forecast").state == "BLOCKED":
            return ()
        return tuple(r.value for r in self.accepted if
                     isinstance(r.value, Sale) and r.value.availability_state == "AVAILABLE")

    @property
    def has_blockers(self) -> bool:
        return any(i.severity != Severity.INFO for i in self.issues)

    def to_dict(self) -> dict:
        """JSON-ready review summary. Full raw rows stay in the caller's snapshot."""
        sources = {r.origin.ref: r.value for r in self.originals}
        issues = []
        for issue in self.issues:
            evidence = []
            for index, origin in enumerate(issue.origins):
                source = sources.get(origin.ref)
                detail = {**asdict(origin), "ref": origin.ref}
                if source:
                    detail["source_ref"] = source.source_ref
                    for field in ("effective_at", "known_at"):
                        stamp = getattr(source, field)
                        detail[field] = stamp.isoformat() if stamp else None
                if index < len(issue.values):
                    detail["value"] = issue.values[index]
                evidence.append(detail)
            issues.append(
                {
                    "id": issue.identity(self.tenant_id, self.as_of),
                    "code": issue.code,
                    "severity": issue.severity.value,
                    "field": issue.field,
                    "message": issue.message,
                    "evidence": evidence,
                }
            )
        return {
            "schema_version": 1,
            "tenant_id": self.tenant_id,
            "as_of": self.as_of.isoformat(),
            "business_timezone": str(self.business_tz) if self.business_tz is not None else None,
            "parsed_rows": len(self.originals),
            "accepted_rows": len(self.accepted),
            "has_blocking_issues": self.has_blockers,
            "issues": issues,
            "readiness": [asdict(entry) for entry in self.readiness],
            "applied_reviews": [
                {**asdict(d), "decided_at": d.decided_at.isoformat()} for d in self.applied_reviews
            ],
        }
