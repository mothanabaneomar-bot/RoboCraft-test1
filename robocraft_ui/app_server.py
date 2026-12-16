"""Integrated application server for Batch 4B.2. Python standard library; loopback only.

Security:
- Binds to 127.0.0.1. Any other Host header is rejected (DNS-rebinding guard).
- A random per-launch token travels in the URL fragment, never in a request line or a log. Every /api request
  must carry it in the X-RoboCraft-Token header (constant-time comparison). The live stream is read with
  fetch() so it carries the same header; native EventSource cannot send headers, and query-string or cookie
  tokens are not used.
- State-changing requests are POST with application/json, a same-origin Origin header, a body under 4 KB and an
  exact field schema. Unknown routes return 404; there is no edit, restudy or send-anyway endpoint.
- Responses carry a strict CSP and no-store. Error bodies carry only application codes and fixed Arabic text.
- Nothing from the planner beyond allowlisted codes and plan-step names reaches the page.
"""
import hmac
import json
import re
import secrets
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from robocraft_agent.contracts import Rejection
from robocraft_ui.server import HEADERS, TYPES

HERE = Path(__file__).resolve().parent
APP, STATIC = HERE / "app", HERE / "static"
MAX_BODY = 4096
COALESCE = 0.1  # seconds: at most one state build per stream client per interval (bursts of events share one build)
TASK_ID = re.compile(r"[0-9a-f]{32}")
REF = re.compile(r"[0-9A-Za-z._-]{1,128}")
# route: (host call, exact schema, positional arguments after the task)
ROUTES = {
    "/api/task": ("start", {"goal": str}, ("goal",)),
    "/api/priorities": ("set_priorities", {"task": str, "order": list}, ("order",)),
    "/api/clarify": ("clarify_opening", {"task": str, "event": str, "choice": str}, ("event", "choice")),
    "/api/select": ("select", {"task": str, "order": str, "index": int}, ("order", "index")),
    "/api/confirm": ("confirm", {"task": str, "order": str, "recipient": str, "intent": bool}, ("order", "recipient")),
    "/api/reconcile": ("reconcile", {"task": str}, ()),
    "/api/resume": ("resume", {"task": str}, ()),
    "/api/cancel": ("cancel", {"task": str}, ()),
}
ERRORS = {
    "BUDGET_INVALID": "أدخل الحد الأقصى للطلبية الحالية بالدينار الأردني، صفرًا أو أكثر، حتى ثلاث منازل عشرية دون فواصل آلاف.",
    "BUDGET_EXCEEDED": "الحد الأقصى للطلبية الحالية يتجاوز المتبقي من ميزانية الشراء. خفّض المبلغ المدخل.",
    "BUDGET_STALE": "تغيّرت البيانات أو الميزانية. حدّث الصفحة وراجع المصدر. عند تغيّر البيان يلزم استيراده وتحليله واعتماد الطلبية الجديدة.",
    "BUDGET_BUSY": "انتظر اكتمال التقييم لتغيير السقف.",
    "BUDGET_DATA": "سياسة الشراء غير مكتملة. راجع الرصيد والاحتياطي والالتزامات والمتبقي من ميزانية الشراء.",
    "PERIOD_REFRESH_REQUIRED": "توجد طلبية محجوزة أو مرسلة. طابق الإرسال أولًا. يلزم جرد وبيان مالي محدثان يثبتان إدراج الالتزامات السابقة. تعذّر إثبات ذلك في هذه المساحة، فلا يمكن بدء شراء جديد.",
    "ACCESS_DENIED": "رُفض الطلب: افتح التطبيق من الرابط الذي طبعه الخادم على هذا الجهاز.",
    "REQUEST_INVALID": "طلب غير صالح.",
    "TASK_NOT_CURRENT": "هذه ليست المهمة الحالية. حدّث الصفحة.",
    "PURCHASE_ALREADY_ACTIVE": "توجد مهمة شراء نشطة. أنهِها أو ألغِها قبل بدء مهمة جديدة.",
    "ORDER_VERSION_CONFLICT": "تغيّرت الطلبية منذ عرضها. راجع النسخة الحالية ثم أكّد من جديد.",
    "ORDER_BLOCKED": "لا يمكن تأكيد هذه الطلبية: توجد مخاطرة مالية تمنع التأكيد.",
    "CLARIFICATION_REQUIRED": "أجب عن سؤال الرصيد الافتتاحي قبل التأكيد.",
    "CLARIFICATION_NOT_REQUIRED": "لا يوجد سؤال معلّق عن هذه الحركة.",
    "CLARIFICATION_INVALID": "إجابة غير صالحة.",
    "PRIORITY_ORDER_INVALID": "ترتيب أولويات غير صالح.",
    "RECIPIENT_DENIED": "المستلم غير معتمد.",
    "SEND_CONSENT_OR_RECIPIENT_REQUIRED": "يلزم تأكيدك الصريح والمستلم المعتمد.",
    "UNVERIFIED_ORDER_BLOCKED": "لا يمكن تأكيد نسخة غير متحقق منها.",
    "UNKNOWN_ALTERNATIVE": "هذه الطلبية البديلة غير متاحة.",
    "TERMINAL_DISPOSITION_DENIED": "لا يمكن إلغاء المهمة في حالتها الحالية.",
    "RECONCILIATION_NOT_AVAILABLE": "لا توجد عملية إرسال تحتاج مطابقة.",
    "RESUME_NOT_AVAILABLE": "لا يمكن متابعة المهمة في حالتها الحالية.",
    "DISPATCH_IN_PROGRESS": "حُجزت الطلبية للإرسال؛ لا يمكن تغيير البيانات الآن.",
    "UNRESOLVED_DISPATCH": "لا يمكن إلغاء الحجز: حالة الإرسال غير محسومة.",
    "INPUT_ROW_NOT_FOUND": "لم يُعثر على السطر المطلوب في البيانات المحلية؛ لم يُسجَّل أي تغيير.",
    "VERIFIED_DEMO_SOURCE_REQUIRED": "يلزم تحديث عروض المورد المتحقق منها قبل التأكيد.",
    "EVIDENCE_INTEGRITY_FAILURE": "تعذر التحقق من سلامة الأدلة؛ لم يُسجَّل أي تأكيد.",
    "INVALID_APPLICATION_CONTEXT": "تعذر التحقق من البيانات الحالية؛ لم يُسجَّل أي إجراء.",
    "FINANCIAL_INPUTS_STALE": "البيانات المالية قديمة؛ لم يُسجَّل أي تأكيد.",
    "GOAL_WITHOUT_CONTENT": "اكتب طلبك بكلمات أو أرقام؛ لم تُنشأ أي مهمة.",
    "SUPPLIER_SOURCE_CHANGED": "تغيّرت عروض المورد منذ إعداد هذه الطلبية؛ لم يُسجَّل تأكيد ولم يُرسل شيء. يعيد الوكيل التقييم بالعروض الجديدة، ثم راجع الطلبية الجديدة وأكّدها بنفسك.",
    "SUPPLIER_SOURCE_INVALID": "عروض المورد الحالية غير صالحة أو تحتاج إلى استيراد ومراجعة جديدين؛ لم يُسجَّل تأكيد ولم يُرسل شيء.",
    "SUPPLIER_SOURCE_UNAVAILABLE": "تعذّر التحقق من عروض المورد؛ لم يُسجَّل تأكيد ولم يُرسل شيء. حاول التأكيد لاحقًا.",
}
GENERIC = "رفض التطبيق الطلب؛ لم يُسجَّل أي إجراء."
ERRORS["STUDY_UNAVAILABLE"] = "تعذّرت المقارنة أو سبق تسجيل قرارك. راجع النتيجة الأصلية وحالة البيانات."
DONE = {
    ("budget_choice", "selected"): "طُبّق السقف البديل باختيارك. راجع النسخة الجديدة قبل أي تأكيد أو إرسال.",
    ("budget_choice", "kept"): "احتفظت بالنتيجة الأصلية.",
    ("budget_choice", "declined"): "بقيت ميزانيتك الحالية دون تحليل إضافي.",
    "set_budget": "تم التحقق من الميزانية. أي تغيير يلغي الاعتماد السابق ويستلزم تقييمًا جديدًا.",
    "start": "بدأت المهمة.", "set_priorities": "سُجّل ترتيبك الجديد وطُلب تقييم جديد به. تظهر هنا الطلبيات المحسوبة به عند اكتمال الحساب.",
    "clarify_objective": "سُجّلت إجابتك لمتابعة المهمة نفسها.",
    "clarify_opening": "سُجّلت إجابتك وطُلب من الوكيل إعادة التحقق والحساب.", "resume": "طُلبت متابعة المهمة من آخر نقطة محفوظة.",
    "select": "اخترت هذه الطلبية وتحقق التطبيق منها. راجعها ثم أكّدها بنفسك.", "cancel": "أُلغيت المهمة.",
    ("confirm", "ACCEPTED"): "سُجّل تأكيدك وقُبل الإرسال.",
    ("confirm", "UNCERTAIN"): "سُجّل تأكيدك، لكن نتيجة الإرسال غير محسومة؛ لن يُعاد الإرسال تلقائيًا. استخدم «مطابقة حالة الإرسال».",
    ("confirm", "FAILED"): "سُجّل تأكيدك، لكن الإرسال فشل قبل التسليم.",
    ("reconcile", "RECEIVED"): "تأكد استلام الطلبية.",
    ("reconcile", "ACCEPTED"): "لم يتأكد الاستلام بعد؛ لم يُعَد الإرسال.",
    ("reconcile", "UNCERTAIN"): "ما زال الإرسال غير محسوم؛ لم يُعَد الإرسال.",
}


