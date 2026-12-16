"""Validate input snapshots. No forecasts, optimization or financial side effects."""

from collections import defaultdict
from dataclasses import fields, replace
from datetime import timezone
from decimal import Decimal
from fractions import Fraction
from typing import get_args, get_type_hints

from .contracts import (
    TABLES,
    FINANCIAL_TABLES,
    CashEvent,
    ImportReport,
    Inbound,
    Installment,
    Issue,
    Item,
    Lot,
    Offer,
    Policy,
    Readiness,
    Return,
    ReturnEvidence,
    Sale,
    Scenario,
    Severity,
    Target,
    Terms,
    fils,
)

REQUIRED_ANOMALIES = {
    "policy": ("opening_cash", "reserve_cash", "budget_remaining"),
    "cash_events": ("amount",),
    "items": ("capacity_units",),
    "targets": ("target_units",),
    "lots": ("on_hand",),
    "inbound": ("ordered_units",),
    "supplier_terms": ("min_goods", "final_order_fee"),
    "offers": ("pack_price", "units_per_pack", "max_packs"),
    "returns": ("units",),
    "scenarios": ("expected_units",),
}


def _issue(code, field, message, records, severity=Severity.ERROR, values=()):
    return Issue(
        code,
        severity,
        field,
        message,
        tuple(r.origin for r in records),
        tuple(values),
        tuple(r.value.effective_at for r in records),
    )


