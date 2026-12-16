"""Local intake diagnostics and evidence. Never interpret a cell as markup or instructions."""
from hashlib import sha256
import json

from robocraft.contracts import TABLES, Severity, columns
from .horizon import AMMAN, Invalid


REASONS = {
    "INVALID_FILE": "الملف تالف أو غير آمن أو بصيغة غير مدعومة",
    "UNKNOWN_TABLE": "اسم الورقة لا يطابق القالب",
    "HEADER": "عنوان عمود مفقود أو مكرر أو غير معتمد. طابق أسماء الأعمدة مع القالب",
    "ROW_WIDTH": "عدد الخانات لا يطابق عدد الأعمدة",
    "MISSING_FIELD": "حقل إلزامي مفقود. يلزم لإثبات السجل ولا يُفترض أنه صفر",
    "INVALID_FIELD": "نوع القيمة أو تنسيقها غير صالح. أدخل قيمة مباشرة حسب القالب دون معادلة",
    "NEGATIVE": "قيمة سالبة غير مسموحة",
    "CURRENCY": "تحقق من العملة المعتمدة",
    "FRACTIONAL_FILS": "المبلغ يتضمن كسر فلس",
    "PRICE_PRECISION": "دقة السعر لا تطابق شروط المورد",
    "SOURCE_CONFLICT": "المعرّف مكرر ببيانات متعارضة",
    "CASH_IDENTITY_CONFLICT": "تعارض في معرّف الحركة أو الالتزام",
    "PURCHASE_LINE_CONFLICT": "تعارض في معرّف بند الشراء",
    "UNKNOWN_SKU": "معرّف الصنف غير موجود في items",
    "UNKNOWN_TERMS": "شروط المورد غير موجودة في supplier_terms",
    "UNKNOWN_LOT": "رقم التشغيلة غير موجود في lots",
    "MISSING_PAYMENTS": "يلزم جدول استحقاقات الدفع",
    "PAYMENT_TOTAL": "مجموع نسب الأقساط غير مكتمل أو زائد",
    "STOCK_PARTITION": "كميات المخزون المحجوز والتالف والمعزول لا تتسق مع الرصيد",
    "EXPIRED_QUOTE": "انتهت صلاحية العرض",
    "STALE": "تجاوز السجل مدة الصلاحية المعتمدة",
    "TENANT_MISMATCH": "السجل لا يخص مساحة العرض",
}
DATES = {"MISSING_TIME", "FUTURE_SOURCE", "OUTSIDE_HORIZON", "FUTURE_STOCK", "FUTURE_SALE",
         "OFFER_TIMING", "PAST_PAYMENT", "PAST_CASH_EVENT", "SHELF_LIFE", "HORIZON", "LATE_EVIDENCE"}


def reject(issue):
    code = issue.code
    reason = REASONS.get(code, "التاريخ مفقود أو غير متسق مع وقت القطع أو أفق البيان"
                        if code in DATES else "راجع اتساق القيمة مع السجلات المرتبطة")
    loc = next((o for o in issue.origins if o.table in TABLES), None)
    where = f"{loc.table}، صف {loc.row}" if loc else "الملف"
    if loc and issue.field in columns(loc.table):
        where += "، " + issue.field
    if loc and code == "HEADER":
        reason += " (" + ", ".join(columns(loc.table)) + ")"
    if loc and loc.table in ("cash_events", "installments") and code == "MISSING_FIELD":
        reason += ". يجب تحديد مبلغ الالتزام ومواعيد السداد، ولا يكفي الإجمالي"
    raise Invalid(f"{where} — {reason} ({code}). صحّح الملف وأعد استيراده.")


def diagnostics(report, *, probe=False):
    # Discovery uses the current clock, so only decoding issues are meaningful there.
    for i in report.issues:
        if i.code in ("INVALID_FILE", "HEADER", "UNKNOWN_TABLE", "ROW_WIDTH", "MISSING_FIELD", "INVALID_FIELD"):
            reject(i)
    if probe:
        return
    for i in report.issues:
        if i.severity != Severity.INFO and i.code != "CASH_CUTOFF_UNCONFIRMED":
            reject(i)
    for row in report.accepted:
        table, v = row.origin.table, row.value
        fields = ()
        if table == "items":
            fields = ("net_sale_unit", "variable_sale_unit")
        elif ((table == "lots" and v.on_hand) or (table == "inbound" and v.status == "CONFIRMED"
                                                and v.ordered_units > v.cancelled_units + v.received_units)):
            fields = ("unit_book_cost",)
        for field in fields:
            if getattr(v, field) is None:
                raise Invalid(f"{table}، صف {row.origin.row}، {field} — قيمة مفقودة لحساب المساهمة. صحّح الملف.")


def older(report):
    day = report.as_of.astimezone(AMMAN).date()
    for row in report.accepted:
        if row.origin.table != "sales" and row.value.effective_at:
            stamp = row.value.effective_at.astimezone(AMMAN)
            if stamp.date() < day:
                yield row, stamp, (day - stamp.date()).days


def fingerprint(rows):
    return sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def old_offers(report):
    return fingerprint([dict(row.raw) for row, _, _ in older(report) if row.origin.table == "offers"])


def evidence(report, days, folder):
    rows = [dict(table=r.origin.table, row=r.origin.row, date=dt.isoformat(), age=age, values=dict(r.raw))
            for r, dt, age in older(report)]
    if not rows:
        return None, []
    if any(i.code == "CASH_CUTOFF_UNCONFIRMED" for i in report.issues):
        raise Invalid("يلزم حسم حركة الافتتاح في cash_events قبل تأكيد السجلات القديمة. صحّح الملف أولًا.")
    files = [folder/"source.xlsx"] if (folder/"source.xlsx").exists() else sorted(folder.glob("*.csv"))
    return dict(files={p.name: sha256(p.read_bytes()).hexdigest() for p in files},
                cutoff=report.as_of.isoformat(), days=days, zone=str(AMMAN),
                reviewed=fingerprint(rows), offers=old_offers(report)), rows
