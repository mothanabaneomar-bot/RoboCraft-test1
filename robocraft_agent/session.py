"""Single-event-loop, in-memory application service. No financial or network imports."""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from math import isfinite
import re
from time import monotonic_ns
from typing import Protocol
from uuid import uuid4

from .contracts import (
    OBJECTIVE_SCOPE, OBJECTIVE_UNCLEAR, OBJECTIVE_UNSUPPORTED, SCOPE_QUESTION,
    Action, AssessScenarios, Clarify, ImportFile, Plan, Present, PurchaseBasis, ReadSnapshot,
    PROTECTED, ReconcileDelivery, Rejection, STEPS, Tool, parse_action, proposal,
)
from .gateway import Facts, Mode, Outcome, ReadStatus, Scope, check, current_basket, disconnected_read


class Status(StrEnum):
    READY = "ready"
    WAITING = "waiting_for_human"
    OUTAGE = "provider_unavailable"
    REVALIDATE = "revalidation_required"
    STOPPED = "stopped"
    PRESENTED = "recommendation_presented"


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None
    output_tokens: int | None
    thought_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True)
class Reply:
    message: object
    # Metadata supplied by the provider client outside the model's message.
    usage: Usage | None = None
    model_version: str | None = None
    provider_issue: "ProviderIssue | None" = None


class ProviderIssue(StrEnum):
    TIMEOUT = "PROVIDER_TIMEOUT"
    AUTH = "PROVIDER_ACCESS_DENIED"
    QUOTA = "PROVIDER_QUOTA_LIMIT"
    MISSING = "PROVIDER_MODEL_UNAVAILABLE"
    INVALID = "PROVIDER_RESPONSE_INVALID"
    CONFIG = "PROVIDER_REQUEST_REJECTED"
    OUTAGE = "PROVIDER_UNAVAILABLE"


# At most two additional attempts after a transient provider failure, waiting about 2 and 4 seconds.
RETRY_DELAYS = (2.0, 4.0)
# Owner-approved compromise (Batch 4E.1 final corrective, 12 December 2026). On the paid fallback, once a request has
# ended in a silent timeout (no HTTP status: the transport's deadline), the failure episode allows at most this many
# additional attempts. Explicit provider errors keep RETRY_DELAYS. An episode is the run of consecutive failed
# requests of a task; it ends with the next successful reply or with a stop.
FALLBACK_SILENT_RETRIES = 1
# The cumulative recovery deadline (seconds) of an episode on the paid fallback, from the start of its first failed
# request (the primary's, when the episode began there). A retry is scheduled only if its wait plus its longest
# possible duration (the active transport's request deadline) still ends within it. It counts the task's running
# time, saved with the checkpoint; time while the application is not running is not counted.
RECOVERY_DEADLINE = 40.0
# Sanitized diagnostic labels: an HTTP status, a fixed token or an exception class name. Never message text.
DIAGNOSTIC = re.compile(r"http_[1-5][0-9]{2}|turn_timeout|in_flight|[A-Z][A-Za-z]{0,63}")


def diagnostic(label) -> str:
    return label if isinstance(label, str) and DIAGNOSTIC.fullmatch(label) else ""


@dataclass(frozen=True)
class Switch:
    """A failover planner's one model transition within a task (owner-approved, 11 December 2026).
    code: FAILOVER_AVAILABILITY, FAILOVER_RATE_LIMIT, FAILOVER_MODEL_UNAVAILABLE or FAILOVER_CIRCUIT_OPEN;
    label: the sanitized diagnostic of the failure that caused it (for example http_503), or CircuitOpen."""
    previous: str
    model: str
    code: str
    label: str = ""


class ProviderFailure(Exception):
    def __init__(self, issue: ProviderIssue, *, transient: bool = False, detail: str = "",
                 switched: Switch | None = None):
        super().__init__(issue.value)
        self.issue = issue
        # Only the provider client marks a failure transient: no reply was decoded and no action exists.
        self.transient = transient is True
        self.detail = diagnostic(detail)
        # Set only by a failover planner that has already moved the task to its next model: the agent continues
        # with that model at once, without the retry wait.
        self.switched = switched if isinstance(switched, Switch) else None


@dataclass(frozen=True)
class Observation:
    action: str | None
    outcome: Outcome