def files():
    found = {"/finance-copy.js": STATIC / "finance-copy.js",
             "/amman.js": STATIC / "amman.js", "/": APP / "index.html", "/app.js": APP / "app.js", "/app.css": STATIC / "app.css",
             "/favicon.svg": STATIC / "favicon.svg"}
    for font in (STATIC / "fonts").glob("*"):
        if font.suffix in TYPES:
            found["/fonts/" + font.name] = font
    return found


def validate(body, schema):
    if type(body) is not dict or set(body) != set(schema) or any(type(body[k]) is not t for k, t in schema.items()):
        raise ValueError
    if "task" in body and not TASK_ID.fullmatch(body["task"]):
        raise ValueError
    if "order" in schema and schema["order"] is str and not REF.fullmatch(body["order"]):
        raise ValueError
    if "goal" in body and not 1 <= len(body["goal"].strip()) <= 2048:
        raise ValueError
    if "intent" in body and body["intent"] is not True:
        raise ValueError
    if "index" in body and not 0 <= body["index"] < 64:
        raise ValueError
    return body


class Handler(BaseHTTPRequestHandler):
    server_version = "RoboCraft"
    sys_version = ""
    host = None
    token = ""
    hosts = frozenset()
    origins = frozenset()
    static = {}

    def log_message(self, fmt, *args):  # no request logging
        pass

    def _send(self, status, body=b"", ctype="application/json; charset=utf-8"):
        self.send_response(status)
        for k, v in HEADERS.items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, value):
        self._send(status, json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":")).encode("utf-8"))

    def _error(self, status, code):
        self._json(status, {"error": code, "text": ERRORS.get(code, GENERIC)})

    def _authorized(self):
        if self.headers.get("Host") not in self.hosts:
            return False
        given = self.headers.get("X-RoboCraft-Token", "")
        return hmac.compare_digest(given.encode(), self.token.encode())

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if not path.startswith("/api/"):
            if self.headers.get("Host") not in self.hosts:
                return self._send(HTTPStatus.FORBIDDEN, b"", "text/plain")
            target = self.static.get(path)
            if target is None:
                return self._send(HTTPStatus.NOT_FOUND, b"", "text/plain")
            return self._send(HTTPStatus.OK, target.read_bytes(), TYPES[target.suffix])
        if not self._authorized():
            return self._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED")
        if path == "/api/state":
            return self._json(HTTPStatus.OK, self.host.state(meta=True))
        if path == "/api/stream":
            return self._stream()
        return self._error(HTTPStatus.NOT_FOUND, "REQUEST_INVALID")

    def _stream(self):
        """Full-state updates keyed by the persisted event sequence. Replaying a state cannot duplicate entries."""
        try:
            last = int(self.headers.get("Last-Event-ID") or -1)
        except ValueError:
            last = -1
        self.send_response(HTTPStatus.OK)
        for k, v in HEADERS.items():
            self.send_header(k, v)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.end_headers()
        version, built = None, 0.0
        try:
            while True:
                current = self.host.wait(version, 15) if version is not None else self.host.version
                if current == version:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                gap = COALESCE - (time.monotonic() - built)
                if gap > 0:
                    time.sleep(gap)  # later notifications in this window are included in the same build
                # The first message after connecting is the current state, not a delivered event: no event time.
                event_at = None if version is None else self.host.first_after(version)
                version = self.host.version
                state = self.host.state()
                state["event_at"] = event_at  # earliest event in this message, for delivery latency
                built = time.monotonic()
                if state["seq"] < last:
                    continue
                last = state["seq"]
                data = json.dumps(state, ensure_ascii=False, default=str, separators=(",", ":"))
                self.wfile.write(f"id: {state['seq']}\ndata: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def _body(self):
        """Read the whole declared body before any answer (an unread body makes Windows reset the connection).
        Returns None for a missing, invalid or oversized body; very large bodies are not read and the connection closes."""
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if not 0 <= size <= 16 * MAX_BODY:
            self.close_connection = True
            return None
        data = self.rfile.read(size)
        return data if 0 < size <= MAX_BODY else None

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        raw = self._body()
        if not self._authorized() or self.headers.get("Origin") not in self.origins or \
                self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            return self._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED")
        route = ROUTES.get(path)
        if route is None:
            return self._error(HTTPStatus.NOT_FOUND, "REQUEST_INVALID")
        try:
            if not (self.headers.get("Content-Type") or "").startswith("application/json") or raw is None:
                raise ValueError
            data = json.loads(raw.decode("utf-8"))
            if path == "/api/clarify" and isinstance(data, dict) and "answer" in data:
                route = ("clarify_objective", {"task": str, "question": str, "answer": str}, ("question", "answer"))
            if path == "/api/task" and isinstance(data, dict) and "mode" in data:
                fields = {"mode": str, "amount": str, "snapshot": str}
                route = (("set_budget", {"task": str, **fields}, tuple(fields)) if "task" in data
                         else ("start", {"goal": str, **fields}, ()))
            if path == "/api/task" and isinstance(data, dict) and "study" in data:
                route = ("budget_choice", {"task": str, "order": str, "study": str, "ref": str},
                         ("order", "study", "ref"))
            body = validate(data, route[1])
        except (ValueError, UnicodeDecodeError):
            return self._error(HTTPStatus.BAD_REQUEST, "REQUEST_INVALID")
        method, _, params = route
        try:
            if method == "start":
                return self._json(HTTPStatus.OK, {"task": self.host.start(**body), "text": DONE["start"]})
            if body["task"] != self.host.active():
                raise Rejection("TASK_NOT_CURRENT")
            # "intent" was validated as an explicit True above; the host always records intent_to_send=True.
            result = getattr(self.host, method)(body["task"], *(body[k] for k in params))
            text = DONE.get((method, result)) or DONE.get(method, "")
            if method == "confirm" and not self.host.real_integrations:
                text += " محاكاة محلية: لم يغادر أي شيء هذا الجهاز."
            return self._json(HTTPStatus.OK, {"result": result, "text": text})
        except Rejection as exc:
            return self._error(HTTPStatus.CONFLICT, exc.code)
        except ValueError:
            return self._error(HTTPStatus.BAD_REQUEST, "REQUEST_INVALID")

    def _deny(self):
        self._body()  # read any body first, as for POST: answering over unread data makes Windows reset the connection
        self.close_connection = True
        self._error(HTTPStatus.METHOD_NOT_ALLOWED, "REQUEST_INVALID")

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = _deny


def make_server(host, port=0, token=None):
    """Returns (server, token). Each server has its own handler class, token and host allowlist."""
    token = token or secrets.token_urlsafe(32)
    handler = type("AppHandler", (Handler,), {"host": host, "token": token, "static": files()})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    server.daemon_threads = True
    actual = server.server_address[1]
    handler.hosts = frozenset({f"127.0.0.1:{actual}", f"localhost:{actual}"})
    handler.origins = frozenset({f"http://127.0.0.1:{actual}", f"http://localhost:{actual}"})
    return server, token