def _row_errors(rec, cutoff, max_age, business_tz):
    v = rec.value
    errors = []

    def bad(code, field, message):
        errors.append(_issue(code, field, message, (rec,)))

    local_today = cutoff.astimezone(business_tz).date()
    if v.effective_at is None:
        bad("MISSING_TIME", "effective_at", "Source time is unknown; obtain dated evidence.")
    elif v.effective_at > cutoff:
        bad("FUTURE_SOURCE", "effective_at", "Evidence arrived from beyond this cutoff.")
    elif not isinstance(v, Sale) and rec.origin.table in max_age and cutoff - v.effective_at > max_age[rec.origin.table]:
        bad("STALE", "effective_at", "Source exceeds the configured freshness period.")
    if v.known_at is None:
        bad("MISSING_TIME", "known_at", "The time at which this evidence was available is unknown.")
    elif v.known_at > cutoff:
        bad("LATE_EVIDENCE", "known_at", "Evidence was unavailable at the analysis cutoff.")
    for f in fields(v):
        value = getattr(v, f.name)
        if type(value) in (int, Decimal) and value < 0:
            bad("NEGATIVE", f.name, "This contract requires a nonnegative value.")
    if hasattr(v, "currency") and v.currency != "JOD":
        bad("CURRENCY", "currency", "This JOD import cannot convert another currency.")
    for name in (
        "opening_cash",
        "reserve_cash",
        "budget_remaining",
        "amount",
        "min_goods",
        "final_order_fee",
    ):
        if hasattr(v, name):
            try:
                fils(getattr(v, name))
            except ValueError:
                bad("FRACTIONAL_FILS", name, "Final amount must be an exact whole number of fils.")
    if isinstance(v, Policy):
        if len({v.priority_1, v.priority_2, v.priority_3}) != 3:
            bad("PRIORITY_ORDER", "priority_1", "Provide each objective exactly once.")
        if v.as_of != cutoff or v.horizon_end < local_today:
            bad("HORIZON", "as_of", "Policy cutoff must match the session and precede the horizon end.")
    elif isinstance(v, Lot):
        if v.reserved + v.damaged + v.quarantined > v.on_hand:
            bad("STOCK_PARTITION", "on_hand", "Unavailable quantities exceed physical stock.")
        if v.on_hand and v.last_usable_date is None:
            bad("UNKNOWN_EXPIRY", "last_usable_date", "Stock cannot be assessed without expiry.")
        if bool(v.clearance_ref and v.clearance_ref.strip()) != (v.cleared_before is not None):
            bad("CLEARANCE_EVIDENCE", "clearance_ref", "Provide both the confirmed clearance instant and its evidence.")
        if v.cleared_before and (not v.last_usable_date or v.cleared_before <= cutoff or
                                 v.cleared_before.astimezone(business_tz).date() <= v.last_usable_date):
            bad("CLEARANCE_DATE", "cleared_before", "Clearance of the expired balance must follow cutoff instant and last usable day.")
        if v.available_from > cutoff:
            bad("FUTURE_STOCK", "available_from", "Future arrivals belong in inbound.")
    elif isinstance(v, Inbound):
        if v.received_units + v.cancelled_units > v.ordered_units:
            bad("INBOUND_BALANCE", "ordered_units", "Received and cancelled units exceed ordered units.")
        if v.status == "CANCELLED" and v.received_units + v.cancelled_units != v.ordered_units:
            bad("INBOUND_BALANCE", "ordered_units", "Cancelled line still has outstanding units.")
        if v.status == "CONFIRMED" and v.ordered_units > v.received_units + v.cancelled_units:
            if (
                v.last_usable_date is None
                or v.arrival_at.astimezone(business_tz).date() > v.last_usable_date
            ):
                bad("UNUSABLE_INBOUND", "last_usable_date", "Confirmed inbound lacks a usable shelf life.")
            if v.arrival_at <= cutoff:
                bad("OVERDUE_INBOUND", "arrival_at", "Reconcile overdue inbound against the stock count.")
    elif isinstance(v, Terms):
        try:
            valid_quantum = fils(v.rounding_quantum) > 0
        except ValueError:
            valid_quantum = False
        if not valid_quantum:
            bad("ROUNDING_QUANTUM", "rounding_quantum", "Rounding quantum must be positive whole fils.")
        if v.price_scale > 18:
            bad("PRICE_SCALE", "price_scale", "Unsupported supplier precision.")
    elif isinstance(v, Offer):
        if not v.units_per_pack or v.min_line_packs > v.max_packs:
            bad("PACK_CONSTRAINT", "units_per_pack", "Invalid pack conversion or line minimum.")
        if v.discount_rate > 1 or v.tax_rate > 1:
            bad("RATE", "discount_rate" if v.discount_rate > 1 else "tax_rate", "Expected fraction in [0,1].")
        if v.quote_valid_until <= cutoff:
            bad("EXPIRED_QUOTE", "quote_valid_until", "Offer has expired at the cutoff.")
        if v.arrival_at < cutoff or v.last_usable_date < v.arrival_at.astimezone(business_tz).date():
            bad("OFFER_TIMING", "arrival_at", "Arrival is in the past or after expiry.")
    elif isinstance(v, Installment):
        if v.due_at < cutoff:
            bad("PAST_PAYMENT", "due_at", "A new purchase cannot schedule a payment in the past.")
        if not (v.seq >= 1 and 0 < v.share_num <= v.share_den):
            bad("PAYMENT_SHARE", "share_num", "Payment sequence and fraction must be valid.")
    elif isinstance(v, CashEvent):
        if v.event_at < cutoff:
            bad("PAST_CASH_EVENT", "event_at", "Reconcile prior events with opening cash and outstanding balances.")
        at_cash_cutoff = v.event_at == cutoff and v.event_type != "RESERVE_SET"
        if at_cash_cutoff and type(v.included_in_opening_cash) is not bool:
            bad("CASH_CUTOFF_UNCONFIRMED", "included_in_opening_cash",
                "Confirm whether this movement is included in the opening cash evidence.")
        elif not at_cash_cutoff and v.included_in_opening_cash is not None:
            bad("CASH_CUTOFF_SCOPE", "included_in_opening_cash",
                "Opening cash inclusion applies only to receipts and payables at the cutoff.")
        if v.installment_ref is not None and v.event_type != "EXISTING_PAYABLE":
            bad("CASH_INSTALLMENT", "installment_ref", "Only payable schedules accept installment references.")
    elif isinstance(v, Target) and v.hard_min_units > v.target_units:
        bad("TARGET_FLOOR", "hard_min_units", "Mandatory floor exceeds the stated target.")
    elif isinstance(v, Item) and v.service_tier < 1:
        bad("SERVICE_TIER", "service_tier", "Tier must be a positive integer.")
    elif isinstance(v, Sale):
        if v.sales_date > local_today:
            bad("FUTURE_SALE", "sales_date", "Future sales are not observations.")
        known_day = v.known_at.astimezone(business_tz).date() if v.known_at else None
        if known_day is not None and v.sales_date > known_day:
            bad("OBSERVATION_TIME", "known_at", "Sale cannot be known before its business day.")
        if v.day_complete is True and known_day == v.sales_date:
            bad("PREMATURE_DAILY_CLOSE", "day_complete", "A complete civil day cannot be reported before local midnight.")
        if v.availability_state == "CLOSED" and v.units_sold:
            bad("CLOSED_SALE", "units_sold", "A closed day cannot record units sold.")
    elif isinstance(v, Return):
        if v.known_at and v.known_at < v.event_at:
            bad("OBSERVATION_TIME", "known_at", "Return cannot be known before it occurred.")
        if (
            not v.units
            or v.event_at > cutoff
            or (v.return_type, v.stock_disposition)
            not in {("CUSTOMER", "QUARANTINE"), ("SUPPLIER", "REMOVED")}
        ):
            bad("RETURN_MOVEMENT", "stock_disposition", "Invalid return quantity, timing or disposition.")
    elif isinstance(v, ReturnEvidence):
        if (not v.original_units or not v.posted_units or v.original_at > v.posting_at
                or v.known_at is None or v.posting_at > v.known_at):
            bad("RETURN_EVIDENCE_TIMING", "posting_at", "Require a dated original line and an already posted movement.")
    return errors