@dataclass(frozen=True)
class SnapshotReadiness:
    complete: bool
    consistent: bool
    fresh: bool
    saved_results_valid: bool
    imported_source: ImportFile | None


@dataclass(frozen=True)
class Context:
    goal: str
    mode: Mode
    remaining_calls: int
    tools: tuple[str, ...]
    revision: int
    snapshot_id: str | None
    terms: PurchaseBasis | None
    files: tuple[ImportFile, ...]
    sku_ids: tuple[str, ...]
    batch_ids: tuple[str, ...]
    issues: tuple[str, ...]
    answered_issues: tuple[str, ...]
    scenario_ids: tuple[str, ...] | None
    run_id: str | None
    dispatch_ids: tuple[str, ...]
    plan: Plan | None
    observations: tuple[Observation, ...]
    warnings: tuple[str, ...]
    snapshot_as_of: str | None = None
    snapshot_readiness: SnapshotReadiness | None = None
    objective_answers: tuple[tuple[str, str], ...] = ()


class Planner(Protocol):
    model_id: str | None  # Trusted configured identifier/version, if known.

    async def propose(self, context: Context) -> Reply: ...


@dataclass(frozen=True)
class Event:
    seq: int
    kind: str
    status: Status
    offset_ns: int
    utc: datetime
    revision: int | None
    duration_ns: int | None = None
    request_id: str | None = None
    action: str | None = None
    code: str | None = None
    field: str = ""
    plan: Plan | None = None
    model_id: str | None = None
    usage: Usage | None = None
    warnings: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    model_version: str | None = None


@dataclass
class _Task:
    scope: Scope
    goal: str
    started: int
    status: Status = Status.READY
    busy: bool = False
    model_calls: int = 0
    tool_calls: int = 0
    active_ns: int = 0
    human_wait_ns: int = 0
    waiting_since: int | None = None
    issue: str | None = None
    objective_question: tuple[str, str] | None = None
    objective_answers: tuple[tuple[str, str], ...] = ()
    facts: Facts | None = None
    validation_failed: bool = False
    plan: Plan | None = None
    history: list[Observation] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    repeats: Counter[Action] = field(default_factory=Counter)
    # Identical proposals refused by Guard C at the current revision, keyed by (action, rejection code).
    rejections: Counter[tuple[Action, str]] = field(default_factory=Counter)
    failed_reads: set[Action] = field(default_factory=set)
    finished: int | None = None
    provider_retries: int = 0
    retry_delay: float | None = None
    recovery_started: int | None = None  # ns since task start: the first failed request of the current episode
    recovery_silent: bool = False  # the current episode had a silent timeout on the paid fallback
    # (request id, model, ns since task start, paid) of a planner request that may have been sent and whose outcome is
    # not yet recorded. Saved before the provider boundary; cleared before the outcome is recorded (Batch 4E.1 retry
    # interruption correction, 12 December 2026).
    pending_request: tuple | None = None


@dataclass(frozen=True)
class Checkpoint:
    scope: Scope
    status: Status
    revision: int | None
    last_verified_refs: tuple[str, ...]
    warnings: tuple[str, ...]
    model_calls: int
    tool_calls: int
    active_ns: int
    human_wait_ns: int
    elapsed_ns: int
    issue: str | None
    plan: Plan | None
    observations: tuple[Observation, ...]
    events: tuple[Event, ...]


ReadPort = Callable[[Scope, ReadSnapshot | ReconcileDelivery], Awaitable[ReadStatus]]


