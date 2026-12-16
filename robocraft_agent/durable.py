"""The Batch 1 planner loop with SQLite checkpoints and the application tool adapter."""

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic_ns

from .contracts import AssessScenarios, EvaluateBasket, ImportFile, Present, ReadSnapshot, ReconcileDelivery, Rejection, Tool
from .encoding import digest, dump, load
from .gateway import Mode, Outcome, Scope
from .session import Agent, Status, _Task


class DurableAgent(Agent):
    def __init__(self, application, planner, **limits):
        self.app = application
        self.epochs = {}
        super().__init__(planner, self._facts, **limits)

    def _facts(self, scope):
        f = self.app.review(scope)
        task = self._tasks.get(scope.task_id)
        if task and task.issue and task.issue not in f.issues:
            with self.app.store.transaction() as db:
                t = self.app.store.task(db, self.app.principal(), scope.task_id)
                row = db.execute("SELECT 1 FROM events WHERE pharmacy=? AND task=? AND kind='human_answer' AND payload=?",
                                 (t["pharmacy"], t["id"], dump({"issue":task.issue,"revision":f.revision}))).fetchone()
                if row:
                    f = replace(f, answered=frozenset({task.issue}))
        return f

    def start(self, pharmacy_id, goal, mode=Mode.PURCHASE):
        if pharmacy_id != self.app.principal().pharmacy:
            raise Rejection("TASK_ACCESS_DENIED")
        key = self.app.start(goal, mode)
        self.attach(key)
        return key

    def attach(self, key):
        """Acquire a new runner epoch. An old worker cannot commit after takeover."""
        with self.app.store.transaction(write=True) as db:
            row = self.app.store.task(db, self.app.principal(), key)
            epoch = row["epoch"] + 1
            db.execute("UPDATE tasks SET epoch=? WHERE id=?", (epoch, key))
            t = _Task(Scope(row["pharmacy"], key, Mode(row["mode"])), row["goal"], monotonic_ns())
            if row["checkpoint"] is not None:
                if digest(row["checkpoint"]) != row["checkpoint_hash"]:
                    raise Rejection("CHECKPOINT_INTEGRITY_FAILURE")
                cp = load(row["checkpoint"])
                if cp["scope"] != t.scope:
                    raise Rejection("CHECKPOINT_SCOPE_FAILURE")
                for name in ("status","model_calls","tool_calls","active_ns","human_wait_ns","issue",
                             "facts","plan","history"):
                    setattr(t, name, cp[name])
                t.objective_question = cp.get("objective_question")
                t.objective_answers = cp.get("objective_answers", ())
                t.repeats = Counter(cp["repeats"])
                t.rejections = Counter(cp.get("rejections", {}))  # absent in checkpoints written before 11 December
                t.failed_reads = set(cp["failed_reads"])
                # The failure episode survives a restart, so a restart never restores a used retry (Batch 4E.1 final
                # corrective). Absent in checkpoints written before 12 December 2026: no episode in progress.
                t.provider_retries = cp.get("provider_retries", 0)
                t.recovery_started = cp.get("recovery_started")
                t.recovery_silent = cp.get("recovery_silent", False)
                t.pending_request = cp.get("pending_request")  # absent before the interruption correction: none
                restore = getattr(self.planner, "restore", None)
                if restore is not None:  # a failover planner resumes on the task's saved model, never the primary
                    try:
                        restore(cp.get("planner"))
                    except ValueError:
                        raise Rejection("PLANNER_STATE_MISMATCH") from None
                t.started -= cp["elapsed_ns"]
                if cp["waiting_at"]:
                    elapsed = max(0, (datetime.now(UTC) - cp["waiting_at"]) // timedelta(microseconds=1))
                    t.waiting_since = monotonic_ns() - elapsed * 1000
                    downtime = max(0, (datetime.now(UTC) - cp["saved_at"]) // timedelta(microseconds=1))
                    t.started -= downtime * 1000
                events = db.execute("SELECT payload FROM events WHERE pharmacy=? AND task=? AND kind LIKE 'agent.%' ORDER BY seq",
                                    (row["pharmacy"],key))
                t.events = [load(r[0])["event"] for r in events]
            if row["phase"] == "planning":
                t.status = Status.REVALIDATE
            else:
                t.finished = monotonic_ns()
                t.status = Status.STOPPED if row["phase"] in ("stopped","cancelled") else Status.PRESENTED
        self.epochs[key] = epoch
        self._tasks[key] = t
        if t.scope.mode == Mode.PURCHASE and t.finished is None:
            self._purchases[t.scope.pharmacy_id] = key
        # Validate authorization and snapshot on this connection before exposing saved work.
        self._validate(t)
        return key

    def _save(self, t, event=None):
        now = monotonic_ns()
        cp = {k:getattr(t,k) for k in ("scope","status","model_calls","tool_calls","active_ns","human_wait_ns",
                                       "issue","facts","plan","history")}
        cp.update(objective_question=t.objective_question, objective_answers=t.objective_answers)
        cp.update(repeats=dict(t.repeats), rejections=dict(t.rejections), failed_reads=frozenset(t.failed_reads),
                  provider_retries=t.provider_retries, recovery_started=t.recovery_started,
                  recovery_silent=t.recovery_silent, pending_request=t.pending_request,
                  saved_at=datetime.now(UTC),
                  elapsed_ns=now-t.started, waiting_at=(datetime.now(UTC) -
                  timedelta(microseconds=(now-t.waiting_since)//1000)) if t.waiting_since is not None else None)
        if hasattr(self.planner, "state"):  # failover planner: the task's model choice, saved with each event
            cp["planner"] = self.planner.state
        payload = dump(cp)
        with self.app.store.transaction(write=True) as db:
            row = self.app.store.task(db, self.app.principal(), t.scope.task_id)
            if row["epoch"] != self.epochs[t.scope.task_id]:
                raise Rejection("SESSION_REPLACED")
            db.execute("UPDATE tasks SET checkpoint=?,checkpoint_hash=? WHERE id=?",
                       (payload,digest(payload),row["id"]))
            if event:
                self.app.store.event(db, row, "agent." + event.kind, event=event)
                if event.kind == "finished" and t.status == Status.STOPPED and row["phase"] == "planning":
                    db.execute("UPDATE tasks SET phase='stopped' WHERE id=?", (row["id"],))

    def _event(self, t, kind, **details):
        super()._event(t, kind, **details)
        self._save(t, t.events[-1])

    def _before_model(self, t, rid):
        self._event(t, "model_requested", request_id=rid, model_id=self.planner.model_id)

    async def _execute(self, t, action, facts, rid):
        if isinstance(action.arguments, (EvaluateBasket, AssessScenarios, Present)):
            try:
                return self.app.execute(t.scope.task_id, action, rid, epoch=self.epochs[t.scope.task_id])
            except Rejection as exc:
                return Outcome(rid,exc.code,exc.field)
        if self.app.external and isinstance(action.arguments, (ImportFile, ReconcileDelivery)):
            try:
                if isinstance(action.arguments, ImportFile):
                    ref = self.app.external.refresh(t.scope.task_id, action.arguments, epoch=self.epochs[t.scope.task_id])
                    return Outcome(rid, "SHEET_SNAPSHOT_READ", evidence_refs=(ref,))
                state = self.app.external.reconcile(t.scope.task_id, action.arguments.dispatch_id)
                return Outcome(rid, state, evidence_refs=(action.arguments.dispatch_id,))
            except Rejection as exc:
                retryable = getattr(exc, "transient", False)
                if retryable:
                    t.failed_reads.add(action)
                return Outcome(rid, exc.code, retryable=retryable and t.repeats[action] < 2)
        if isinstance(action.arguments, ReadSnapshot):
            with self.app.store.transaction() as db:
                row = self.app.store.task(db, self.app.principal(), t.scope.task_id)
                s = self.app.store.snapshot(db, row["pharmacy"])
                if not s:
                    return Outcome(rid, "NO_SNAPSHOT")
                inputs = self.app._inputs(s)
                if (s["revision"] != facts.revision or inputs.report.as_of !=
                        datetime.fromisoformat(action.arguments.as_of)):
                    return Outcome(rid, "SNAPSHOT_CUTOFF_MISMATCH")
                return Outcome(rid, "SNAPSHOT_READ", evidence_refs=(s["ref"],), warnings=facts.readiness_warnings())
        return await super()._execute(t, action, facts, rid)

    async def _turn(self, t, facts):
        await super()._turn(t, facts)
        self._save(t)

    def checkpoint(self, key):
        self.app.state(key)  # Includes live actor and pharmacy authorization on every read.
        return super().checkpoint(key)

    def stop(self, key):
        t = self._tasks[key]
        if t.busy:
            raise ValueError("TASK_BUSY")
        self.app.cancel(key)
        t.status, t.finished = Status.STOPPED, monotonic_ns()
        self._event(t, "finished", code="HOST_STOP")
        self._purchases.pop(t.scope.pharmacy_id, None)
        return self.checkpoint(key)

    async def run(self, key, *, resume=False):
        if key not in self._tasks:
            self.attach(key)
        t = self._tasks[key]
        state = self.app.state(key)
        if state["phase"] != "planning":
            return self.checkpoint(key)
        if t.finished is not None:
            self.attach(key)  # A material change or an edited version reopened financial work.
            t = self._tasks[key]
        try:
            return await super().run(key, resume=resume or t.status == Status.REVALIDATE)
        finally:
            self._save(t)

