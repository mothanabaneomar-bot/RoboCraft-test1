"""Integrated application host for Batch 4B.2. One Application, one agent loop thread, store-backed views.

Boundaries:
- The planner alone proposes plans and actions. Guard C checks them; the Application executes them.
  The host never selects a tool: it starts, resumes and stops the agent and forwards human decisions.
- Human decisions go only through the existing application contracts:
  - priorities and opening-cash answers republish the snapshot (the existing invalidation rules apply);
  - Application.answer records a resolved clarification;
  - select_alternative, approve, reserve_dispatch and external.send keep their own checks.
- Views are rebuilt from the SQLite store (tasks, evidence, events, deliveries), never from browser state.
"""
import asyncio
from collections import deque
from contextlib import contextmanager, nullcontext
import csv
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time

from robocraft import load_inputs
from robocraft_agent.contracts import OBJECTIVE_SCOPE, OBJECTIVE_UNSUPPORTED, Rejection
from robocraft_agent.google_demo import GoogleFailure
from robocraft_agent.durable import DurableAgent
from robocraft_agent.encoding import load
from robocraft_agent.session import Status
from robocraft_agent.storage import Store
from robocraft_agent import budget_study
from robocraft_ui.interpretation import budget_comparison, interpret
from robocraft_ui.horizon import AMMAN
from robocraft_ui.present import decision, plain, short, step_text, when
from robocraft_ui.viewmodel import (BOUND_TEXT, BUDGET_LABELS, PRIORITIES, SIMPLE_ACTIONS, SIMPLE_RESULTS, TASK_STATES, TIMELINE_WORDS, TOOLS,
                                    audit_metrics, dispatch_state, duration, money, status, timeline)

PRIORITY_CODES = frozenset(PRIORITIES)
META = {"tools": TOOLS, "priorities": PRIORITIES,
        "wording": {"task": TASK_STATES, "actions": SIMPLE_ACTIONS, "results": SIMPLE_RESULTS, "timeline": TIMELINE_WORDS}}


def json_copy(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))
CHOICES = {"before": "false", "after": "true"}  # قبل الدفع / بعد الدفع; "unsure" changes nothing
SIMULATED = {
    "ACCEPTED": ("محاكاة: قُبلت", "قبلت خدمة الإرسال الطلبية في محاكاة محلية؛ لم يُرسل أي شيء فعليًا"),
    "UNCERTAIN": ("محاكاة: غير محسوم", "حالة الإرسال غير محسومة في المحاكاة المحلية؛ لا إعادة إرسال تلقائية"),
    "RECEIVED": ("محاكاة: تأكد الاستلام", "تأكد الاستلام في المحاكاة المحلية؛ لم يُرسل أي شيء فعليًا"),
    "FAILED": ("محاكاة: فشل الإرسال", "فشل الإرسال قبل التسليم في المحاكاة المحلية"),
}
# Human changes to financial inputs are refused once a dispatch identity is reserved (application rule).
OPEN = ("planning", "pending", "edited", "approved")
# Statuses a restart may resume without a human: waiting tasks only revalidate; a provider outage needs the pharmacist.
AUTO_RESUME = ("ready", "revalidation_required", "waiting_for_human")
ISSUES = {
    "FINANCIAL_INPUTS_INCOMPLETE": "البيانات المالية غير مكتملة، ويلزم توضيح منك قبل أي حساب مالي.",
    "SHEET_REFRESH_REQUIRED": "تعارضت أسعار عروض المورد مع البيانات المحلية، ويلزم تحديثها من المصدر قبل المتابعة.",
}
OPENING_STATES = {True: ("included", "محسوبة في الرصيد الافتتاحي"), False: ("not_included", "غير محسوبة في الرصيد الافتتاحي"),
                  None: ("unknown", "غير معروف: لم يُحدَّد إن كانت محسوبة في الرصيد الافتتاحي")}
# The three execution modes (Batch 4C.2-A). A workspace keeps one mode for its whole life (the launcher refuses to reopen
# it in another), so every external call recorded in it went through the integrations named here.
#   planner: "controlled" = local test wire under the real GeminiPlanner adapter (not a model); "gemini" = live Gemini;
#   "openrouter" = one allowlisted model through OpenRouter (paid, capped by the spending ledger; added 10 December 2026);
#   "failover" = live Gemini primary with the approved paid OpenRouter fallbacks, at most one transition per task
#   (robocraft_agent/failover.py; added 11 December 2026).
#   integrations: "simulated" = the Batch 3 HTTP double (nothing leaves the computer); "google" = the reviewed Batch 3
#   GoogleDemo adapter over real Google Sheets (read only) and Gmail (send to the configured test recipient only).
LIVE_PRIVACY = "يُرسل نص الهدف كما كتبته إلى خدمة الذكاء الاصطناعي، فلا تكتب بيانات شخصية أو أسماء مرضى."
MODES = {
    "controlled": {"planner": "controlled", "integrations": "simulated", "label": "تشغيل محلي مضبوط",
                   "privacy": "في هذا التشغيل المحلي لا يغادر نص الهدف هذا الجهاز. لا تكتب بيانات شخصية أو أسماء مرضى.",
                   "text": "الوكيل وفحص الأمان والحسابات المالية حقيقية، أما ردود المخطط فمن مزوّد اختبار محلي وليس نموذج ذكاء اصطناعي. "
                           "بيانات اصطناعية، وعروض المورد والإرسال محاكاة محلية لا تغادر هذا الجهاز."},
    "live": {"planner": "gemini", "integrations": "simulated", "label": "مخطط حي وأدوات محاكاة", "privacy": LIVE_PRIVACY,
             "text": "يخطط الوكيل عبر خدمة الذكاء الاصطناعي المعتمدة (التفاصيل في «سجل عمل الوكيل»). أما عروض المورد والإرسال "
                     "فمحاكاة محلية لا تغادر هذا الجهاز: لا اتصال بـ Google Sheets أو Gmail."},
    "openrouter": {"planner": "openrouter", "integrations": "simulated", "label": "مخطط حي عبر OpenRouter وأدوات محاكاة",
                   "privacy": LIVE_PRIVACY,
                   "text": "يخطط الوكيل عبر نموذج ذكاء اصطناعي واحد معتمد من خلال OpenRouter، بتكلفة مدفوعة ضمن حد إنفاق معتمد "
                           "(التفاصيل في «سجل عمل الوكيل»). أما عروض المورد والإرسال فمحاكاة محلية لا تغادر هذا الجهاز: "
                           "لا اتصال بـ Google Sheets أو Gmail."},
    "failover": {"planner": "failover", "integrations": "simulated", "label": "مخطط حي مع نموذج بديل وأدوات محاكاة",
                 "privacy": LIVE_PRIVACY,
                 "text": "يخطط الوكيل عبر Gemini 3.5 Flash-Lite المجاني. إذا تعذّر الوصول إليه انتقلت المهمة مرة واحدة إلى "
                         "نموذج بديل مدفوع عبر OpenRouter ضمن حد إنفاق معتمد (التفاصيل في «سجل عمل الوكيل»). أما عروض "
                         "المورد والإرسال فمحاكاة محلية لا تغادر هذا الجهاز: لا اتصال بـ Google Sheets أو Gmail."},
    "failover-google": {"planner": "failover", "integrations": "google", "label": "مخطط حي مع نموذج بديل وأدوات Google حقيقية",
                        "privacy": LIVE_PRIVACY,
                        "text": "يخطط الوكيل عبر Gemini 3.5 Flash-Lite المجاني، وتنتقل المهمة مرة واحدة عند تعذّره إلى نموذج "
                                "بديل مدفوع عبر OpenRouter ضمن حد إنفاق معتمد. تُقرأ عروض المورد فعليًا من Google Sheets، ولا "
                                "تُرسل الطلبية فعليًا عبر Gmail إلا بعد تأكيدك، وإلى المستلم التجريبي المعتمد وحده. بيانات اصطناعية فقط."},
    "live-google": {"planner": "gemini", "integrations": "google", "label": "مخطط حي وأدوات Google حقيقية", "privacy": LIVE_PRIVACY,
                    "text": "يخطط الوكيل عبر خدمة الذكاء الاصطناعي المعتمدة. تُقرأ عروض المورد فعليًا من Google Sheets، "
                            "ولا تُرسل الطلبية فعليًا عبر Gmail إلا بعد تأكيدك، وإلى المستلم التجريبي المعتمد وحده. بيانات اصطناعية فقط."},
}
INTEGRATIONS = {"simulated": "بدائل محاكاة محلية لـ Google Sheets وGmail؛ لا اتصال خارجي",
                "google": "Google Sheets (قراءة فقط) وGmail (إرسال إلى المستلم التجريبي المعتمد وحده) فعليًا"}