class Agent:
    """The host owns the authenticated scope and supplies a fresh, atomic facts reader."""

    def __init__(self, planner: Planner, review: Callable[[Scope], Facts | None], *,
                 max_calls: int = 12, repeat_limit: int = 2, planner_timeout: float = 30,
                 read_timeout: float = 10, read: ReadPort = disconnected_read,
                 retry_delays: tuple[float, ...] = RETRY_DELAYS, fallback_silent_retries: int | None = None,
                 recovery_deadline: float | None = None):
        if any(type(v) is not int or v < 1 for v in (max_calls, repeat_limit)):
            raise ValueError("positive integer limits required")
        if (type(retry_delays) is not tuple or len(retry_delays) > 2 or any(
                type(v) not in (int, float) or not isfinite(v) or v < 0 for v in retry_delays)):
            raise ValueError("at most two finite retry delays required")
        self.retry_delays = retry_delays
        # None: the module's approved values, read when the agent is created (the measurement tools replace them).
        silent = FALLBACK_SILENT_RETRIES if fallback_silent_retries is None else fallback_silent_retries
        deadline = RECOVERY_DEADLINE if recovery_deadline is None else recovery_deadline
        if (type(silent) is not int or not 0 <= silent <= len(RETRY_DELAYS)
                or type(deadline) not in (int, float) or not isfinite(deadline) or deadline <= 0):
            raise ValueError("invalid fallback retry policy")
        self.fallback_silent_retries, self.recovery_deadline = silent, deadline
        if any(not isfinite(v) or v <= 0 for v in (planner_timeout, read_timeout)):
            raise ValueError("positive finite timeouts required")
        self.planner = planner
        self.review = review
        self.max_calls = max_calls
        self.repeat_limit = repeat_limit
        self.planner_timeout = planner_timeout
        self.read_timeout = read_timeout
        self.read = read
        self._tasks: dict[str, _Task] = {}
        self._purchases: dict[str, str] = {}

    def start(self, pharmacy_id: str, goal: str, mode: Mode = Mode.PURCHASE) -> str:
        if type(mode) is not Mode or not pharmacy_id or not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 2048:
            raise ValueError("invalid task")
        if mode == Mode.PURCHASE and pharmacy_id in self._purchases:
            raise ValueError("PURCHASE_ALREADY_ACTIVE")
        key = uuid4().hex
        task = _Task(Scope(pharmacy_id, key, mode), goal, monotonic_ns())
        self._tasks[key] = task
        if mode == Mode.PURCHASE:
            self._purchases[pharmacy_id] = key
        self._event(task, "started")
        return key

    def _event(self, task: _Task, kind: str, **details) -> None:
        revision = task.facts.revision if task.facts is not None else None
        task.events.append(Event(len(task.events) + 1, kind, task.status,
                                 monotonic_ns() - task.started, datetime.now(UTC), revision, **details))

    def checkpoint(self, key: str) -> Checkpoint:
        t = self._tasks[key]
        now = t.finished if t.finished is not None else monotonic_ns()
        wait = t.human_wait_ns + (now - t.waiting_since if t.waiting_since is not None else 0)
        refs = ()
        warnings = ()
        if t.facts and not t.validation_failed:
            warnings = tuple(sorted(t.facts.warnings)) + t.facts.readiness_warnings()
            if t.facts.scenarios == frozenset():
                warnings += ("NO_VALID_SCENARIO_BASIS",)
        if t.facts and t.facts.basket and not t.validation_failed:
            record = t.facts.basket
            try:
                action = Action("present_recommendation", Present(record.run_id))
                check(action, t.facts)
                # A checkpoint can be inspected long after a pause or terminal event.
                live = self.review(t.scope)
                if live == t.facts and isinstance(live, Facts) and live.validated(t.scope):
                    check(action, live)
                    refs = (record.run_id, record.basket_id, record.verification_ref)
            except Exception:
                pass
        return Checkpoint(t.scope, t.status, t.facts.revision if t.facts else None,
                          refs, warnings, t.model_calls, t.tool_calls, t.active_ns, wait, now - t.started,
                          t.issue, t.plan, tuple(t.history), tuple(t.events))

    def stop(self, key: str) -> Checkpoint:
        """Host can close a suspended task and release its in-process purchase slot."""
        t = self._tasks[key]
        if t.busy:
            raise ValueError("TASK_BUSY")
        if t.finished is None or t.status == Status.PRESENTED:
            if t.waiting_since is not None:
                t.human_wait_ns += monotonic_ns() - t.waiting_since
                t.waiting_since = None
            self._finish(t, Status.STOPPED, "HOST_STOP")
        return self.checkpoint(key)

    def _finish(self, t: _Task, status: Status, code: str) -> None:
        t.status = status
        self._event(t, "finished", code=code)
        t.finished = monotonic_ns()
        if t.scope.mode == Mode.PURCHASE and status == Status.STOPPED:
            del self._purchases[t.scope.pharmacy_id]

    def _validate(self, t: _Task) -> Facts | None:
        started = monotonic_ns()
        try:
            facts = self.review(t.scope)
            ok = isinstance(facts, Facts) and facts.validated(t.scope)
            if ok and t.facts is not None:
                ok = facts.revision >= t.facts.revision
                if facts.revision == t.facts.revision:
                    # Permission and human response may change without new financial inputs.
                    ok = (facts.snapshot_id, facts.terms, facts.scenarios) == (
                        t.facts.snapshot_id, t.facts.terms, t.facts.scenarios)
        except Exception:
            ok = False
        t.validation_failed = not ok
        if not ok:
            t.status = Status.REVALIDATE
        if not ok:
            self._event(t, "revalidated", code="REVALIDATION_REQUIRED", duration_ns=monotonic_ns() - started)
            return None
        if t.facts is not None and facts.revision != t.facts.revision:
            t.plan = None
            t.history.clear()
            t.repeats.clear()
            t.rejections.clear()
            t.failed_reads.clear()
            self._event(t, "invalidated", code="REVISION_CHANGED")
        elif t.facts is not None and facts.permissions != t.facts.permissions:
            t.plan = None
            t.history.clear()
            self._event(t, "context_restricted", code="PERMISSIONS_CHANGED")
        t.facts = facts
        self._event(t, "revalidated", code="VALID", warnings=facts.readiness_warnings(),
                    duration_ns=monotonic_ns() - started)
        return facts

    def _context(self, t: _Task, f: Facts) -> Context:
        allowed = f.permissions
        if t.scope.mode == Mode.QUERY:
            allowed = allowed.intersection((Tool.READ, Tool.CLARIFY, Tool.RECONCILE))
        run_id = None
        if f.basket and f.permissions.intersection((Tool.EVALUATE, Tool.ASSESS)):
            try:
                run_id = current_basket(f, f.basket.run_id).run_id
            except Rejection:
                pass
        snapshot_id = f.snapshot_id if Tool.READ in allowed or Tool.EVALUATE in allowed else None
        files = tuple(sorted(f.files, key=lambda x: (x.file_id, x.mapping_version))) if Tool.IMPORT in allowed else ()
        readiness = None
        if snapshot_id is not None:
            source = next((file for file in files if file == f.snapshot_source), None)
            readiness = SnapshotReadiness(f.complete, f.consistent, f.fresh, f.saved_results_valid, source)
        return Context(t.goal, t.scope.mode, self.max_calls - t.model_calls,
                       tuple(sorted(allowed)), f.revision, snapshot_id,
                       f.terms if Tool.EVALUATE in allowed else None,
                       files,
                       tuple(sorted(f.sku_ids)) if Tool.READ in allowed else (),
                       tuple(sorted(f.batch_ids)) if Tool.READ in allowed else (),
                       tuple(sorted(f.issues)) if Tool.CLARIFY in allowed else (),
                       tuple(sorted(f.answered)) if Tool.CLARIFY in allowed else (),
                       None if f.scenarios is None or not allowed.intersection((Tool.ASSESS, Tool.EVALUATE)) else tuple(sorted(f.scenarios)),
                       run_id, tuple(sorted(f.dispatch_ids)) if Tool.RECONCILE in allowed else (), t.plan,
                       tuple(t.history), tuple(sorted(f.warnings)) + f.readiness_warnings(),
                       f.snapshot_as_of if Tool.READ in allowed else None, readiness, t.objective_answers)

    def _transition(self, t: _Task, switch: Switch, rid: str) -> None:
        """Audit a failover planner's model transition: model_id is the model used from now on, evidence_refs the
        model it replaces."""
        self._event(t, "model_transition", request_id=rid, model_id=switch.model, code=switch.code,
                    field=diagnostic(switch.label), evidence_refs=(switch.previous,))

    def _within_recovery(self, t: _Task) -> bool:
        """A retry on the paid fallback may be scheduled only if, after its wait, its longest possible duration still
        ends within the episode's cumulative recovery deadline."""
        bound = getattr(self.planner, "request_deadline", None) or 0
        elapsed = (monotonic_ns() - t.started - t.recovery_started) / 1e9
        return elapsed + self.retry_delays[t.provider_retries] + bound <= self.recovery_deadline

    def _settle_interrupted(self, t: _Task) -> bool:
        """A planner request may have been sent and its outcome was never recorded: the process stopped, or the run
        was interrupted, during it. A free request needs no accounting. A paid one may have been charged, so it counts
        as a failed attempt of its episode (on the paid fallback, a silent timeout) and consumes the episode's
        allowance exactly as a recorded one would. True: planning may continue (a permitted retry is scheduled, or
        nothing was paid). False: the task stops for the pharmacist, whose explicit resumption starts a new episode."""
        rid, model, offset, paid = t.pending_request
        t.pending_request = None
        if not paid:
            return True
        # The paid fallback applies its silent-timeout policy (the owner's decision); a paid planner without failover
        # keeps its reviewed allowance, and the interrupted request consumes one attempt of it.
        fallback = getattr(self.planner, "paid_fallback", False)
        if t.recovery_started is None:
            t.recovery_started = offset
        t.recovery_silent = t.recovery_silent or fallback
        allowance = min(len(self.retry_delays), self.fallback_silent_retries) if fallback else len(self.retry_delays)
        retry = (t.model_calls < self.max_calls and t.provider_retries < allowance
                 and (not fallback or self._within_recovery(t)))
        if retry:
            t.status, t.retry_delay = Status.READY, self.retry_delays[t.provider_retries]
            t.provider_retries += 1
        else:
            t.status = Status.OUTAGE
            t.provider_retries, t.recovery_started, t.recovery_silent = 0, None, False
        if not any(e.kind == "model_call" and e.request_id == rid for e in t.events):  # a crash left no record
            self._event(t, "model_call", request_id=rid, model_id=model, code="INTERRUPTED", field="UncertainOutcome")
        return retry

    async def _propose(self, t: _Task, context: Context, rid: str) -> Reply | None:
        select = getattr(self.planner, "select", None)  # failover planner: leave a model whose circuit is open
        if select is not None and (moved := select()) is not None:
            self._transition(t, moved, rid)
        model = self.planner.model_id  # the model asked; a failover planner may change model during the call
        started = monotonic_ns()
        t.model_calls += 1
        paid = getattr(self.planner, "paid_fallback", False) or getattr(self.planner, "paid_requests", False)
        t.pending_request = (rid, model, started - t.started, bool(paid))
        self._before_model(t, rid)  # durable hosts save the marker with the consumed call, before anything is sent
        try:
            async with asyncio.timeout(self.planner_timeout):
                reply = await self.planner.propose(context)
        except asyncio.CancelledError:
            self._event(t, "model_call", request_id=rid, model_id=model,
                        duration_ns=monotonic_ns() - started, code="INTERRUPTED")
            raise
        except Exception as exc:
            t.pending_request = None  # the outcome is known: recorded below
            failure = exc if isinstance(exc, ProviderFailure) else None
            code = (failure.issue.value if failure else
                    ProviderIssue.TIMEOUT.value if isinstance(exc, TimeoutError) else ProviderIssue.OUTAGE.value)
            label = failure.detail if failure else "turn_timeout" if isinstance(exc, TimeoutError) else diagnostic(
                type(exc).__name__)
            switched = failure.switched if failure else None
            if t.recovery_started is None:
                t.recovery_started = started - t.started
            # The paid fallback: a failover planner after its transition (never the primary's own failure).
            paid = switched is None and failure is not None and getattr(self.planner, "paid_fallback", False)
            if paid and failure.issue == ProviderIssue.TIMEOUT and not failure.detail.startswith("http_"):
                t.recovery_silent = True
            allowance = (min(len(self.retry_delays), self.fallback_silent_retries) if paid and t.recovery_silent
                         else len(self.retry_delays))
            # A turn timeout may leave the request open, so only client-classified transient failures retry.
            # After a failover transition the next model is asked at once, within the same call limit.
            retry = t.model_calls < self.max_calls and (switched is not None or (
                failure is not None and failure.transient and t.provider_retries < allowance
                and (not paid or self._within_recovery(t))))
            t.status = Status.READY if retry else Status.OUTAGE
            # The retry bookkeeping precedes the event, so the checkpoint saved with the failure already holds the
            # consumed allowance: an interruption after it cannot restore a used retry.
            if switched is not None:
                t.provider_retries = 0
                t.retry_delay = 0.0 if retry else None
            elif retry:
                t.retry_delay = self.retry_delays[t.provider_retries]
                t.provider_retries += 1
            else:  # a stop: the pharmacist's explicit resumption starts a new episode
                t.provider_retries, t.recovery_started, t.recovery_silent = 0, None, False
            self._event(t, "model_call", request_id=rid, model_id=model,
                        duration_ns=monotonic_ns() - started, code=code, field=label)
            if switched is not None:
                self._transition(t, switched, rid)
            return None
        t.pending_request = None
        t.provider_retries, t.recovery_started, t.recovery_silent = 0, None, False
        usage = reply.usage if isinstance(reply, Reply) else None
        if not isinstance(usage, Usage) or any(v is not None and (type(v) is not int or v < 0)
                for v in (usage.input_tokens, usage.output_tokens, usage.thought_tokens, usage.total_tokens)):
            usage = None
        issue = reply.provider_issue if isinstance(reply, Reply) else None
        if issue is not None:
            t.status = Status.OUTAGE
        self._event(t, "model_call", request_id=rid, model_id=model,
                    model_version=reply.model_version if isinstance(reply, Reply) else None,
                    usage=usage, duration_ns=monotonic_ns() - started, code=issue.value if issue else "RETURNED")
        if issue is not None:
            return None
        return reply if isinstance(reply, Reply) else Reply(None)

    def _before_model(self, task: _Task, request_id: str) -> None:
        """Durable hosts checkpoint the consumed call before yielding to a provider."""

    async def _execute(self, t: _Task, a: Action, f: Facts, rid: str) -> Outcome:
        args = a.arguments
        if isinstance(args, Clarify) and args.issue_id in (OBJECTIVE_UNCLEAR, OBJECTIVE_UNSUPPORTED):
            return Outcome(rid, args.issue_id)
        if isinstance(args, Clarify):
            if args.issue_id == OBJECTIVE_SCOPE:
                t.objective_question = (rid, SCOPE_QUESTION)
            t.issue = args.issue_id
            t.status = Status.WAITING
            t.waiting_since = monotonic_ns()
            return Outcome(rid, "HUMAN_INPUT_REQUIRED", evidence_refs=(args.issue_id,))
        if isinstance(args, (ReadSnapshot, ReconcileDelivery)):
            try:
                async with asyncio.timeout(self.read_timeout):
                    status = await self.read(t.scope, args)
            except (TimeoutError, ConnectionError):
                status = ReadStatus.TRANSIENT
            except Exception:
                return Outcome(rid, "READ_FAILED")
            if type(status) is not ReadStatus:
                return Outcome(rid, "INVALID_ADAPTER_RESPONSE")
            if status == ReadStatus.TRANSIENT:
                t.failed_reads.add(a)
                retry = t.repeats[a] < 2
                return Outcome(rid, status.value if retry else "READ_ATTEMPTS_EXHAUSTED", retryable=retry)
            return Outcome(rid, status.value)
        if isinstance(args, Present):
            record = f.basket
            warnings = tuple(sorted(f.warnings)) + (() if f.scenarios else ("NO_VALID_SCENARIO_BASIS",))
            return Outcome(rid, "VERIFIED_REFERENCE", evidence_refs=(record.run_id, record.basket_id, record.verification_ref),
                           warnings=warnings)
        if args is None:
            return Outcome(rid, "PLANNER_STOP")
        return Outcome(rid, "ADAPTER_UNAVAILABLE")

    async def _turn(self, t: _Task, facts: Facts) -> None:
        rid = uuid4().hex
        reply = await self._propose(t, self._context(t, facts), rid)
        if reply is None:
            return
        name = action = None
        started = monotonic_ns()
        try:
            plan, raw = proposal(reply.message)
            changed = t.plan is not None and plan.steps != t.plan.steps
            self._event(t, "replanned" if changed else "plan", plan=plan, request_id=rid)
            t.plan = plan
            if type(raw) is dict and type(raw.get("name")) is str and raw["name"] in STEPS | PROTECTED:
                name = raw["name"]
            action = parse_action(raw)
            current = self._validate(t)
            if current is None:
                return
            if current.revision != facts.revision:
                raise Rejection("REVISION_CHANGED")
            check(action, current)
            if current != facts:
                # A permission grant or newly valid input cannot authorize an earlier proposal.
                check(action, facts)
                if isinstance(action.arguments, (Present, AssessScenarios)) and current.basket != facts.basket:
                    raise Rejection("RESULT_CHANGED", "run_id")
            if action in t.failed_reads and t.repeats[action] >= 2:
                raise Rejection("READ_ATTEMPTS_EXHAUSTED")
            if t.repeats[action] >= self.repeat_limit:
                self._event(t, "guard_rejected", action=name, request_id=rid, code="REPETITION_LIMIT",
                            duration_ns=monotonic_ns() - started)
                self._finish(t, Status.STOPPED, "REPETITION_LIMIT")
                return
            t.repeats[action] += 1
        except Rejection as error:
            outcome = Outcome(rid, error.code, error.field)
            self._event(t, "guard_rejected", request_id=rid, action=name, code=error.code,
                        field=error.field, duration_ns=monotonic_ns() - started)
            if action is not None:
                # The same proposal refused for the same reason at the same revision: the planner has the rejection
                # in its observations. A third identical refusal ends the task, as repeated allowed actions do.
                t.rejections[(action, error.code)] += 1
                if t.rejections[(action, error.code)] > self.repeat_limit:
                    self._finish(t, Status.STOPPED, "REPETITION_LIMIT")
        else:
            self._event(t, "guard_allowed", action=name, request_id=rid, duration_ns=monotonic_ns() - started)
            is_tool = name in Tool
            if is_tool:
                t.tool_calls += 1
            started = monotonic_ns()
            try:
                outcome = await self._execute(t, action, current, rid)
            except asyncio.CancelledError:
                self._event(t, "tool_result", action=name, request_id=rid, code="INTERRUPTED",
                            duration_ns=monotonic_ns() - started)
                raise
            self._event(t, "tool_result" if is_tool else "action_result", action=name, request_id=rid,
                        code=outcome.code, warnings=outcome.warnings, evidence_refs=outcome.evidence_refs,
                        duration_ns=monotonic_ns() - started)
            if isinstance(action.arguments, Present) and outcome.code == "VERIFIED_REFERENCE":
                self._finish(t, Status.PRESENTED, outcome.code)
            elif action.arguments is None or outcome.code in (OBJECTIVE_UNCLEAR, OBJECTIVE_UNSUPPORTED):
                self._finish(t, Status.STOPPED, outcome.code)
        t.history.append(Observation(name, outcome))

    async def run(self, key: str, *, resume: bool = False) -> Checkpoint:
        t = self._tasks[key]
        if t.busy:
            raise ValueError("TASK_BUSY")
        if t.finished is not None or (t.status != Status.READY and not resume):
            return self.checkpoint(key)
        t.busy = True
        started = monotonic_ns()
        try:
            while True:
                if t.pending_request is not None and not self._settle_interrupted(t):
                    break  # an interrupted paid request used the episode's last attempt
                facts = self._validate(t)
                if facts is None:
                    break
                if t.issue is not None:
                    if t.issue == OBJECTIVE_SCOPE:
                        unresolved = t.objective_question is not None
                    else:
                        unresolved = t.issue not in facts.answered or t.issue in facts.issues
                    if unresolved:
                        t.status = Status.WAITING
                        break
                    wait = monotonic_ns() - t.waiting_since
                    t.human_wait_ns += wait
                    t.waiting_since = None
                    t.issue = None
                    self._event(t, "human_input_received", duration_ns=wait)
                    started = monotonic_ns()
                t.status = Status.READY
                if t.model_calls >= self.max_calls:
                    self._finish(t, Status.STOPPED, "MODEL_BUDGET_EXHAUSTED")
                    break
                if t.retry_delay is not None:
                    # Back off, then revalidate facts and rebuild the context before the next counted attempt.
                    # After a failover transition there is no wait (delay 0): only the revalidation.
                    delay, t.retry_delay = t.retry_delay, None
                    if delay:
                        await asyncio.sleep(delay)
                    continue
                await self._turn(t, facts)
                if t.status != Status.READY:
                    break
        except asyncio.CancelledError:
            t.status = Status.REVALIDATE
            t.validation_failed = True
            self._event(t, "interrupted", code="REVALIDATION_REQUIRED")
            raise
        finally:
            if t.waiting_since is None or t.waiting_since >= started:
                end = t.finished or t.waiting_since or monotonic_ns()
                t.active_ns += max(0, end - started)
            t.busy = False
        return self.checkpoint(key)