def _return_checks(by_table):
    evidence = {r.value.movement_id: r for r in by_table["return_evidence"]}
    lots = {(r.value.sku_id, r.value.lot_id): r.value for r in by_table["lots"]}
    original_lines = defaultdict(list)
    postings = defaultdict(list)
    quarantines = defaultdict(list)
    issues = []
    movements = {r.value.movement_id for r in by_table["returns"]}
    for movement_id, proof in evidence.items():
        if movement_id not in movements:
            issues.append(_issue("ORPHAN_RETURN_POSTING", "movement_id", "Posting has no matching return.", (proof,)))
    for r in by_table["returns"]:
        v = r.value
        proof = evidence.get(v.movement_id)
        lot = lots.get((v.sku_id, v.lot_id))
        if lot is None:
            issues.append(_issue("UNKNOWN_LOT", "lot_id", "Return references an unknown SKU/lot.", (r,)))
        if proof is None:
            issues.append(_issue("RETURN_UNRECONCILED", "movement_id", "Match the original line and inventory posting.", (r,)))
            continue
        p = proof.value
        expected = (v.sale_or_order_ref, v.return_type, v.sku_id, v.lot_id, v.units, v.stock_disposition)
        observed = (p.original_line_ref, p.return_type, p.sku_id, p.lot_id, p.posted_units, p.stock_disposition)
        if (expected != observed or not (p.original_at <= v.event_at <= p.posting_at)
                or (lot is not None and
                    (lot.source_ref != p.stock_snapshot_ref or lot.effective_at < p.posting_at))):
            issues.append(_issue("RETURN_UNRECONCILED", "movement_id", "The original line or posting does not match.", (r, proof)))
        original_lines[p.original_line_ref].append((r, proof))
        postings[p.posting_ref].append(r)
        exit_units = 0
        if any(x is not None for x in (p.quarantine_exit_ref, p.quarantine_exit_at, p.quarantine_exit_units)):
            if (v.return_type != "CUSTOMER" or not p.quarantine_exit_ref or not p.quarantine_exit_at
                    or p.quarantine_exit_units is None or not 0 < p.quarantine_exit_units <= v.units
                    or lot is None or not p.posting_at < p.quarantine_exit_at <= min(lot.effective_at, p.known_at)):
                issues.append(_issue("INVALID_QUARANTINE_EXIT", "quarantine_exit_ref",
                                     "Require a distinct, subsequent posting before the stock snapshot.", (r, proof)))
            else:
                postings[p.quarantine_exit_ref].append(r)
                exit_units = p.quarantine_exit_units
        if v.return_type == "CUSTOMER" and lot is not None:
            quarantines[v.sku_id, v.lot_id].append((r, v.units - exit_units))
    for key, entries in quarantines.items():
        if sum(units for _, units in entries) > lots[key].quarantined:
            issues.append(_issue("QUARANTINE_BALANCE", "quarantined",
                                 "Unreleased customer returns exceed the quarantined stock in this lot.",
                                 tuple(r for r, _ in entries)))
    for group in original_lines.values():
        facts = {(p.value.original_units, p.value.original_at, p.value.return_type, p.value.sku_id,
                  p.value.lot_id) for _, p in group}
        allowed = group[0][1].value.original_units
        if len(facts) != 1 or sum(r.value.units for r, _ in group) > allowed:
            issues.append(_issue("RETURN_QUANTITY", "units", "Returns exceed or disagree on the original line.", tuple(r for r, _ in group)))
    for group in postings.values():
        if len(group) > 1:
            issues.append(_issue("DUPLICATE_RETURN_POSTING", "posting_ref", "Posting is linked to several returns.", group))
    return issues