SIMULATED_NOTE = " الإرسال في هذا التشغيل محاكاة محلية؛ لا يغادر أي شيء هذا الجهاز."
PHASES = {
    "planning": ("neutral", "قيد التجهيز"), "pending": ("neutral", "بانتظار تأكيدك"),
    "edited": ("warning", "تحتاج تحققًا جديدًا"), "approved": ("verified", "معتمدة، لم تُرسل"),
    "reserved": ("warning", "محجوزة للإرسال"), "uncertain": ("warning", "الإرسال بانتظار المطابقة"),
    "stopped": ("neutral", "مغلقة"), "cancelled": ("neutral", "أُلغيت"),
}


class LocalStore(Store):
    """The reviewed store, with this process's transactions taken one at a time.

    SQLite's rollback journal lets a writer's commit collide with a concurrent reader; the loser then sleeps in
    SQLite's busy back-off (milliseconds, at the operating system's timer granularity). The live view reads the store
    while the agent writes it, and those sleeps were measured as most of the monitoring overhead. Serializing the
    process's own transactions removes the collisions; every transaction is short, and the store is unchanged."""

    def __init__(self, path):
        self._gate = threading.RLock()  # before the base constructor, which creates the schema in a transaction
        super().__init__(path)

    @contextmanager
    def transaction(self, *, write=False):
        with self._gate, super().transaction(write=write) as db:
            yield db


class ObservedAgent(DurableAgent):
    """Signals the host after each event is persisted. No I/O beyond the existing checkpoint write."""

    def __init__(self, app, planner, notify, **limits):
        super().__init__(app, planner, **limits)
        self.notify = notify

    def _event(self, t, kind, **details):
        super()._event(t, kind, **details)
        self.notify()


