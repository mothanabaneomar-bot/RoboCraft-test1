"""Opt-in local setup for a fresh synthetic workspace. Active workspaces never accept uploads."""
import base64
from collections import Counter
import csv
from hashlib import sha256
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4
import webbrowser
from secrets import token_urlsafe

import run_app as app
from robocraft.contracts import TABLES, columns, Severity
from robocraft_ui import import_review
from robocraft_ui.app_server import APP, make_server
from robocraft_ui.horizon import AMMAN, DURATIONS, Invalid, Period, projections, analysis_rows
from openpyxl import load_workbook

MAX_INPUT = 12 * 1024 * 1024
CSV = {name + ".csv" for name in TABLES}


def validate(report, check=None):
    pending = False
    for issue in report.issues:
        if issue.severity == Severity.INFO:
            continue
        if issue.code == "CASH_CUTOFF_UNCONFIRMED":
            pending = True
            continue
        import_review.reject(issue)
    if any(not r.value.source_ref.startswith("SYNTHETIC-") for r in report.originals):
        raise Invalid("هذه المساحة مخصصة لبيانات العرض الاصطناعية فقط.")
    check = check or app.Inputs(report, app.TERMS, app.draws(), app.MAX_AGE, app.SYNTHETIC_LIMITS,
                       app.CUTOFF + app.VALIDITY, cost_policy=app.POLICY)
    counts = Counter(r.origin.table for r in report.accepted)
    if (not check.terms_match() or not counts["offers"] or
            not any(getattr(r.value, "scenario_id", None) == app.TERMS.scenario_id for r in report.accepted)):
        raise Invalid("راجع السياسة والأولويات والأفق والسيناريو والعروض وفق قالب العرض المعتمد.")
    policy = check.budget()[0]
    if not (policy.inventory_complete and policy.obligations_complete and policy.inbound_complete):
        raise Invalid("أكّد اكتمال المخزون والوارد والالتزامات في جدول السياسة أولًا.")
    if not pending and any(r.state != "READY" for r in report.readiness if r.capability in
                           ("liquidity","scenario_profit","scenario_inventory")):
        raise Invalid("تعذّر التحقق من السيولة أو المخزون أو المساهمة المالية للسيناريو. راجع الحقول المالية ومواعيد الدفع.")
    note = " يلزم توضيح حركة الرصيد قبل الحساب." if pending else ""
    if any(i.code in ("DUPLICATE", "DUPLICATE_PURCHASE_LINE") for i in report.issues):
        note += " وُجد تكرار مطابق واحتُسب السجل مرة واحدة."
    return (f"تم تحميل {counts['items']} صنفًا و{counts['sales']} سجل مبيعات و{counts['offers']} عرضًا محليًا."
            f" المتبقي من ميزانية الشراء {policy.budget_remaining:,.3f} د.أ. المصدر: الملف المالي المستورد." + note)