def _cash_checks(by_table):
    obligations = defaultdict(list)
    reserves = defaultdict(list)
    credits = {r.value.credit_ref for r in by_table["returns"] if r.value.credit_ref is not None}
    issues = []
    for r in by_table["cash_events"]:
        v = r.value
        if v.event_type == "EXISTING_PAYABLE":
            obligations[v.commitment_ref].append(r)
        if v.event_type == "RESERVE_SET":
            reserves[v.event_at].append(r)
        if v.event_type != "RESERVE_SET" and v.commitment_ref in credits:
            issues.append(_issue("UNVERIFIED_RETURN_CREDIT", "commitment_ref", "Reconcile the credit separately before it changes cash.", (r,)))
    for group in obligations.values():
        if len(group) > 1 and any(r.value.installment_ref is None for r in group):
            issues.append(_issue("MIXED_COMMITMENT", "installment_ref", "A payable cannot contain both a whole balance and installments.", group))
    for group in reserves.values():
        if len({r.value.amount for r in group}) > 1:
            issues.append(_issue("CONFLICTING_RESERVE", "amount",
                                 "Resolve conflicting reserves at the same instant.", group))
    return issues


def _unique_purchase_lines(records, issues):
    """Reconcile confirmed business-line evidence; a bare document can contain identical lines."""
    groups = defaultdict(list)
    sources = defaultdict(list)
    comparable_lines = defaultdict(list)
    kept = []
    for record in records:
        value = record.value
        if not isinstance(value, (Inbound, Offer)):
            kept.append(record)
            continue
        groups[type(value), value.business_line_ref or value.source_ref].append(record)
        sources[type(value), value.source_ref].append(record)
        if isinstance(value, Offer):
            signature = (value.terms_id, value.sku_id, value.units_per_pack, value.pack_price,
                         value.discount_rate, value.tax_basis, value.tax_rate, value.arrival_at,
                         value.last_usable_date, value.quote_valid_until)
            comparable_lines[Offer, signature].append(record)
        elif value.status == "CONFIRMED":
            comparable_lines[Inbound, (value.sku_id, value.lot_ref, value.arrival_at)].append(record)
    for entries in comparable_lines.values():
        if (len({r.value.source_ref for r in entries}) > 1
                and any(r.value.business_line_ref is None for r in entries)):
            issues.append(_issue("UNRESOLVED_PURCHASE_LINE", "business_line_ref",
                                 "Matching purchase evidence across exports needs confirmed line identities.", entries))
    for entries in sources.values():
        explicit = {r.value.business_line_ref for r in entries}
        if len(entries) > 1 and None in explicit:
            issues.append(_issue("AMBIGUOUS_SOURCE_LINE", "business_line_ref",
                                 "Qualify all lines in the shared source document before use.", entries))
    for entries in groups.values():
        internal = "offer_id" if isinstance(entries[0].value, Offer) else "inbound_line_id"
        if len(entries) > 1 and any(r.value.business_line_ref is None for r in entries):
            if len({r.value.source_ref for r in entries}) > 1:
                issues.append(_issue("AMBIGUOUS_SOURCE_LINE", "business_line_ref",
                                     "An unqualified source overlaps a confirmed line identity.", entries))
            continue
        ignored = {internal, "source_ref", "business_line_ref", "known_at", "effective_at"}
        names = [f.name for f in fields(entries[0].value) if f.name not in ignored]
        conflicts = [name for name in names if len({getattr(r.value, name) for r in entries}) > 1]
        if conflicts:
            issues.append(_issue("PURCHASE_LINE_CONFLICT", ",".join(conflicts),
                                 "Resolve conflicting versions of the same transaction line.", entries,
                                 values=[str(tuple(getattr(r.value, n) for n in conflicts)) for r in entries]))
            continue
        kept.append(min(entries, key=lambda r: getattr(r.value, internal)))
        if len(entries) > 1:
            issues.append(_issue("DUPLICATE_PURCHASE_LINE", internal, "Aliases counted once.", entries, Severity.INFO))
    return kept