class Host:
    def __init__(self, app, planner_for, *, inputs_dir, recipient, mode, config, limits=None):
        """planner_for(goal) returns the planner for one task; the host attests that task's own goal."""
        if mode not in MODES:
            raise ValueError("unknown execution mode")
        self.app, self.planner_for, self.recipient, self.mode = app, planner_for, recipient, mode
        self.dated_import = False
        self.experiment = None
        self.import_review = None
        self.real_integrations = MODES[mode]["integrations"] == "google"
        self.inputs_dir, self.config, self.limits = Path(inputs_dir), config, limits or {}
        self.cond = threading.Condition()
        self.version, self.notified_at = 0, time.time()
        self.stamps = deque(maxlen=4096)  # (version, time) of recent notifications, for delivery latency
        self.agents, self.futures = {}, {}
        # Single runner per task, without lost requests: `runner` holds the ownership token of each task's active run.
        # A scheduling request that arrives while that run is active is recorded in `again`, and the run makes one
        # more pass before it ends. Both are guarded by schedule_lock.
        self.runner, self.again = {}, set()
        self.schedule_lock = threading.Lock()
        self.cache = {}  # immutable records and views keyed by content reference
        self.events = {}  # decoded events per task, in sequence order (events are immutable)
        self.cache_lock = threading.Lock()
        self.comparison_lock = threading.Lock()
        # True while a human change (new task, priorities, answer, resume) is applied and the agent not yet scheduled.
        # The agent notifies on every persisted event, also inside these windows: views must show the task as busy,
        # never as idle, resumable or stopped.
        self.pending = False
        self.lock = threading.RLock()  # one human state change at a time
        self.loop = asyncio.new_event_loop()
        self.closing = False
        self.thread = threading.Thread(target=self._run_loop, name="robocraft-agent", daemon=True)
        self.thread.start()

    # ---------- signalling ----------
    def notify(self):
        with self.cond:
            self.version += 1
            self.notified_at = time.time()
            self.stamps.append((self.version, self.notified_at))
            self.cond.notify_all()

    def first_after(self, version):
        """Time of the earliest notification after `version`: the oldest event a coalesced message delivers."""
        with self.cond:
            return next((at for v, at in self.stamps if v > version), None)

    def wait(self, version, timeout):
        """Block until the host version moves past `version` or the timeout passes. Returns the current version."""
        with self.cond:
            self.cond.wait_for(lambda: self.version != version, timeout)
            return self.version

    def _run_loop(self):
        self.loop.run_forever()
        # A concurrent Future can already report cancelled while drive is still unwinding.
        # This loop belongs exclusively to this host. Drain on its owning thread before close.
        pending = asyncio.all_tasks(self.loop)
        for task in pending:
            if not task.cancelling():
                task.cancel()
        if pending:
            self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        self.loop.close()
        with self.lock:
            self._release_workspace()

    def _release_workspace(self):
        """Launcher hosts own a workspace lock and clock until all work has retired."""

    def _accepting(self):
        if self.closing:
            raise Rejection("HOST_CLOSING")

    def close(self):
        with self.schedule_lock:
            if not self.closing:
                self.closing = True
                for future in list(self.futures.values()):
                    future.cancel()
                self.loop.call_soon_threadsafe(self.loop.stop)
        # A blocked synchronous operation retains ownership of its workspace until it exits.
        if threading.current_thread() is not self.thread:
            self.thread.join(5)
            if self.thread.is_alive():
                raise TimeoutError("HOST_SHUTDOWN_PENDING")

    # ---------- agent lifecycle (all agent access happens on the loop thread) ----------
    def _call(self, fn, timeout=60):
        async def run():
            return fn()
        with self.schedule_lock:
            self._accepting()
            future = asyncio.run_coroutine_threadsafe(run(), self.loop)
        return future.result(timeout)

    def _agent(self, key, goal):
        if key not in self.agents:
            self.agents[key] = ObservedAgent(self.app, self.planner_for(goal), self.notify, **self.limits)
        return self.agents[key]

    def _schedule(self, key):
        """Run or resume the agent while the task is in the planning phase. Never two runs of one task.

        A request while the task's run is active is never lost (independent review, 11 December 2026): that run may
        already have read the facts before the change that caused the request was committed, for example the
        pharmacist's answer during startup recovery. The active run then makes one more pass after its current one,
        exactly as if the request had arrived after it ended. The decision to end a run and the check for a new request
        are taken under one lock, so a request is either seen by the active run or starts a new one."""
        with self.schedule_lock:
            self._accepting()
            future = self.futures.get(key)
            if key in self.runner and future is not None and not future.done():
                self.again.add(key)
                return future
            # No active run, or a cancelled one still unwinding: a new run, as before this correction. The agent
            # itself refuses a second concurrent run of a task (TASK_BUSY).
            token = object()
            self.runner[key] = token
            self.again.discard(key)

            async def drive():
                try:
                    while True:
                        try:
                            while not self.closing and self.app.state(key)["phase"] == "planning":
                                goal = self._row(key)["goal"]
                                cp = await self._agent(key, goal).run(key, resume=True)
                                if cp.status != Status.READY or self.app.state(key)["phase"] != "planning":
                                    break
                        except Exception:  # the agent records its own events; the view shows the persisted state
                            pass
                        with self.schedule_lock:
                            if self.runner.get(key) is not token:
                                return  # cancelled and superseded: the newer run owns the task
                            if key not in self.again:
                                del self.runner[key]  # from here this coroutine does no further work
                                return
                            self.again.discard(key)
                finally:
                    with self.schedule_lock:
                        if self.runner.get(key) is token:  # cancelled or a host fault before a normal end
                            del self.runner[key]
                            self.again.discard(key)

            future = asyncio.run_coroutine_threadsafe(drive(), self.loop)
            self.futures[key] = future
        future.add_done_callback(lambda _: self.notify())  # after completion, so the final view is not busy
        return future

    def resume_open(self):
        """After a restart, revalidate saved planning work (existing checkpoint rules). A task stopped by a provider
        outage is not retried automatically: that is the pharmacist's decision (resume)."""
        key = self.active()
        if key and self.app.state(key)["phase"] == "planning":
            cp = self._checkpoint(key)
            if cp is None or str(cp["status"]) in AUTO_RESUME:
                self._schedule(key)

    def resume(self, key):
        """The pharmacist's explicit request to continue saved work after a provider outage or interruption."""
        if self.busy(key):
            raise Rejection("RESUME_NOT_AVAILABLE")
        with self._changing():
            cp = self._checkpoint(key)
            if (self.app.state(key)["phase"] != "planning" or cp is None
                    or str(cp["status"]) not in ("provider_unavailable", "revalidation_required")):
                raise Rejection("RESUME_NOT_AVAILABLE")
            self._schedule(key)

    def _budget_input(self, mode, amount, expected, *, starting=False):
        p = self.app.principal(human=True)
        with self.app.store.transaction() as db:
            snap = self.app.store.snapshot(db, p.pharmacy)
            if starting and self.dated_import:
                self.app.check_period(db, p.pharmacy)
            if starting and db.execute("SELECT 1 FROM tasks WHERE pharmacy=? AND mode='purchase' "
                                       "AND phase NOT IN ('cancelled','stopped')", (p.pharmacy,)).fetchone():
                raise Rejection("PURCHASE_ALREADY_ACTIVE")
            if mode is not None and not (starting and self.dated_import):
                self.app.check_period(db, p.pharmacy)
        if mode is not None and expected != snap["ref"]:
            raise Rejection("BUDGET_STALE")
        inputs = self.app._inputs(snap)
        if mode is None:  # legacy protocol, never inherit a previous task's manual ceiling
            if inputs.order_budget is None:
                return None
            updated = replace(inputs, order_budget=None)
        else:
            updated = inputs.with_budget(mode, amount)
            if self.app.check_budget_source:
                self.app.check_budget_source(snap)
        if updated.order_budget == inputs.order_budget:
            return None
        return self.app.publish(updated, expected=snap["ref"])

    def budget_choice(self, key, order, study, ref):
        with self._changing():
            self._open(key)
            if self.futures.get(key) and not self.futures[key].done():
                raise Rejection("BUDGET_BUSY")
            with self.app.store.transaction() as db:
                snap = self.app.store.snapshot(db, self.app.principal(human=True).pharmacy)
            if self._opening(snap)["needs_clarification"]:
                raise Rejection("CLARIFICATION_REQUIRED")
            return budget_study.respond(self.app, key, order, study, ref)

    def set_budget(self, key, mode, amount, snapshot):
        with self._changing():
            self._open(key)
            if self.futures.get(key) and not self.futures[key].done():
                raise Rejection("BUDGET_BUSY")
            ref = self._budget_input(mode, amount, snapshot)
            if ref:
                self._schedule(key)
            return ref

    def start(self, goal, *, mode=None, amount="", snapshot=None):
        with self._changing():
            principal = self.app.principal(human=True)
            self._budget_input(mode, amount, snapshot, starting=True)
            agent = ObservedAgent(self.app, self.planner_for(goal), self.notify, **self.limits)
            key = self._call(lambda: agent.start(principal.pharmacy, goal))
            self.agents[key] = agent
            self._record_mode(key)
            if self.app.external:
                # Supplier-offer synchronization at task start, as in the evaluated A1 protocol and the Batch 3
                # demo. Recorded by the application (sheet_snapshot, external_call). Later imports are the planner's.
                try:
                    self.app.external.refresh(key)
                except Rejection:
                    pass  # the failure is recorded; the planner sees the resulting issues
            self._schedule(key)
            return key

    def _record_mode(self, key):
        """Engineering audit: the execution mode of this task, recorded before any external call it makes."""
        m = MODES[self.mode]
        with self.app.store.transaction(write=True) as db:
            task = self.app.store.task(db, self.app.principal(), key)
            extra = ({"model": self.config["model"]} if m["planner"] == "openrouter" else
                     {"chain": list(self.config["chain"])} if m["planner"] == "failover" else {})
            self.app.store.event(db, task, "execution_mode", mode=self.mode, planner=m["planner"],
                                 integrations=m["integrations"],
                                 code="INTEGRATIONS_REAL" if self.real_integrations else "INTEGRATIONS_SIMULATED", **extra)

    def busy(self, key):
        future = self.futures.get(key)
        return self.pending or (future is not None and not future.done())

    def _changing(self):
        """Context for a human change that ends by scheduling the agent."""
        host = self

        class Change:
            def __enter__(self):
                host.lock.acquire()
                if host.closing:
                    host.lock.release()
                    raise Rejection("HOST_CLOSING")
                host.pending = True

            def __exit__(self, *exc):
                host.pending = False
                host.lock.release()
                host.notify()
        return Change()

    def cancel(self, key):
        with self.lock:
            self._accepting()
            future = self.futures.get(key)
            if future is not None and not future.done():
                future.cancel()
                try:
                    future.result(10)
                except Exception:
                    pass
            row = self._row(key)
            delivery = self._delivery(key)
            if row["phase"] == "reserved" and delivery and delivery["state"] in ("NOT_ATTEMPTED", "FAILED"):
                self.app.external.release_unsent(key, row["dispatch"])  # nothing was delivered; the reservation ends
                return self.notify()
            if row["phase"] not in OPEN:
                raise Rejection("TERMINAL_DISPOSITION_DENIED")
            agent = self._agent(key, row["goal"])
            try:
                self._call(lambda: agent.stop(key) if key in agent._tasks else self.app.cancel(key))
            except (Rejection, ValueError):
                self.app.cancel(key)
            self.notify()

    def _open(self, key):
        if self._row(key)["phase"] not in OPEN:
            raise Rejection("DISPATCH_IN_PROGRESS")

    # ---------- human decisions through the application contracts ----------
    def _current_inputs(self):
        with self.app.store.transaction() as db:
            return self.app._inputs(self.app.store.snapshot(db, self.app.principal().pharmacy))

    def _republish(self, inputs, **changes):
        """Reload the local financial files after a human change and publish them as a new snapshot."""
        r = inputs.report
        files = sorted(self.inputs_dir.glob("*.csv"))
        report = load_inputs(files, tenant_id=r.tenant_id, as_of=r.as_of, business_tz=r.business_tz,
                             max_age=inputs.max_age, warn_above=inputs.warn_above, reviews=r.applied_reviews)
        return self.app.publish(replace(inputs, report=report, **changes))

    def _rewrite(self, table, match, values):
        if self.dated_import and self.app.check_budget_source:
            with self.app.store.transaction() as db:
                snap = self.app.store.snapshot(db, self.app.principal().pharmacy)
            self.app.check_budget_source(snap)
        path = self.inputs_dir / f"{table}.csv"
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            headers, rows = reader.fieldnames, list(reader)
        hits = [row for row in rows if match(row)]
        if len(hits) != 1:
            raise Rejection("INPUT_ROW_NOT_FOUND")
        # Existing legacy CSV exports may omit the optional opening column.
        # Only add it to the working copy after a structured human answer.
        if table == "cash_events" and "included_in_opening_cash" in values and "included_in_opening_cash" not in headers:
            headers.append("included_in_opening_cash")
        hits[0].update(values)
        with TemporaryDirectory(dir=self.inputs_dir) as temp:
            staged = Path(temp) / path.name
            with staged.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.DictWriter(stream, headers)
                writer.writeheader()
                writer.writerows(rows)
            staged.replace(path)

    def set_priorities(self, key, order):
        """The pharmacist's confirmed order becomes the policy's priority order and the confirmed terms."""
        if (type(order) is not list or len(order) != 3 or set(order) != PRIORITY_CODES
                or any(type(x) is not str for x in order)):
            raise Rejection("PRIORITY_ORDER_INVALID")
        with self._changing():
            self._open(key)  # authorization, scope and no reserved dispatch
            inputs = self._current_inputs()
            if tuple(order) == inputs.terms.confirmed_priority_order:
                return None
            policy = inputs.terms.policy_version
            self._rewrite("policy", lambda r: r["policy_id"] == policy,
                          {"priority_1": order[0], "priority_2": order[1], "priority_3": order[2]})
            ref = self._republish(inputs, terms=replace(inputs.terms, confirmed_priority_order=tuple(order)))
            self._schedule(key)
            return ref

    def opening_cash(self):
        with self.app.store.transaction() as db:
            raw = self._read(db, None)
        return self._compose(raw)["opening"]

    def _opening(self, snap):
        """FIN-INT-01: cash movements at the opening instant and whether each is included in the opening balance.
        Three states from the data: included, not included, unknown. Unknown is never replaced by a default."""
        inputs = self.app._inputs(snap)
        r = inputs.report
        movements = []
        for row in r.originals:
            v = row.value
            if (row.origin.table == "cash_events" and getattr(v, "event_at", None) == r.as_of
                    and v.event_type != "RESERVE_SET"):
                known = v.included_in_opening_cash if type(v.included_in_opening_cash) is bool else None
                state, text = OPENING_STATES[known]
                receipt = v.event_type == "CONFIRMED_RECEIPT"
                amount = money(int(v.amount * 1000)) if v.amount is not None else None
                movements.append({"event": v.event_id, "kind": "receipt" if receipt else "payment", "at": when(v.event_at),
                                  "amount": amount, "state": state, "text": text,
                                  "question": f"توجد {'حركة قبض نقدي' if receipt else 'دفعة نقدية'} بقيمة "
                                              f"{amount['value'] + ' د.أ' if amount else 'غير معروفة'} مسجلة في وقت افتتاح الرصيد نفسه "
                                              f"({when(v.event_at)}). هل رصيد الصندوق الذي أدخلته محسوب قبل هذه الحركة أم بعدها؟",
                                  "options": [["before", "قبل القبض" if receipt else "قبل الدفع"],
                                              ["after", "بعد القبض" if receipt else "بعد الدفع"], ["unsure", "غير متأكد"]]})
        opening = next((getattr(x.value, "opening_cash", None) for x in r.accepted if x.origin.table == "policy"), None)
        pending = [m for m in movements if m["state"] == "unknown"]
        text = ("توجد حركة نقدية في وقت افتتاح الرصيد تحتاج توضيحًا قبل حساب الوضع المالي." if pending else
                "حركات وقت افتتاح الرصيد مؤكدة: " + "؛ ".join(f"{m['amount']['value']} د.أ {m['text']}" for m in movements) + "."
                if movements else "لا توجد حركة نقدية في وقت افتتاح الرصيد، فلا يلزم أي توضيح لهذه الطلبية.")
        out = {"needs_clarification": bool(pending), "movements": movements, "pending": [m["event"] for m in pending],
               "opening": money(int(opening * 1000)) if opening is not None else None, "text": text,
               "blocked": "حساب الوضع المالي محجوب حتى تجيب عن سؤال الرصيد.",
               "unsure": "لا يُحسب الوضع المالي ولا يمكن تأكيد أي طلبية حتى يُعرف ذلك. لم يُرسل أي شيء.",
               "note": "لا يختار التطبيق إجابة افتراضية. تُسجَّل إجابتك في البيانات المالية المحلية، ثم يعيد الوكيل التحقق والحساب."}
        try:
            policy, limit, basis = inputs.budget()
            out["budget"] = dict(snapshot=snap["ref"], period=money(basis[-1]), limit=money(limit),
                                 mode=inputs.order_budget[0] if inputs.order_budget else "advanced",
                                 opening=out["opening"], reserve=money(int(policy.reserve_cash*1000)),
                                 complete=policy.obligations_complete,
                                 movements=[dict(at=when(x.value.event_at), kind=x.value.event_type,
                                                 included=x.value.included_in_opening_cash,
                                                 amount=money(int(x.value.amount*1000)))
                                            for x in r.accepted if x.origin.table=="cash_events"])
            if self.import_review:
                out["budget"]["confirmed_at"] = self.import_review["confirmed_at"]
        except Rejection:
            out["budget"] = None
        return out

    def clarify_objective(self, key, question, answer):
        with self._changing():
            future = self.futures.get(key)
            if future is not None and not future.done():
                raise Rejection("TASK_BUSY")
            self.app.answer_objective(key, question, answer)
            # The transaction replaced the checkpoint and retired its previous runner epoch.
            self.agents.pop(key, None)
            self._schedule(key)

    def clarify_opening(self, key, event, choice):
        if choice not in ("before", "after", "unsure") or type(event) is not str:
            raise Rejection("CLARIFICATION_INVALID")
        with self._changing():
            self._open(key)
            if event not in self.opening_cash()["pending"]:
                raise Rejection("CLARIFICATION_NOT_REQUIRED")
            if choice == "unsure":
                return None  # no default is chosen; the financial calculation stays blocked
            inputs = self._current_inputs()
            self._rewrite("cash_events", lambda r: r["event_id"] == event,
                          {"included_in_opening_cash": CHOICES[choice]})
            ref = self._republish(inputs)
            with self.app.store.transaction(write=True) as db:
                p = self.app.principal(human=True)
                task = self.app.store.task(db, p, key)
                self.app.store.event(db, task, "opening_confirmation", actor=p.actor, source="pharmacist",
                                     event_id=event, included=CHOICES[choice], snapshot=ref)
            cp = self._checkpoint(key)
            if cp and cp.get("issue") and cp["issue"] != OBJECTIVE_SCOPE:
                try:
                    self.app.answer(key, cp["issue"])  # recorded only once the issue is actually resolved
                except Rejection:
                    pass
            self._schedule(key)
            return ref

    def select(self, key, order, index):
        if type(index) is not int or type(order) is not str:
            raise Rejection("UNKNOWN_ALTERNATIVE")
        with self.lock:
            self._accepting()
            ref = self.app.select_alternative(key, order, index)
            self.notify()
            return ref

    def confirm(self, key, order, recipient):
        """Explicit human approval of the exact version and recipient, then the protected dispatch path."""
        with self.lock:
            self._accepting()
            if recipient != self.recipient:
                raise Rejection("RECIPIENT_DENIED")
            # The interface's safety blocks are enforced here too, never only in the browser: a known reserve
            # breach (any assessed scenario), an incomplete or missing payment assessment, or a pending
            # opening-balance question stops the approval before the application is asked.
            view = self.view(key)
            if view["opening_cash"]["needs_clarification"] or view["busy"]:
                raise Rejection("CLARIFICATION_REQUIRED")
            dec = view["decision"]
            selected = next((o for o in dec["orders"] if o.get("version")), None) if dec else None
            if selected is None or selected["version"]["id"] != order:
                raise Rejection("ORDER_VERSION_CONFLICT")
            if not selected["lines"]:
                raise Rejection("COMMERCIAL_ORDER_FIELDS_REQUIRED")
            if selected["blocking"]:
                raise Rejection("ORDER_BLOCKED")
            # Only an order that can still be approved is checked; any other phase is refused by approve() as before,
            # without a sheet read (for example a duplicate confirmation after a send).
            if (self.real_integrations or self.dated_import) and self.app.state(key)["phase"] == "pending":
                self._verify_supplier_source(key, order)
            approval = None
            try:
                approval = self.app.approve(key, order, recipient=recipient, intent_to_send=True)
                dispatch = self.app.reserve_dispatch(key, approval)
                return self.app.external.send(key, dispatch)
            except Rejection as exc:
                if approval and exc.code in {"BUDGET_STALE", "RECIPIENT_DENIED", "APPROVAL_BINDING_INVALID",
                                              "EVIDENCE_INTEGRITY_FAILURE", "SNAPSHOT_INTEGRITY_FAILURE"}:
                    # Never release an attempted or unresolved reservation. The
                    # immutable approval remains in the audit, not as authority.
                    with self.app.store.transaction(write=True) as db:
                        task = self.app.store.task(db, self.app.principal(human=True), key)
                        if task["approval"] == approval and task["current_order"] == order:
                            if task["phase"] == "approved" and not task["dispatch"]:
                                db.execute("UPDATE tasks SET phase='pending', approval=NULL WHERE id=?", (key,))
                                self.app.store.event(db, task, "approval_withdrawn", code=exc.code)
                            elif task["phase"] == "reserved":
                                db.execute("UPDATE deliveries SET state='FAILED',retryable=0,cause=? "
                                           "WHERE id=? AND state='NOT_ATTEMPTED' AND attempts=0",
                                           (exc.code, task["dispatch"]))
                raise
            finally:
                self.notify()

    def _verify_supplier_source(self, key, order):
        """Real integrations and dated simulations, on the pharmacist's confirmation and before any approval is recorded (no polling).
        The supplier sheet is read once more through the reviewed import path (DemoOperations.refresh). The result is
        compared with the source identity and content digest of the snapshot the reviewed order was built on.
        - Unchanged: the same snapshot and the same order version; confirmation continues.
        - Changed: the import published a new revision, which already withdraws the order. The agent re-evaluates;
          a fresh explicit approval is needed.
        - Unavailable or invalid: nothing is approved or sent.
        The outcome is recorded as supplier_source_verification. Gmail can still be reached only after this read: a
        sheet change between this check and the send is not detected (no atomicity across Sheets and Gmail)."""
        pharmacy = self.app.principal().pharmacy
        with self.app.store.transaction() as db:
            bound = self.app._inputs(self.app.store.snapshot(db, pharmacy)).sheet_source
        outcome, code = None, None
        try:
            self.app.external.refresh(key)
        except GoogleFailure as exc:  # the sheet could not be read: nothing was published
            outcome, code = "UNAVAILABLE", exc.code
        except Rejection as exc:  # the content was read but cannot be accepted
            outcome, code = "INVALID", exc.code
        with self.app.store.transaction() as db:
            observed = self.app._inputs(self.app.store.snapshot(db, pharmacy)).sheet_source
        state = self.app.state(key)
        withdrawn = state["current_order"] != order
        if outcome is None:
            outcome = "CHANGED" if withdrawn or observed != bound else "UNCHANGED"
        with self.app.store.transaction(write=True) as db:
            task = self.app.store.task(db, self.app.principal(), key)
            self.app.store.event(db, task, "supplier_source_verification", outcome=outcome,
                                 code=code or f"SOURCE_{outcome}", order=order, order_withdrawn=withdrawn,
                                 bound_digest=bound[3] if bound else None,
                                 observed_digest=observed[3] if observed and observed != bound else None)
        if outcome == "UNCHANGED":
            return
        if state["phase"] == "planning":
            self._schedule(key)  # financial re-evaluation on the new revision; the old order cannot be approved
        if code == "COMPANION_REVISION_CHANGED":
            raise Rejection("BUDGET_STALE")
        raise Rejection({"CHANGED": "SUPPLIER_SOURCE_CHANGED", "INVALID": "SUPPLIER_SOURCE_INVALID",
                         "UNAVAILABLE": "SUPPLIER_SOURCE_UNAVAILABLE"}[outcome])

    def reconcile(self, key):
        with self.lock:
            self._accepting()
            dispatch = self.app.state(key)["dispatch"]
            if not dispatch:
                raise Rejection("RECONCILIATION_NOT_AVAILABLE")
            try:
                return self.app.external.reconcile(key, dispatch, manual=True)
            finally:
                self.notify()

    # ---------- store-backed views ----------
    # Each state reads raw rows in one short read transaction (a consistent snapshot and a single shared lock) and
    # decodes and formats them after the transaction closes, so readers barely overlap the agent's commits (the store
    # uses SQLite's rollback journal, where a long reader delays a writer's commit). Immutable records — events,
    # evidence and snapshots — are decoded once and cached by sequence number or content reference.
    def _tx(self, db):
        return nullcontext(db) if db is not None else self.app.store.transaction()

    def _row(self, key, db=None):
        with self._tx(db) as db:
            return dict(self.app.store.task(db, self.app.principal(), key))

    def _checkpoint(self, key):
        row = self._row(key)
        return load(row["checkpoint"]) if row["checkpoint"] else None

    def active(self, db=None):
        p = self.app.principal()
        with self._tx(db) as db:
            row = db.execute("SELECT id FROM tasks WHERE pharmacy=? AND actor=? AND mode='purchase' "
                             "AND phase NOT IN ('cancelled','stopped')", (p.pharmacy, p.actor)).fetchone()
            if row is None:
                row = db.execute("SELECT t.id FROM tasks t JOIN events e ON e.task=t.id AND e.kind='task_created' "
                                 "WHERE t.pharmacy=? AND t.actor=? AND t.mode='purchase' ORDER BY e.seq DESC LIMIT 1",
                                 (p.pharmacy, p.actor)).fetchone()
            return row[0] if row else None

    def latest_seq(self, db=None):
        p = self.app.principal()
        with self._tx(db) as db:
            return db.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE pharmacy=?", (p.pharmacy,)).fetchone()[0]

    def _delivery(self, key, db=None):
        p = self.app.principal()
        with self._tx(db) as db:
            d = db.execute("SELECT state,attempts,checks,cause FROM deliveries WHERE pharmacy=? AND task=? "
                           "ORDER BY rowid DESC LIMIT 1", (p.pharmacy, key)).fetchone()
            return dict(d) if d else None

    def _read(self, db, key):
        """Raw rows for one state. Only records not yet cached are fetched; evidence is digest-checked by the store."""
        p = self.app.principal()
        key = key or self.active(db)
        raw = {"seq": self.latest_seq(db), "key": key, "evidence": {}, "events": []}
        snap = db.execute("SELECT ref FROM snapshots WHERE pharmacy=? ORDER BY revision DESC LIMIT 1", (p.pharmacy,)).fetchone()
        raw["snap"] = snap[0] if snap else None
        raw["snap_row"] = self.app.store.snapshot(db, p.pharmacy) if raw["snap"] not in self.cache else None
        raw["tasks"] = [dict(r) for r in db.execute(
            "SELECT t.id,t.pharmacy,t.goal,t.phase,t.current_order,t.approval,"
            "(SELECT at FROM events e WHERE e.task=t.id AND e.kind='task_created') AS created "
            "FROM tasks t WHERE t.pharmacy=? AND t.actor=? AND t.mode='purchase' ORDER BY created DESC", (p.pharmacy, p.actor))]
        raw["deliveries"] = {r["task"]: dict(r) for r in db.execute(
            "SELECT task,state,attempts,checks,cause FROM deliveries WHERE pharmacy=? ORDER BY rowid", (p.pharmacy,))}

        def need(task, kind, ref):
            if ref and (kind, ref) not in self.cache and (kind, ref) not in raw["evidence"]:
                raw["evidence"][(kind, ref)] = self.app.store.get(db, task, kind, ref, detached=True)
            return raw["evidence"].get((kind, ref)) or self.cache.get((kind, ref))
        for t in raw["tasks"]:
            need(t, "order", t["current_order"])
        if key:
            row = raw["row"] = dict(self.app.store.task(db, p, key))
            cached = self.events.get(key)
            raw["events"] = db.execute("SELECT seq,kind,at,payload FROM events WHERE pharmacy=? AND task=? AND seq>? "
                                       "ORDER BY seq", (p.pharmacy, key, cached[-1][0] if cached else 0)).fetchall()
            order = need(row, "order", row["current_order"])
            if order and order.get("run"):
                need(row, "run", order["run"])
                risk = need(row, "risk", order.get("risk"))
                if (row["phase"] == "pending" and row["risk"] and risk and order["snapshot"] == raw["snap"]
                        and order.get("order_budget") and order["order_budget"][0] == "manual"):
                    event = budget_study.latest(db, row)
                    if not event or event["order"] == row["current_order"]:
                        raw["study"] = event
                        if event.get("code") == "ready":
                            try:
                                need(row, "budget_study", event["ref"])
                            except Rejection:
                                raw["study"] = {"code": "failed"}
        return raw

    def _compose(self, raw):
        """Decode and format pre-read rows (outside the transaction). Concurrent builders merge into the caches."""
        with self.cache_lock:
            for (kind, ref), record in raw["evidence"].items():
                self.cache.setdefault((kind, ref), plain(record))
            if raw["snap_row"] is not None:
                self.cache.setdefault(raw["snap"], self._opening(raw["snap_row"]))
            key = raw["key"]
            events = None
            if key:
                cached = self.events.setdefault(key, [])
                for seq, kind, at, payload in raw["events"]:
                    if not cached or seq > cached[-1][0]:
                        cached.append(event_row(seq, kind, at, load(payload)))
                events = list(cached)
        opening = self.cache.get(raw["snap"])
        task = self._task_view(key, raw["row"], events, raw["deliveries"].get(key), opening) if key else None
        if ("study" in raw and task["decision"] and not opening["needs_clarification"]
                and not task["decision"]["orders"][0]["blocking"]):
            task["budget_study"] = self._study_view(raw, task["decision"]["orders"][0])
        return {"seq": raw["seq"], "opening": opening,
                "history": [self._history_row(t, raw["deliveries"].get(t["id"])) for t in raw["tasks"]],
                "task": task}

    def _study_view(self, raw, primary):
        event, row = raw["study"], raw["row"]
        with self.app.store.transaction() as db:
            snap = self.app.store.snapshot(db, row["pharmacy"])
            sheet = db.execute("SELECT state,snapshot FROM sheet_status WHERE pharmacy=?", (row["pharmacy"],)).fetchone()
            if (snap["ref"] != raw["snap"] or sheet and
                    (sheet["state"] != "READY" or sheet["snapshot"] != snap["ref"])):
                return None
            inputs = self.app._inputs(snap)
            if not inputs.current(self.app.now()) or inputs.terms.basis != "scenario":
                return None
        order = self.cache[("order", row["current_order"])]
        if not budget_study.eligible(order, inputs):
            return None
        scenarios = self.cache[("risk", row["risk"])]["scenarios"]
        if (inputs.terms.scenario_id not in scenarios or not inputs.required_scenarios <= scenarios.keys()
                or any(s["errors"] or not any(b["name"] == "selected" and b["status"] == "FEASIBLE"
                       and b["packs"] == order["card"]["packs"] for b in s["baskets"]) for s in scenarios.values())):
            return None
        state = event.get("code", "offer")
        view = dict(state=state, ref=event.get("ref", ""))
        if state == "ready":
            study = self.cache[("budget_study", event["ref"])]
            if (study["order"] != row["current_order"] or study["run"] != row["run"]
                    or study["base_risk"] != row["risk"]):
                return None
            view.update(budget_comparison(order, study, primary))
        return view

    def _dispatch(self, delivery):
        if not delivery or delivery["state"] == "NOT_ATTEMPTED":
            return dispatch_state(actual=False, simulated=0, confirmed=False, uncertain=False)
        state = delivery["state"]
        if not self.real_integrations:
            # The protected service ran over the Batch 3 HTTP double: nothing left this computer.
            short_text, text = SIMULATED[state]
            return {"state": "simulated", "service_state": state, "short": short_text, "text": text}
        return dispatch_state(actual=state in ("ACCEPTED", "RECEIVED", "UNCERTAIN"), simulated=0,
                              confirmed=state == "RECEIVED", uncertain=state == "UNCERTAIN")

    def view(self, key):
        with self.app.store.transaction() as db:
            raw = self._read(db, key)
        return self._compose(raw)["task"]

    def _task_view(self, key, row, events, delivery, opening):
        cp = load(row["checkpoint"]) if row["checkpoint"] else None
        agent = [e for _, e, _ in events if e is not None]
        code = str(getattr(cp["status"], "value", cp["status"])) if cp else "ready"
        elapsed = cp["elapsed_ns"] if cp else 0
        tl = timeline(agent, status_code=code, elapsed_ns=elapsed, provider=self.config.get("api", "Gemini"),
                      billing=bool(self.config.get("billing")), providers=self.config.get("providers"),
                      free_models=self.config.get("free_models", ())) if agent else None
        if tl:
            for entry in tl["entries"]:
                if entry["type"] == "plan":
                    entry["steps"] = [step_text(s["code"]) for s in entry["steps"]]
        table = [r for _, _, r in events]
        dispatch = self._dispatch(delivery)
        view = {
            "id": key, "goal": row["goal"], "phase": row["phase"], "busy": self.busy(key),
            # Failover modes: the task's durable choice (checkpoint), also before a reopened agent has attached.
            "model": ((cp or {}).get("planner") or {}).get("model")
            or getattr(self.agents.get(key), "planner", None) and self.agents[key].planner.model_id
            or self.config.get("model"),
            "status": status(code), "timeline": tl, "events": table,
            "elapsed": duration(elapsed), "active": duration(cp["active_ns"]) if cp else duration(0),
            "model_calls": cp["model_calls"] if cp else 0, "tool_calls": cp["tool_calls"] if cp else 0,
            "issue": cp["issue"] if cp else None,
            "approval": {"state": "approved", "text": "معتمد"} if row["approval"] else {"state": "none", "text": "لم يُعتمد"},
            "dispatch": dispatch, "delivery": delivery, "decision": None,
        }
        if tl:
            versions = sorted({e["model_version"] for e in agent if e.get("model_version")})
            view["audit"] = audit_metrics(tl["ledger"], tool_calls=view["tool_calls"], dispatch=dispatch,
                                          model=view["model"], versions=versions, config=self.config)
        if row["current_order"]:
            view["decision"] = self._decision(row["current_order"])
        view["opening_cash"] = opening
        if view["decision"]:
            view["decision"]["opening_cash"] = {"text": view["opening_cash"]["text"]}
        waiting = code == "waiting_for_human"
        question = cp.get("objective_question") if waiting else None
        view["objective_question"] = {"id": question[0], "text": question[1]} if question else None
        view["waiting"] = ({"code": view["issue"], "text": ISSUES.get(view["issue"], "يحتاج الوكيل معلومة لا يمكن إدخالها من هذه الواجهة.")}
                           if waiting and not view["opening_cash"]["needs_clarification"] else None)
        view["can_resume"] = (not view["busy"] and row["phase"] == "planning"
                              and code in ("provider_unavailable", "revalidation_required"))
        view["can_cancel"] = row["phase"] in OPEN or (row["phase"] == "reserved" and bool(delivery)
                                                      and delivery["state"] in ("NOT_ATTEMPTED", "FAILED"))
        view["can_reconcile"] = bool(delivery) and delivery["state"] in ("ACCEPTED", "UNCERTAIN")
        # After the pharmacist's decision the header shows the order's state, not the agent's last status.
        received = row["phase"] == "stopped" and bool(delivery) and delivery["state"] == "RECEIVED"
        if row["phase"] in ("approved", "reserved", "uncertain", "cancelled") or received:
            tone, text = phase_status(row["phase"], delivery)
            view["decided"] = [text, tone, "أُلغيت المهمة" if row["phase"] == "cancelled" else ""]
        else:
            view["decided"] = None
        view["config"] = self.config_rows()
        view["reply"] = reply(view)
        view["stop_facts"] = stop_facts(tl)
        return view

    def config_rows(self):
        c = self.config
        return [["المهلة القصوى المضبوطة لطلب الـ API الواحد", c["http_timeout"]],
                ["المهلة المضبوطة لدور المخطط", c["turn_timeout"]],
                ["الانتظار المضبوط قبل إعادة المحاولة", c["retry_delays"]],
                ["أقصى عدد محاولات للطلب", str(c["max_attempts"])], ["المخطط", c["provider"]],
                ["عروض المورد والإرسال", INTEGRATIONS[MODES[self.mode]["integrations"]]],
                ["مصدر الإعدادات", c.get("source", "شيفرة التطبيق الحالية (robocraft_agent/gemini.py و session.py)")]
                ] + [[k, v] for k, v in c.get("billing_rows", ())] + [[k, v] for k, v in c.get("failover_rows", ())]

    def _interpretation(self, evidence, names):
        order = evidence["order"]
        if not evidence["risk"]:
            return None
        key = ("interpretation", order["snapshot"], order["run"], order["risk"])
        # Selection creates a new order version from the same immutable run.
        # Do not hold the DB transaction or the event cache lock during assessment.
        with self.comparison_lock:
            if key not in self.cache:
                with self.app.store.transaction() as db:
                    snap = self.app.store.snapshot(db, self.app.principal().pharmacy)
                if snap["ref"] != order["snapshot"] or snap["revision"] != order["revision"]:
                    return None
                inputs = self.app._inputs(snap)
                source = dict(inputs.sheet_source[4]) if inputs.sheet_source else {}
                self.cache[key] = source, interpret(inputs, evidence)
            source, explanation = self.cache[key]
            names.update(source)
            return explanation

    def _decision(self, ref):
        """Decision view for one immutable order version, from cached verified evidence (built once per version)."""
        if ref not in self.cache:
            order = self.cache.get(("order", ref))
            dec = None
            if order and order.get("run"):
                evidence = {"order": order, "run": self.cache[("run", order["run"])],
                            "risk": self.cache[("risk", order["risk"])] if order.get("risk") else None}
                names = {line[1]: line[2] for line in order["purchase_order"]["lines"]} if order.get("purchase_order") else {}
                explanation = self._interpretation(evidence, names)
                dec = decision(evidence, names=names)
                chosen = order["label"] == "VERIFIED_SELECTION"
                for index, o in enumerate(dec["orders"]):
                    # Extend the integrated view only. Preserve the recorded preview schema.
                    card = evidence["run"]["result"]["cards"][index]
                    o["before_expiry"] = money(card["contribution_fils"] + card["profit_fils"]["expiry_loss"])
                    if explanation:
                        o.update(explanation[index])
                    o["index"] = index
                    o["recommended"] = index == order["selection"] if chosen else o["recommended"]
                dec["orders"][order["selection"]]["version"] = {
                    "label": "اختيارك من الطلبيات المتحقق منها" if chosen else "توصية النظام المتحقق منها",
                    "ref": short(ref), "id": ref, "warnings": list(order["warnings"])}
                dec["technical"]["order_ref"] = short(ref)
            self.cache[ref] = dec
        return json_copy(self.cache[ref])

    def _history_row(self, t, d):
        order = self.cache.get(("order", t["current_order"])) if t["current_order"] else None
        tone, text = phase_status(t["phase"], d)
        return {"task": t["id"], "date": when(t["created"]) if t["created"] else "—", "goal": t["goal"],
                "phase": t["phase"], "status": {"tone": tone, "text": text}, "version": short(t["current_order"]),
                "label": order["label"] if order else None,
                "cost": money(order["card"]["commitment_fils"]) if order and order.get("card") else None,
                "approved": bool(t["approval"]), "dispatch": self._dispatch(d), "delivery": d["state"] if d else None}

    def history(self):
        with self.app.store.transaction() as db:
            raw = self._read(db, None)
        return self._compose(raw)["history"]

    def state(self, meta=False):
        m = MODES[self.mode]
        session = {"mode": self.mode, "recipient": self.recipient, "planner": m["planner"], "integrations": m["integrations"],
                   "label": m["label"], "privacy": m["privacy"], "text": m["text"],
                   "send_note": "" if self.real_integrations else SIMULATED_NOTE}
        if self.experiment:
            e = self.experiment
            duration = "7 أيام" if e["days"] == 7 else f"{e['days']} يومًا"
            day = datetime.fromisoformat(e["cutoff"]).astimezone(AMMAN).date()
            session["text"] = (f"محاكاة فقط · مرجع البيان \u2066{day}\u2069 · {duration} حتى \u2066{e['end']}\u2069 "
                               f"· ميزانية البيان حتى \u2066{e['source_end']}\u2069")
        version, notified = self.version, self.notified_at
        with self.app.store.transaction() as db:
            raw = self._read(db, None)
        built = self._compose(raw)
        out = {"budget": (built["opening"] or {}).get("budget"), "session": session, "seq": built["seq"], "version": version, "notified_at": notified,
               "task": built["task"], "history": built["history"], "server_time": datetime.now(UTC).isoformat()}
        if meta:
            out["meta"] = META
        return out

