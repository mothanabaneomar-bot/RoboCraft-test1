"""Service dates for new local synthetic imports. Never change a statement or extend its coverage."""
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from robocraft.contracts import Policy, Sale, Scenario, Target
from robocraft.forecast import forecast

try:
    AMMAN = ZoneInfo("Asia/Amman")
except ZoneInfoNotFoundError:
    # Windows reference environment. Intake also checks the civil boundaries with Intl.
    AMMAN = timezone(timedelta(hours=3), "Asia/Amman")

DURATIONS = (7, 14, 30)


class Invalid(ValueError):
    """Safe Arabic copy only, never echo the contents of an imported cell."""


def statement(report):
    policies = [row.value for row in report.originals if isinstance(row.value, Policy)]
    if len(policies) != 1:
        raise Invalid("راجع تكرار المعرّف في policy. يلزم بيان مالي واحد معتمد يغطي فترة التحليل كاملة.")
    return policies[0]


def source_period(report, received, days):
    """Only the local simulator may use a workbook's own reference day."""
    policy = statement(report)
    first = policy.as_of.astimezone(AMMAN).date()
    count = (policy.horizon_end - first).days + 1
    if policy.as_of > received:
        raise Invalid("وقت القطع المالي في policy.as_of مستقبلي. لا يمكن استخدامه حتى في تجربة اصطناعية.")
    if count < days:
        raise Invalid(f"تغطية البيان غير كافية ({count} من {days}). يلزم بيان وطلب يومي يغطيان الفترة المطلوبة.")
    if count != days and count != 30:
        raise Invalid("لاختصار الفترة استخدم مصنفًا شاملاً لثلاثين يومًا، أو اختر مدة البيان نفسه.")
    return Period(first, count), policy.as_of.astimezone(UTC)


def analysis_rows(report, period):
    """Only flat SERVICE summaries derived from the imported scenario may be shortened."""
    end = period.end
    statement_end = statement(report).horizon_end
    if end == statement_end:
        return report.originals
    totals, selected, dates = {}, {}, set()
    for row in report.originals:
        v = row.value
        if isinstance(v, Scenario):
            if (v.sku_id, v.demand_date) in dates:
                raise Invalid("راجع تكرار الطلب اليومي قبل اختصار الفترة.")
            dates.add((v.sku_id, v.demand_date))
            if v.scenario_id != "SCN-DEMO":
                raise Invalid("يتطلب تقصير الأفق سيناريو SCN-DEMO واحدًا. اختر المدة الكاملة.")
            totals[v.sku_id] = totals.get(v.sku_id, 0) + v.expected_units
            if v.demand_date <= end:
                selected[v.sku_id] = selected.get(v.sku_id, 0) + v.expected_units
    rows, seen = [], set()
    for row in report.originals:
        v = row.value
        if isinstance(v, Scenario) and v.demand_date > end:
            continue
        if isinstance(v, Policy):
            v = replace(v, horizon_end=end)
        if isinstance(v, Target):
            if (v.sku_id in seen or v.target_kind != "SERVICE" or v.hard_min_units != 0
                    or v.due_date != statement_end or v.target_units != totals.get(v.sku_id)
                    or v.sku_id not in selected):
                raise Invalid("لا يمكن تقصير هدف ملزم أو غير مطابق. راجع targets ومجموع طلب الصنف أو اختر 30 يومًا.")
            seen.add(v.sku_id)
            v = replace(v, due_date=end, target_units=selected[v.sku_id])
        rows.append(row if v is row.value else replace(row, value=v))
    if seen != set(totals):
        raise Invalid("لا تتطابق أصناف السيناريو والأهداف. راجع التغطية قبل تقصير الفترة.")
    return rows


@dataclass(frozen=True)
class Period:
    start: date
    days: int

    def __post_init__(self):
        if type(self.days) is not int or self.days not in DURATIONS or type(self.start) is not date:
            raise Invalid("اختر مدة 7 أو 14 أو 30 يومًا.")

    @property
    def end(self):
        return self.start + timedelta(days=self.days - 1)

    def draws(self):
        # Retain the reviewed demo draw at noon UTC, one per local service day.
        return {day: datetime.combine(day, time(12), UTC)
                for day in (self.start + timedelta(days=i) for i in range(self.days))}

    def expiry(self, cutoff, validity):
        tomorrow = datetime.combine(self.start + timedelta(days=1), time(), AMMAN)
        return min(cutoff + validity, tomorrow.astimezone(UTC))

    def check(self, report, now):
        p = statement(report)
        if p.as_of > now:
            raise Invalid("وقت القطع المالي في policy.as_of مستقبلي بتوقيت عمّان.")
        if now.astimezone(AMMAN).date() != self.start or p.as_of.astimezone(AMMAN).date() != self.start:
            raise Invalid("يلزم لهذا المسار بيان ساري بتاريخ اليوم في عمّان. البيانات التاريخية للمصنفات الاصطناعية في المحاكاة المحلية فقط.")
        if p.as_of > self.draws()[self.start]:
            raise Invalid("وقت القطع يلي موعد السحب اليومي المعتمد للعرض. لا يمكن حساب اليوم الأول.")
        if p.horizon_end != self.end:
            raise Invalid(f"نهاية البيان policy.horizon_end هي {p.horizon_end} والمطلوب {self.end}. "
                          "اختر المدة المطابقة أو ارفع بيانًا وسيناريو طلب يغطيان المدة المختارة. لا تمديد تلقائي للميزانية.")
        if not p.obligations_complete:
            raise Invalid("policy.obligations_complete — يلزم بيان يغطي الالتزامات حتى آخر استحقاق.")
        return p.as_of.astimezone(UTC)

    def bind(self, inputs, now, validity):
        report = inputs.report
        cutoff = self.check(report, now)
        terms = replace(inputs.terms, horizon_days=self.days)
        if report.as_of != cutoff or report.business_tz != AMMAN:
            raise Invalid("تغيّر تاريخ القطع أو منطقة العمل.")
        scope = {r.value.sku_id for r in report.accepted if isinstance(r.value, Target)}
        demand = {(r.value.sku_id, r.value.demand_date) for r in report.accepted
                  if isinstance(r.value, Scenario) and r.value.scenario_id == terms.scenario_id}
        draws = self.draws()
        if not scope or any((sku, day) not in demand for sku in scope for day in draws):
            raise Invalid("يلزم سيناريو طلب مستورد لكل صنف مستهدف في كل يوم. لا يُفترض أن الطلب المفقود صفر.")
        for row in report.accepted:
            if row.origin.table in ("policy", "lots") and (
                    not row.value.effective_at or row.value.effective_at.astimezone(AMMAN).date() != self.start):
                raise Invalid("يلزم أن يسري البيان والجرد في اليوم نفسه الذي يقع فيه وقت القطع بتوقيت عمّان.")
        bound = replace(inputs, terms=terms, draw_at=draws, valid_until=self.expiry(cutoff, validity))
        if not bound.current(now):
            raise Invalid("انتهت صلاحية البيانات أو عروض الموردين. استورد بيانات سارية.")
        return bound


def projections(inputs):
    """Descriptive historical forecast only. Never round it into a purchase scenario."""
    report = inputs.report
    scope = sorted({r.value.sku_id for r in report.accepted if isinstance(r.value, Target)})
    first = min((r.value.sales_date for r in report.accepted if isinstance(r.value, Sale)), default=None)
    if not first or first >= report.as_of.astimezone(AMMAN).date():
        return {}
    return {sku: forecast(report, sku, history_start=first, horizon=inputs.terms.horizon_days,
                          method="historical") for sku in scope}