def _relational(records, provided_tables, cutoff, business_tz):
    """Validate selected rows together, never dropping rows silently from a basket."""
    by_table = defaultdict(list)
    for r in records:
        by_table[r.origin.table].append(r)
    items = {r.value.sku_id: r.value for r in by_table["items"]}
    terms = {r.value.terms_id: r.value for r in by_table["supplier_terms"]}
    issues = _return_checks(by_table) + _cash_checks(by_table)
    policy = by_table["policy"]
    if len(policy) > 1:
        issues.append(_issue("MULTIPLE_POLICIES", "policy_id", "Select one policy per snapshot.", policy))
    installments = defaultdict(list)
    for r in records:
        v = r.value
        if hasattr(v, "sku_id") and "items" in provided_tables and v.sku_id not in items:
            issues.append(_issue("UNKNOWN_SKU", "sku_id", "No validated matching SKU.", (r,)))
        if (
            isinstance(v, (Installment, Offer))
            and "supplier_terms" in provided_tables
            and v.terms_id not in terms
        ):
            issues.append(_issue("UNKNOWN_TERMS", "terms_id", "No validated supplier terms.", (r,)))
        if isinstance(v, Offer) and v.terms_id in terms:
            t = terms[v.terms_id]
            numerator, denominator = v.pack_price.as_integer_ratio()
            if (numerator * 10**t.price_scale) % denominator:
                issues.append(
                    _issue("PRICE_PRECISION", "pack_price", "Price exceeds contract precision.", (r,))
                )
            if (
                v.last_usable_date - v.arrival_at.astimezone(business_tz).date()
            ).days + 1 < t.min_remaining_days:
                issues.append(
                    _issue("SHELF_LIFE", "last_usable_date", "Supplier shelf-life floor is not met.", (r,))
                )
        if isinstance(v, Installment):
            installments[v.terms_id].append(r)
        if len(policy) == 1 and isinstance(v, (Target, Scenario)):
            date = v.due_date if isinstance(v, Target) else v.demand_date
            if not cutoff.astimezone(business_tz).date() <= date <= policy[0].value.horizon_end:
                issues.append(
                    _issue("OUTSIDE_HORIZON", "date", "Target or scenario is outside policy horizon.", (r,))
                )
    for key, parts in installments.items():
        if sum(Fraction(r.value.share_num, r.value.share_den) for r in parts) != 1:
            issues.append(
                _issue("PAYMENT_TOTAL", "share_num", "Payment shares must total exactly one.", parts)
            )
    if "installments" in provided_tables:
        for r in by_table["offers"]:
            if r.value.terms_id not in installments:
                issues.append(_issue("MISSING_PAYMENTS", "terms_id", "Offer has no payment schedule.", (r,)))
    batches = defaultdict(list)
    for r in by_table["lots"]:
        batches[r.value.sku_id].append(r)
    for sku, batch in batches.items():
        if sku in items and sum(r.value.on_hand for r in batch) > items[sku].capacity_units:
            issues.append(_issue("CAPACITY", "on_hand", "Physical count exceeds SKU capacity.", batch))
    return issues