def stage(files, folder, *, period=None, now=None, review=None, experiment=False, judge30=None):
    shortened = judge30 is not None and period is not None and period.days in (7, 14)
    # Direct historical test imports retain the fixture. HTTP always supplies a period.
    def inspect(path):
        if period is None:
            report = app.run(path)
            return report, validate(report)
        # Validate the complete current statement before deriving a shorter one.
        requested = Period(period.start, 30) if shortened and path == book else period
        inputs = app.dated_inputs(path, requested, now, discover=experiment and path == book)
        if experiment and path == folder and review is not None:
            review["_derived"] = inputs
        return inputs.report, validate(inputs.report, inputs)

    if (not isinstance(files, list) or len(files) not in (1, len(CSV)) or
            any(not isinstance(f, list) or len(f) != 2 or not all(type(x) is str for x in f) for f in files)):
        raise Invalid("يلزم مصنف XLSX واحد أو المجموعة الكاملة من ملفات CSV.")
    workbook = len(files) == 1 and files[0][0].lower().endswith(".xlsx")
    if shortened and (experiment or not workbook):
        raise Invalid("يتطلب تقصير الأفق مصنف التحكيم الحالي الكامل.")
    if not workbook and {name for name,_ in files} != CSV:
        raise Invalid("صيغة غير مدعومة أو ملف مفقود أو مكرر. استخدم مصنف XLSX أو أسماء CSV الأصلية.")
    total = 0
    book = folder/"source.xlsx"
    for name, encoded in files:
        raw = base64.b64decode(encoded, validate=True)
        total += len(raw)
        if not raw or total > MAX_INPUT:
            raise Invalid("راجع حجم الملفات ومحتواها. الحد 12 ميغابايت.")
        (book if workbook else folder/name).write_bytes(raw)
    if workbook:
        uploaded = sha256(raw).hexdigest()
        if shortened and uploaded != judge30:
            raise Invalid("اختر مصنف اليوم المطابق لعينة التحكيم قبل تقصير الأفق.")
        original, _ = inspect(book)
        if book.read_bytes() != raw:
            raise Invalid("تغيّر المصنف أثناء الاستيراد.")
        if experiment:
            # Fully validated at the source cutoff before selecting any subset.
            received, now = now, original.as_of
            period = Period(now.astimezone(AMMAN).date(), period.days)
            planned = analysis_rows(original, period)
        elif shortened:
            planned = analysis_rows(original, period)
        else:
            planned = original.originals
        if period is None:  # dated_inputs already checks the protected workbook
            wb = load_workbook(book, read_only=True, keep_links=False)
            try:
                if set(wb.sheetnames) != set(TABLES):
                    raise Invalid("يجب أن يضم المصنف أوراق القالب الثلاث عشرة.")
            finally:
                wb.close()
        for table in TABLES:
            with (folder/(table+".csv")).open("w", newline="", encoding="utf8") as stream:
                writer = csv.DictWriter(stream, fieldnames=columns(table))
                writer.writeheader()
                for row in planned:
                    if row.origin.table != table:
                        continue
                    raw = dict(row.raw)
                    if (experiment or shortened) and table == "policy":
                        raw.update(horizon_end=row.value.horizon_end.isoformat())
                    if (experiment or shortened) and table == "targets":
                        raw.update(due_date=row.value.due_date.isoformat(), target_units=str(row.value.target_units))
                    writer.writerow(raw)
        # Directory ingestion and refresh read *.csv only. Keep source.xlsx for local review.
    identity = app.csv_identity(folder) if workbook and experiment else None
    report, summary = inspect(folder)
    if workbook:
        def values(rows):
            return Counter((r.origin.table, r.value) for r in rows)
        if (values(planned) != values(report.originals) or
                (shortened and (values(planned) != values(report.accepted)
                                or sha256(book.read_bytes()).hexdigest() != uploaded))
                or (not experiment and not shortened and (values(original.accepted) != values(report.accepted)
                                     or original.readiness != report.readiness))):
            raise Invalid("اختلفت البيانات بعد قراءة المصنف. لم تُنشأ مساحة عمل.")
        if experiment and review is not None:
            # The initial snapshot digest covers this provenance AND the decoded derived values.
            review["experiment"] = app.workbook_evidence(book, original, report, received, period)
            if (review["experiment"]["derived_files"] != identity
                    or review["experiment"]["workbook_sha256"] != uploaded
                    or any(r.origin.digest != identity.get(r.origin.filename) for r in report.originals)):
                raise Invalid("تغيّر مصدر التجربة أو أحد جداولها أثناء التحقق.")
            review["_staged"] = (review.pop("_derived"), (folder, period, uploaded, identity))
            review["period"] = period
    if review is not None:
        proof, rows = import_review.evidence(report, period.days, folder)
        review.update(proof=proof, rows=rows)
    return summary