def phase_status(phase, delivery):
    """Tone and text of a task's phase, shared by the header and the history."""
    if phase == "stopped" and delivery and delivery["state"] == "RECEIVED":
        return "verified", "أُغلقت بعد تأكد الاستلام"
    return PHASES.get(phase, ("neutral", phase))


def event_row(seq, kind, at, details):
    """One immutable event: (seq, agent event or None, engineering-log row). Only allowlisted fields are kept."""
    e = plain(details["event"]) if kind.startswith("agent.") else None
    d = e or {}
    duration_ns = d.get("duration_ns") if e else details.get("duration_ns")
    return seq, e, {"seq": seq, "kind": kind.removeprefix("agent."), "offset": duration(d["offset_ns"]) if e else when(at),
                    "action": d.get("action"), "code": d.get("code") or details.get("code") or details.get("state"),
                    "label": d.get("field") or "", "duration": duration(duration_ns) if duration_ns is not None else "",
                    "model_version": d.get("model_version"), "usage": d.get("usage"),
                    "plan": [step_text(s)["text"] for s in (d.get("plan") or {}).get("steps", [])], "revision": d.get("revision")}


OBJECTIVE_TEXT = ("لم أجد في رسالتك طلبًا يخص مشتريات الصيدلية، فلم أبدأ أي حساب ولم يُرسل أي شيء. "
                  "اكتب ما تريده بوضوح، مثل: «اقترح طلبية لهذا الأسبوع».")