def analyze(records, issues, tenant_id, as_of, max_age, warn_above, reviews, provided_tables=(), *, business_tz):
    if any(t not in TABLES or age.total_seconds() < 0 for t, age in max_age.items()):
        raise ValueError("invalid freshness policy")
    if any(
        t not in TABLES or not _numeric_field(t, field) or not limit.is_finite() or limit < 0
        for (t, field), limit in warn_above.items()
    ):
        raise ValueError("invalid anomaly policy")
    output = list(issues)
    originals = tuple(records)
    provided = set(provided_tables)
    groups = defaultdict(list)
    cash_ids = defaultdict(list)
    cash_sources = defaultdict(list)
    purchase_ids = defaultdict(list)
    purchase_lines = defaultdict(set)
    for r in records:
        table = r.origin.table
        provided.add(table)
        key = tuple(getattr(r.value, k) for k in TABLES[table][1])
        if isinstance(r.value, CashEvent):
            key = (*key[:-1], key[-1] or "")
            if r.value.known_at and r.value.known_at <= as_of and r.value.effective_at and r.value.effective_at <= as_of:
                cash_ids[r.value.event_id].append((key, r))
                cash_sources[r.value.source_ref].append((key, r))
        if isinstance(r.value, (Offer, Inbound)) and all(
            t and t <= as_of for t in (r.value.effective_at, r.value.known_at)
        ):
            line = r.value.business_line_ref or r.value.source_ref
            purchase_ids[table, key].append((line, r))
            purchase_lines[table, line].add(key)
        groups[table, key].append(r)
    for (table, _), versions in purchase_ids.items():
        anchors = {line for line, _ in versions}
        if len(anchors) > 1 and any(len(purchase_lines[table, line]) > 1 for line in anchors):
            output.append(_issue("PURCHASE_IDENTITY_AMBIGUOUS", "business_line_ref",
                                 "Resolve overlapping evidence across internal identifiers.",
                                 [r for _, r in versions]))
    for index, field in ((cash_ids, "event_id"), (cash_sources, "source_ref")):
        for aliases in index.values():
            if len({key for key, _ in aliases}) > 1:
                output.append(_issue("CASH_IDENTITY_CONFLICT", field, "Resolve conflicting transaction identities.", [r for _, r in aliases]))
    decisions = defaultdict(list)
    for d in reviews:
        decisions[d.issue_id].append(d)
    applied = []
    evidence_times = {r.origin.ref: r.value.known_at for r in records}
    zone = business_tz if business_tz is not None else timezone.utc

    def review(issue, action):
        candidates = decisions.get(issue.identity(tenant_id, as_of), [])
        if len(candidates) != 1:
            return None
        d = candidates[0]
        times = [evidence_times[o.ref] for o in issue.origins]
        if (
            d.tenant_id != tenant_id
            or d.action != action
            or not d.actor_ref.strip()
            or not d.reason.strip()
            or d.decided_at.utcoffset() is None
            or d.decided_at > as_of
            or any(t is None or d.decided_at < t for t in times)
        ):
            return None
        if action == "SELECT_SOURCE" and d.selected_ref not in {o.ref for o in issue.origins}:
            return None
        if action == "CONFIRM_ANOMALY" and d.selected_ref is not None:
            return None
        applied.append(d)
        output.append(replace(issue, severity=Severity.INFO))
        return d

    selected = []
    for (table, _), group in sorted(groups.items()):
        group.sort(key=lambda r: r.origin.ref)
        # A revision first seen tomorrow must not create a conflict in yesterday's replay.
        prior = []
        future = []
        for record in group:
            times = (record.value.effective_at, record.value.known_at)
            (future if any(t and t > as_of for t in times) else prior).append(record)
        if prior:
            for record in future:
                output.append(
                    _issue(
                        "EXCLUDED_EVIDENCE", "known_at", "Unavailable at cutoff.", (record,), Severity.INFO
                    )
                )
            group = prior
        if table == "sales" and business_tz is not None:
            final = [r for r in group if r.value.day_complete is True]
            if final:
                for partial in (r for r in group if r.value.day_complete is not True):
                    output.extend(_row_errors(partial, as_of, max_age, zone))
                    output.append(_issue("PARTIAL_SALES_EVIDENCE", "day_complete",
                                         "Partial observation retained separately from the completed day.",
                                         (partial,), Severity.INFO))
                    latest_final = max((r.value.known_at for r in final if r.value.known_at), default=None)
                    if latest_final and partial.value.known_at and partial.value.known_at > latest_final:
                        output.append(_issue("SALES_REVISION_UNRESOLVED", "day_complete",
                                             "A later partial observation requires documented reconciliation.",
                                             (partial, *final)))
                group = final
        provenance = {"effective_at", "known_at", "source_ref"}
        if table == "cash_events":
            provenance.add("event_id")  # Export-specific identifier, not a financial identity.
        names = [
            f.name for f in fields(group[0].value) if f.name not in provenance
        ]
        differences = [n for n in names if len({getattr(r.value, n) for r in group}) > 1]
        if differences:
            issue = _issue(
                "SOURCE_CONFLICT",
                ",".join(differences),
                "Resolve material source differences.",
                group,
                Severity.REVIEW,
                [", ".join(f"{n}={getattr(r.value, n)}" for n in differences) for r in group],
            )
            d = review(issue, "SELECT_SOURCE")
            if not d:
                output.append(issue)
                continue
            r = next(r for r in group if r.origin.ref == d.selected_ref)
        else:
            # Equal business values may have different observation times. Prefer
            # the latest known evidence available at cutoff, then the stable ref.
            known = [
                r
                for r in group
                if r.value.effective_at
                and r.value.effective_at <= as_of
                and r.value.known_at
                and r.value.known_at <= as_of
            ]
            r = max(known, key=lambda r: r.value.effective_at) if known else group[0]
            if len(group) > 1:
                output.append(
                    _issue("DUPLICATE", "", "Same logical record counted once.", group, Severity.INFO)
                )
        errors = _row_errors(r, as_of, max_age, zone)
        invalid_fields = {e.field for e in errors}
        for (target, field), limit in sorted(warn_above.items()):
            if target != table or field in invalid_fields:
                continue
            value = getattr(r.value, field)
            if value is not None and value > limit:
                warning = _issue(
                    "ANOMALY",
                    field,
                    f"Value exceeds configured limit {limit}.",
                    (r,),
                    Severity.REVIEW,
                    (str(value),),
                )
                if not review(warning, "CONFIRM_ANOMALY"):
                    errors.append(warning)
        output.extend(errors)
        if not errors and isinstance(r.value, Sale) and (r.value.day_complete is not True or business_tz is None):
            output.append(_issue("INCOMPLETE_SALES_DAY", "day_complete", "Daily observation is unavailable for forecasting.", (r,), Severity.INFO))
        elif not errors:
            selected.append(r)
    for d in reviews:
        if d not in applied:
            output.append(
                Issue(
                    "INVALID_REVIEW",
                    Severity.ERROR,
                    "",
                    "Review does not match a current permitted issue.",
                    (),
                )
            )
    selected = _unique_purchase_lines(selected, output)
    rel_issues = _relational(selected, provided, as_of, zone)
    output.extend(rel_issues)
    invalid = {o.ref for issue in output if issue.severity != Severity.INFO for o in issue.origins
               if issue.code not in {"ANOMALY", "SOURCE_CONFLICT"}}
    accepted = tuple(r for r in selected if r.origin.ref not in invalid)
    readiness = _readiness(accepted, selected, output, provided, as_of, business_tz, max_age, warn_above)
    return ImportReport(tenant_id, as_of, originals, accepted, tuple(output), tuple(applied), readiness, business_tz, max_age.get("sales"))