def intake(folder, *, label="تشغيل محلي مع محاكاة المخطّط وعروض المورد والبريد. لن يُرسل بريد حقيقي.",
           port=0, judge30=None, **settings):
    """An ephemeral bootstrap handler. After creation use the original app handler and routes."""
    server, token = make_server(None, port)
    active = server.RequestHandlerClass
    lock = Lock()
    server.application = None
    server.mail = None
    pending = None
    local = settings.get("mode", "controlled") == "controlled" and settings.get("google") is None

    def estimates(inputs):
        return [[sku, str(sum(q for _, q in prediction.points)) if prediction.points else None]
                for sku, prediction in projections(inputs).items()]

    class WithForecast(active):
        # Only installed after the local historical import. The browser remains
        # bound to this one workspace and the immutable initial revision.
        def do_GET(self):
            if self.path != "/api/import-forecast":
                return super().do_GET()
            if not self._authorized():
                return self._error(403, "ACCESS_DENIED")
            try:
                with self.host.lock:
                    inputs = self.host._current_inputs()
                    if inputs.experiment != self.host.experiment or self.host.active() is not None:
                        return self._error(409, "BUDGET_STALE")
                    result = estimates(inputs)
            except (app.Rejection, Invalid, ValueError, OSError):
                return self._error(409, "REQUEST_INVALID")
            return self._json(200, {"forecast": result})

    class Setup(active):
        static = {**active.static, "/": APP/"import.html", "/import.js": APP/"import.js"}

        def do_GET(self):
            if self.path == "/api/intake" and self._authorized():
                today = app.utcnow().astimezone(AMMAN).date()
                boundaries = [datetime.combine(today + timedelta(days=i), time(), AMMAN).isoformat()
                              for i in range(max(DURATIONS) + 1)]
                return self._json(200, {"label": label, "boundaries": boundaries, "localWorkbook": local,
                                        "schema": {t: columns(t) for t in TABLES}})
            if self.path.startswith("/api/"):
                return self._error(403, "ACCESS_DENIED")
            super().do_GET()

        def do_POST(self):
            nonlocal pending
            self.close_connection = True
            if (self.path != "/api/intake" or not self._authorized() or
                    self.headers.get("Origin") not in self.origins or
                    self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin" or
                    self.headers.get_content_type() != "application/json"):
                return self._error(403, "ACCESS_DENIED")
            if not lock.acquire(blocking=False):
                return self._error(409, "REQUEST_INVALID")
            try:
                if active.host is not None:
                    return self._error(409, "REQUEST_INVALID")
                previous, pending = pending, None
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= MAX_INPUT * 4 // 3 + 65536:
                    return self._error(400, "REQUEST_INVALID")
                body = json.loads(self.rfile.read(size).decode("utf8"))
                if isinstance(body, dict) and body.get("scope") != "independent-synthetic":
                    raise Invalid("الاستيراد متاح لتجربة اصطناعية مستقلة فقط. لا يمكن إثبات ترحيل الطلبات "
                                  "السابقة أو حسم الإرسال لصيدلية تشغيلية من ملف جديد.")
                if (not isinstance(body, dict) or set(body) - {"confirmation", "scope"} != {"files", "start", "days", "covered"}
                        or not isinstance(body["start"], str) or body["covered"] is not True):
                    raise Invalid("يلزم تأكيد تغطية بيان واحد للفترة والالتزامات دون تجديد الميزانية.")
                status, result = 200, self._stage(body, previous)
            except Invalid as exc:
                status, result = 400, {"text": str(exc)}
            except (ValueError, TypeError, OSError, app.WorkspaceError, app.Rejection, RecursionError):
                status, result = 400, {"text": "تعذرت قراءة الملفات أو إنشاء المساحة. تحقق من القالب والترميز وحالة المساحة."}
            finally:
                lock.release()
            # A client can confirm immediately upon receiving the review.
            # Finish staging cleanup and unlock before advertising it.
            return self._json(status, result)

        def _stage(self, body, previous):
            nonlocal pending
            period = Period(date.fromisoformat(body["start"]), body["days"])
            with TemporaryDirectory() as td:
                source = Path(td)/"csv"
                source.mkdir()
                review = {}
                summary = stage(body["files"], source, period=period, now=app.utcnow(), review=review,
                                experiment=local, judge30=judge30 if settings.get("mode") == "live-google" else None)
                period = review.get("period", period)
                experiment = review.get("experiment")
                proof = review["proof"]
                if "confirmation" in body:
                    if not proof or previous != (body["confirmation"], proof):
                        raise Invalid("تغيّرت البيانات أو الفترة. أعد التحقق والمراجعة.")
                elif proof:
                    pending = (token_urlsafe(24), proof)
                    return {"review": review["rows"], "challenge": pending[0],
                            "text": "تنبيه: البيانات قد تكون غير محدثة"}
                host, mail = app.build(folder, case="imported", imported=source, period=period,
                                       confirmation=proof, experiment=experiment, _staged=review.get("_staged"),
                                       **settings)
                try:
                    # Only the large historical workbook had material advisory latency.
                    defer = experiment and sum(r.origin.table == "items" for r in
                                               review["_staged"][0].report.accepted) > 60
                    forecast = None if defer else estimates(host._current_inputs())
                except Exception:
                    host.close()
                    raise
                active.host = server.application = host
                server.mail = mail
                server.RequestHandlerClass = WithForecast if defer else active
            if experiment:
                summary = (f"محاكاة اصطناعية. نهاية البيان الأصلي \u2066{experiment['source_end']}\u2069. " + summary)
            return {"text": summary, "forecast": forecast, "start": str(period.start), "end": str(period.end)}

    server.RequestHandlerClass = Setup
    return server, token


def main():
    folder = app.ROOT/"private"/"app-workspaces"/("import-"+uuid4().hex)
    server, token = intake(folder)
    url = f"http://127.0.0.1:{server.server_address[1]}/#token={token}"
    print("Workspace:", folder, flush=True)
    try:
        if not webbrowser.open(url):
            print(url, flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if server.application:
            server.application.close()


if __name__ == "__main__":
    main()