def reply(c):
    """The agent's message to the pharmacist, from the recorded state only."""
    if c["delivery"]:
        return c["dispatch"]["text"] + "."
    entries = (c["timeline"] or {}).get("entries", [])
    reason = next((e.get("code") for e in reversed(entries) if e["type"] == "finished"), None)
    if c.get("objective_question"):
        return c["objective_question"]["text"]
    if c["phase"] == "cancelled":
        return "أُلغيت المهمة. لم يُرسل أي شيء بعد الإلغاء."
    if c["phase"] == "stopped":
        if reason == OBJECTIVE_UNSUPPORTED:
            return "هذا الإجراء غير مدعوم هنا. أستطيع إعداد توصية شراء وفق أولوياتك المؤكدة وفحص مخاطرها."
        if reason == "OBJECTIVE_UNCLEAR":
            return OBJECTIVE_TEXT
        if reason in ("REPETITION_LIMIT", "FINANCIAL_INPUTS_STALE", "PLANNER_STOP"):
            # A successful refresh supersedes any earlier price warning.
            last = next((e for e in reversed(entries) if e["type"] == "local"
                         and e.get("action") == "import_file"), None)
            if last and last.get("code") == "INCONSISTENT_QUOTED_PRICE":
                return "توقفت المهمة. كشف آخر فحص لعروض المورد تعارضًا في السعر. راجع السعر في المصدر قبل إعادة المحاولة."
            if reason == "FINANCIAL_INPUTS_STALE":
                return "توقفت المهمة لأن البيانات المالية لم تعد سارية. حدّث البيانات قبل متابعة الحساب."
            if reason == "REPETITION_LIMIT":
                return "توقفت المهمة لتكرار الخطوة نفسها. راجع سبب الرفض في سجل الخطوات قبل إعادة المحاولة."
            return "أنهى الوكيل المهمة. لإعداد توصية شراء، ابدأ مهمة جديدة ووضّح ما تريد شراءه."
        return "أُغلقت المهمة."
    if c["decision"]:
        n = len(c["decision"]["orders"])
        count = "طلبية واحدة مقترحة" if n == 1 else "طلبيتين مقترحتين" if n == 2 else f"{n} طلبيات مقترحة"
        return f"أعددتُ {count}. راجع الطلبية المقترحة أو اختر غيرها، ثم أكّدها بنفسك."
    code = c["status"]["code"]
    if code == "waiting_for_human" and c["opening_cash"]["needs_clarification"]:
        return "أحتاج إجابتك عن سؤال الرصيد الافتتاحي قبل أي حساب مالي."
    if c["waiting"]:
        return c["waiting"]["text"]
    if code == "provider_unavailable":
        calls = [e for e in (c["timeline"] or {}).get("entries", []) if e["type"] == "provider"]
        if calls and calls[-1]["label"] in BUDGET_LABELS:
            return "توقفتُ بأمان لأن حد الإنفاق أو الرصيد المعتمد لخدمة الذكاء الاصطناعي قد بلغ. لم تُعدّ أي طلبية ولم يُرسل أي شيء."
        if calls and calls[-1]["label"] in BOUND_TEXT:
            return ("توقفتُ بأمان لأن رد خدمة الذكاء الاصطناعي تجاوز الحد المحجوز له، فلم أستخدمه وأوقفتُ سجل الإنفاق. "
                    "لم تُعدّ أي طلبية ولم يُرسل أي شيء.")
        return "توقفتُ بأمان لأن خدمة الذكاء الاصطناعي غير متاحة. لم تُعدّ أي طلبية ولم يُرسل أي شيء."
    if code == "stopped":
        return "توقفتُ بأمان دون طلبية مقترحة. لم يُرسل أي شيء."
    return "أعمل على طلبك الآن. تظهر خطواتي في الخط الزمني لحظة حدوثها."


def stop_facts(tl):
    """Why a task stopped without an order: recorded guard rejections, local warnings and provider exhaustion."""
    entries = tl["entries"] if tl else []
    facts = []
    for e in entries:
        if e["type"] == "guard":
            facts.append(f"أوقف فحص الأمان خطوة «{SIMPLE_ACTIONS.get(e['action'], e['action_text'])}»: "
                         f"{SIMPLE_RESULTS.get(e['code'], e['text'])}، فأعاد الوكيل التخطيط.")
        if e["type"] == "local" and e.get("warning"):
            facts.append(f"{SIMPLE_RESULTS.get(e['code'], e['text'])}.")
    calls = [e for e in entries if e["type"] == "provider"]
    if calls and calls[-1]["outcome"] == "exhausted":
        facts.append(f"فشلت {calls[-1]['max_attempts']} محاولات متتالية للاتصال بالـ API ({calls[-1]['label_text']}).")
    facts.append("لم تُعدّ أي طلبية، ولم يُسجَّل تأكيد، ولم يُرسل أي شيء.")
    return facts
