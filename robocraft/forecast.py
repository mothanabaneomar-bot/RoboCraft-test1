"""Fixed demand formulas and time-ordered evaluation, in exact units per business day."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from fractions import Fraction
from typing import Literal

from .contracts import ImportReport, Item, Sale
from .identity import zone_key

VERSION = "forecast-2"
METHODS = ("historical", "ma7", "ma28", "weekly28", "croston", "sba")


@dataclass(frozen=True)
class Observation:
    day: date
    units: int | None
    state: str
    evidence: tuple[str, ...]


@dataclass(frozen=True)
class BusinessCalendar:
    tenant_id: str
    timezone: tzinfo
    confirmed_at: datetime
    confirmation_ref: str
    open_weekdays: frozenset[int]
    holidays: frozenset[date] = frozenset()

    def validate(self, report):
        if (self.tenant_id != report.tenant_id or zone_key(self.timezone) != zone_key(report.business_tz)
                or not self.confirmation_ref.strip() or self.confirmed_at.utcoffset() is None
                or self.confirmed_at > report.as_of or type(self.open_weekdays) is not frozenset
                or not self.open_weekdays or any(type(d) is not int or not 0 <= d <= 6 for d in self.open_weekdays)
                or type(self.holidays) is not frozenset or any(type(d) is not date for d in self.holidays)):
            raise ValueError("Invalid or unavailable confirmed business calendar")

    def closed(self, day):
        return day.weekday() not in self.open_weekdays or day in self.holidays


@dataclass(frozen=True)
class Forecast:
    tenant_id: str
    sku_id: str
    cutoff: datetime
    business_timezone: str
    method: str
    version: str
    points: tuple[tuple[date, Fraction], ...]
    observations: tuple[Observation, ...]
    limitations: tuple[str, ...]
    horizon: int
    first_day: date
    calendar: BusinessCalendar | None


def history(report: ImportReport, sku: str, start: date, calendar: BusinessCalendar | None = None) -> tuple[Observation, ...]:
    if report.business_tz is None or report.as_of.utcoffset() is None:
        raise ValueError("Require a pharmacy zone and aware cutoff")
    if calendar:
        calendar.validate(report)
    end = report.as_of.astimezone(report.business_tz).date()
    if start >= end:
        raise ValueError("History must precede the cutoff business day")
    if sku not in {r.value.sku_id for r in report.accepted if isinstance(r.value, Item)}:
        raise ValueError("Unknown or invalid SKU")
    ready = next(r for r in report.readiness if r.capability == "forecast")
    accepted = {r.value.sales_date: r for r in report.accepted
                if isinstance(r.value, Sale) and r.value.sku_id == sku}
    originals = {}
    for r in report.originals:
        if isinstance(r.value, Sale) and r.value.sku_id == sku:
            originals.setdefault(r.value.sales_date, []).append(r)
    output = []
    for offset in range((end - start).days):
        day = start + timedelta(days=offset)
        record = accepted.get(day)
        visible = [r for r in originals.get(day, ()) if r.value.known_at is not None
                   and r.value.effective_at is not None
                   and r.value.known_at <= report.as_of and r.value.effective_at <= report.as_of]
        state, units = "MISSING", None
        if record is not None and record in visible:
            sale = record.value
            state = sale.availability_state
            if sale.day_complete is not True:
                state = "INCOMPLETE"
            elif state == "AVAILABLE" and ready.state != "BLOCKED":
                units = sale.units_sold
        elif visible:
            state = "INCOMPLETE" if all(r.value.day_complete is not True for r in visible) else "UNRESOLVED"
        if ready.state == "BLOCKED" and state == "AVAILABLE":
            state = "BLOCKED"
        if calendar and calendar.closed(day):
            if state not in {"CLOSED", "MISSING"}:
                state, units = "CALENDAR_CONFLICT", None
            else:
                state, units = "CLOSED", None
        output.append(Observation(day, units, state, tuple(r.origin.ref for r in visible)))
    return tuple(output)


def forecast(report: ImportReport, sku: str, *, history_start: date, horizon: int,
             method: str, calendar: BusinessCalendar | None = None) -> Forecast:
    if method not in METHODS or type(horizon) is not int or horizon < 1:
        raise ValueError("Unknown fixed method or invalid horizon")
    observations = history(report, sku, history_start, calendar)
    start = report.as_of.astimezone(report.business_tz).date()
    days = tuple(start + timedelta(days=i) for i in range(horizon))

    def scheduled(day):
        return calendar is None or not calendar.closed(day)

    notes = ["Complete available sales proxy for demand. Field accuracy is unvalidated.",
             f"Calendar {calendar.confirmation_ref}" if calendar else
             "Unconfirmed opening schedule. All future civil dates are assumed open in this estimate."]
    opening = [o for o in observations if scheduled(o.day)]
    observed = [o for o in opening if o.units is not None]
    missing = len(opening) - len(observed)
    if missing:
        notes.append(f"{missing} scheduled dates without an eligible observation")
    recent = opening[-7:]
    recent_count = sum(o.units is not None for o in recent)
    sales = [r.value for r in report.accepted if isinstance(r.value, Sale) and r.value.sku_id == sku]
    fresh = (sales and report.sales_max_age is not None
             and report.as_of - max(v.effective_at for v in sales) <= report.sales_max_age)
    if not fresh:
        notes.append("Missing or stale dated sales evidence for this SKU")
    if recent_count < 4:
        notes.append(f"Insufficient recent SKU coverage: {recent_count} available in last seven scheduled dates")
    window = {"ma7": 7, "ma28": 28, "weekly28": 28}.get(method)
    selected = [o for o in (observations[-window:] if window else observations) if scheduled(o.day)]
    values = [o.units for o in selected if o.units is not None]
    eligible = bool(fresh and recent_count >= 4 and values)
    if any(o.state == "CALENDAR_CONFLICT" for o in observations):
        notes.append("Calendar conflicts with historical evidence")
        eligible = False
    if window:
        eligible = eligible and len(observations) >= window and len(values) == len(selected)
    elif method == "historical":
        eligible = eligible and len(values) >= 7
    else:
        eligible = (eligible and len(values) >= 28 and len(values) == len(selected)
                    and sum(v > 0 for v in values) >= 2 and values.count(0) * 2 >= len(values))
    weekdays = {d: [o.units for o in selected if o.units is not None and o.day.weekday() == d]
                for d in range(7)} if method == "weekly28" else {}
    if method == "weekly28":
        eligible = eligible and all(weekdays[d.weekday()] for d in days if scheduled(d))

    # Only consecutive observed open-day zeros provide evidence of inactivity.
    trailing = 0
    for obs in reversed(opening):
        if obs.units != 0:
            break
        trailing += 1
    if trailing:
        notes.append(f"{trailing} consecutive observed open-day zeros. Future demand and obsolescence are unknown.")
    if observed and all(o.units == 0 for o in observed):
        notes.append("All eligible observations are zero")
    points = []
    if eligible:
        level = Fraction(sum(values), len(values))
        if method in {"croston", "sba"}:
            events = [i for i, v in enumerate(values) if v]
            size = Fraction(values[events[0]])
            interval = Fraction(events[1] - events[0])
            alpha = Fraction(1, 10)
            for previous, current in zip(events, events[1:]):
                size += alpha * (values[current] - size)
                interval += alpha * (current - previous - interval)
            level = size / interval
            if method == "sba":
                level *= 1 - alpha / 2
            if trailing >= interval:
                notes.append("Inactivity spans an estimated inter-demand interval. The event-based rate persists.")
        for day in days:
            amount = level
            if not scheduled(day):
                amount = Fraction(0)
            elif method == "weekly28":
                samples = weekdays[day.weekday()]
                amount = Fraction(sum(samples), len(samples))
            points.append((day, amount))
    else:
        notes.append("Insufficient eligible history for fixed method; use confirmed targets or scenarios")
    return Forecast(report.tenant_id, sku, report.as_of, zone_key(report.business_tz), method, VERSION,
                    tuple(points), observations, tuple(notes), horizon, start, calendar)


@dataclass(frozen=True)
class Metrics:
    samples: int
    excluded: int
    mae: Fraction | None
    bias: Fraction | None
    wape: Fraction | None
    observed_total_error: Fraction | None


def metrics(pairs: tuple[tuple[Fraction, int], ...], excluded: int = 0) -> Metrics:
    if type(excluded) is not int or excluded < 0:
        raise ValueError("Invalid excluded observation count")
    if any(type(actual) is not int or actual < 0 or not isinstance(predicted, (int, Fraction))
           or isinstance(predicted, bool) or predicted < 0 for predicted, actual in pairs):
        raise ValueError("Expected nonnegative predictions and integer observations")
    if not pairs:
        return Metrics(0, excluded, None, None, None, None)
    errors = [predicted - actual for predicted, actual in pairs]
    absolute = sum(map(abs, errors), Fraction(0))
    total = sum(actual for _, actual in pairs)
    return Metrics(len(pairs), excluded, absolute / len(pairs),
                   sum(errors, Fraction(0)) / len(pairs), absolute / total if total else None, sum(errors, Fraction(0)))


@dataclass(frozen=True)
class Fold:
    forecast: Forecast
    actuals: tuple[tuple[date, int | None], ...]
    metrics: Metrics

    @property
    def scheduled_days(self):
        p = self.forecast
        return sum(p.calendar is None or not p.calendar.closed(p.first_day + timedelta(days=i))
                   for i in range(p.horizon))

    @property
    def full_horizon_error(self):
        if self.forecast.points and self.metrics.samples == self.scheduled_days:
            return self.metrics.observed_total_error if self.metrics.samples else Fraction(0)
        return None


def evaluate(prediction: Forecast, truth: ImportReport) -> Fold:
    if (truth.tenant_id != prediction.tenant_id or truth.as_of <= prediction.cutoff
            or zone_key(truth.business_tz) != prediction.business_timezone
            or prediction.first_day != prediction.cutoff.astimezone(truth.business_tz).date()):
        raise ValueError("Require later truth from the same tenant and business clock")
    days = tuple(prediction.first_day + timedelta(days=i) for i in range(prediction.horizon))
    if not days or prediction.points and tuple(d for d, _ in prediction.points) != days:
        raise ValueError("Forecast dates mismatch the declared horizon")
    if truth.as_of.astimezone(truth.business_tz).date() <= days[-1]:
        raise ValueError("Truth cutoff must follow the complete forecast horizon")
    if not prediction.points:
        return Fold(prediction, (), metrics((), prediction.horizon))
    observations = history(truth, prediction.sku_id, days[0], prediction.calendar)[:prediction.horizon]
    if any(o.state == "CALENDAR_CONFLICT" for o in observations):
        raise ValueError("Observed truth conflicts with the confirmed business calendar")
    observed = {o.day: o.units for o in observations}
    actuals = tuple((day, observed.get(day)) for day in days)
    pairs = tuple((p, observed[day]) for day, p in prediction.points if observed.get(day) is not None)
    return Fold(prediction, actuals, metrics(pairs, len(days) - len(pairs)))


@dataclass(frozen=True)
class Selection:
    tenant_id: str
    sku_id: str
    method: str
    version: str
    history_start: date
    horizon: int
    frozen_at: datetime
    confirmation_ref: str
    development: tuple[tuple[str, tuple[Fold, ...]], ...]
    business_timezone: str
    calendar: BusinessCalendar | None
    minimum_coverage: Fraction
    selection_rule: str


def select_on_development(snapshots: tuple[ImportReport, ...], truth: ImportReport, sku: str,
                          *, history_start: date, horizon: int, confirmation_ref: str,
                          calendar: BusinessCalendar | None = None, minimum_coverage: Fraction = Fraction(1),
                          selection_rule: Literal["HORIZON_SQUARED", "DAILY_MAE"] = "HORIZON_SQUARED") -> Selection:
    """Explicit offline release operation. Held-out outcomes are not accepted here."""
    if selection_rule not in {"HORIZON_SQUARED", "DAILY_MAE"}:
        raise ValueError("Unknown fixed development selection rule")
    if type(minimum_coverage) not in (int, Fraction) or not 0 < minimum_coverage <= 1:
        raise ValueError("Minimum open-day evaluation coverage must be in (0,1]")
    if not snapshots or not confirmation_ref.strip():
        raise ValueError("Development origins and release confirmation required")
    cutoffs = [s.as_of for s in snapshots]
    if cutoffs != sorted(set(cutoffs)) or any(s.tenant_id != truth.tenant_id for s in snapshots):
        raise ValueError("Origins must increase and belong to one tenant")
    if any(zone_key(s.business_tz) != zone_key(truth.business_tz) for s in snapshots):
        raise ValueError("Business timezone changed across origins")
    scores, evidence = [], []
    for method in METHODS:
        folds = tuple(evaluate(forecast(s, sku, history_start=history_start,
                                        horizon=horizon, method=method, calendar=calendar), truth) for s in snapshots)
        evidence.append((method, folds))
        # Every eligible method predicts the entire grid. Truth alone sets the common mask.
        if all(f.metrics.samples and f.metrics.samples >= minimum_coverage * f.scheduled_days for f in folds):
            errors = [f.metrics.observed_total_error for f in folds]
            daily_mae = sum(f.metrics.mae for f in folds)
            losses = (sum(e * e for e in errors), abs(sum(errors)), daily_mae)
            if selection_rule == "DAILY_MAE":
                losses = (daily_mae,)
            scores.append((*losses, METHODS.index(method), method))
    if not scores:
        raise ValueError("No method meets the prescribed history and development coverage requirements")
    return Selection(truth.tenant_id, sku, min(scores)[-1], VERSION, history_start, horizon,
                     truth.as_of, confirmation_ref, tuple(evidence), zone_key(truth.business_tz), calendar, minimum_coverage, selection_rule)


def held_out(selection: Selection, snapshots: tuple[ImportReport, ...], truth: ImportReport) -> tuple[Fold, ...]:
    if selection.version != VERSION or not selection.confirmation_ref.strip() or not snapshots:
        raise ValueError("Require a confirmed frozen method and held-out origins")
    cutoffs = [s.as_of for s in snapshots]
    if cutoffs != sorted(set(cutoffs)):
        raise ValueError("Held-out origins must increase")
    folds = []
    for snapshot in snapshots:
        if (snapshot.tenant_id != selection.tenant_id or snapshot.as_of < selection.frozen_at
                or zone_key(snapshot.business_tz) != selection.business_timezone
                or zone_key(truth.business_tz) != selection.business_timezone):
            raise ValueError("Held-out origin precedes freeze or changes tenant/timezone")
        folds.append(evaluate(forecast(snapshot, selection.sku_id, history_start=selection.history_start,
                                      horizon=selection.horizon, method=selection.method,
                                      calendar=selection.calendar), truth))
    return tuple(folds)