def _numeric_field(table, field):
    annotation = get_type_hints(TABLES[table][0]).get(field)
    return annotation in (Decimal, int) or any(t in (Decimal, int) for t in get_args(annotation))


def _readiness(records, selected, issues, provided, cutoff, business_tz, max_age, warn_above):
    tables = defaultdict(list)
    for rec in records:
        tables[rec.origin.table].append(rec.value)
    has_policy = len(tables["policy"]) == 1
    return_tables = {"returns"}
    if tables["returns"] or "return_evidence" in provided:
        return_tables.add("return_evidence")

    def status(capability, required, limitations=(), *, limited=False):
        reasons = list(limitations)
        if capability in FINANCIAL_TABLES:
            for name in sorted(required):
                if name not in max_age:
                    reasons.append(f"freshness_policy:{name}")
                for field in REQUIRED_ANOMALIES.get(name, ()):
                    if (name, field) not in warn_above:
                        reasons.append(f"anomaly_policy:{name}.{field}")
            if capability == "scenario_profit":
                for name, field in (("items", "net_sale_unit"), ("items", "variable_sale_unit"),
                                    ("lots", "unit_book_cost"), ("inbound", "unit_book_cost")):
                    if (name, field) not in warn_above:
                        reasons.append(f"anomaly_policy:{name}.{field}")
        if business_tz is None:
            reasons.append("missing pharmacy business timezone")
        for name in sorted(required - provided):
            reasons.append(f"table:{name}")
        for issue in issues:
            if issue.severity != Severity.INFO and (
                not issue.origins
                or any(not o.table or o.table not in TABLES or o.table in required for o in issue.origins)
            ):
                reasons.append(issue.code)
        return Readiness(
            capability,
            "BLOCKED" if reasons else ("LIMITED" if limited else "READY"),
            tuple(dict.fromkeys(reasons)) or (("evaluation pending",) if limited else ()),
        )

    liquidity_reasons = []
    if not has_policy or not tables["policy"][0].obligations_complete:
        liquidity_reasons.append("unconfirmed obligations or missing policy")
    credit_pending = any(isinstance(r.value, Return) and r.value.credit_ref is not None for r in selected)
    cash_gaps = liquidity_reasons + (["unverified return credit"] if credit_pending else [])
    cash = status("liquidity", FINANCIAL_TABLES["liquidity"] | return_tables, cash_gaps)
    gaps = list(cash_gaps)
    if not has_policy or not (
        tables["policy"][0].inventory_complete and tables["policy"][0].inbound_complete
    ):
        gaps.append("unconfirmed stock or inbound")
    for name in ("items", "targets"):
        if not tables[name]:
            gaps.append(f"no validated {name}")
    checkpoints = [(t.sku_id, t.target_kind, t.due_date) for t in tables["targets"]]
    if len(checkpoints) != len(set(checkpoints)):
        gaps.append("overlapping target checkpoints require confirmed resolution")
    target_skus = {t.sku_id for t in tables["targets"]}
    target = status("target_planning", FINANCIAL_TABLES["target_planning"] | return_tables, gaps)
    observed = any(s.availability_state == "AVAILABLE" for s in tables["sales"])
    history_gaps = [] if observed else ["no uncensored sales history"]
    if "sales" not in max_age:
        history_gaps.append("freshness_policy:sales")
    elif tables["sales"] and cutoff - max(s.effective_at for s in tables["sales"]) > max_age["sales"]:
        history_gaps.append("STALE")
    history = status(
        "forecast", {"items", "sales"}, history_gaps, limited=True
    )
    profit_gaps = list(target.limitations)
    if not tables["scenarios"] or any(
        i.net_sale_unit is None or i.variable_sale_unit is None for i in tables["items"]
    ):
        profit_gaps.append("missing scenario sales or margin inputs")
    if any(x.on_hand and x.unit_book_cost is None for x in tables["lots"]):
        profit_gaps.append("missing lot cost")
    if any(
        x.status == "CONFIRMED"
        and x.ordered_units > x.cancelled_units + x.received_units
        and x.unit_book_cost is None
        for x in tables["inbound"]
    ):
        profit_gaps.append("missing inbound cost")
    inventory_gaps = list(target.limitations)
    if has_policy and tables["policy"][0].basis != "SCENARIO":
        for reasons in (inventory_gaps, profit_gaps):
            reasons.append("scenario calculation requires confirmed SCENARIO basis")
    if not tables["scenarios"]:
        inventory_gaps.append("missing demand scenario")
    scenario_days = defaultdict(lambda: defaultdict(set))
    for s in tables["scenarios"]:
        scenario_days[s.scenario_id][s.sku_id].add(s.demand_date)
    if has_policy:
        horizon_days = (tables["policy"][0].horizon_end - cutoff.astimezone(business_tz or timezone.utc).date()).days + 1
        if scenario_days and not any(
            all(len(days.get(sku, ())) == horizon_days for sku in target_skus)
            for days in scenario_days.values()
        ):
            profit_gaps.append("incomplete daily scenario for targeted SKUs")
            inventory_gaps.append("incomplete daily scenario for targeted SKUs")
    inventory = status("scenario_inventory", FINANCIAL_TABLES["scenario_inventory"] | return_tables, inventory_gaps)
    profit = status("scenario_profit", FINANCIAL_TABLES["scenario_profit"] | return_tables, profit_gaps)
    return (
        cash,
        target,
        inventory,
        history,
        profit,
        Readiness("financial_approval", "BLOCKED", ("ingestion never authorizes expenditure",)),
    )
