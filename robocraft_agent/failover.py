"""Fast failover across the approved planner chain (owner-approved, 11 December 2026).

A FailoverPlanner is one more implementation of the reviewed Planner interface. It is not an orchestration engine.
- It wraps the reviewed adapters in the approved order: Gemini 3.5 Flash-Lite (free primary), GPT-5.4 mini (first
  paid fallback), GPT-OSS 120B (secondary backup). One FailoverPlanner serves one task.
- At most one automatic model transition per task. After it, the task keeps the selected model until it ends; the
  durable agent saves the choice in the task's checkpoint and restores it after a restart (state, restore).
- Only three failure classes move a task (classify): availability (a client-classified transient failure: HTTP 5xx,
  524 or 529, a transport timeout or a connection failure), rate limits (HTTP 429) and a missing model (HTTP 404).
  The move is immediate, without the retry wait. Authentication, configuration, invalid requests or responses,
  spending and credit stops, bound violations, another model's response, turn timeouts and local errors never move a
  task: failover cannot bypass a safety restriction or the spending authorization.
- Health holds one circuit breaker per model for the running application, shared by its tasks. A failure of the three
  classes opens the model's breaker for 60 s, doubled per further consecutive failure up to 600 s. After the cooldown
  the next real request probes it: success closes it, failure reopens it. Nothing polls in the background, and a
  restart clears the registry (each task's own choice is durable).
- The two OpenRouter models share OpenRouter's infrastructure, one transport (one request at a time: never parallel
  paid requests) and one cumulative spending ledger. A connection failure without an HTTP status on either opens both
  breakers; a stopped ledger makes neither selectable.
- The replacement model receives only the application-owned context the agent rebuilds for every turn. No provider
  transcript, hidden reasoning or provider state exists to carry over.
"""
from enum import StrEnum
from threading import Lock
import time

from .session import ProviderFailure, ProviderIssue, Reply, Switch

COOLDOWN_S = 60.0
MAX_COOLDOWN_S = 600.0
# The owner's approved order (11 December 2026): free primary, first paid fallback (speed), secondary backup (cost).
APPROVED_ORDER = ("gemini-3.5-flash-lite", "openai/gpt-5.4-mini", "openai/gpt-oss-120b")
SHARED = frozenset(APPROVED_ORDER[1:])  # one OpenRouter account, transport and spending ledger


class Kind(StrEnum):
    AVAILABILITY = "FAILOVER_AVAILABILITY"
    RATE_LIMIT = "FAILOVER_RATE_LIMIT"
    MODEL = "FAILOVER_MODEL_UNAVAILABLE"
    STOP = "STOP"  # every other failure: the reviewed handling applies unchanged


def classify(failure: ProviderFailure) -> Kind:
    """The failover class of a provider failure. Transient is set only by the reviewed provider clients."""
    if failure.transient:
        return Kind.AVAILABILITY
    if failure.issue == ProviderIssue.QUOTA and failure.detail == "http_429":
        return Kind.RATE_LIMIT
    if failure.issue == ProviderIssue.MISSING and failure.detail == "http_404":
        return Kind.MODEL
    return Kind.STOP


class Health:
    """Circuit breakers of the running application, one per model. In memory; no background activity."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = Lock()
        self._open = {}  # model -> (consecutive failures, monotonic time until which requests are refused)

    def allows(self, model) -> bool:
        with self._lock:
            failures, until = self._open.get(model, (0, 0.0))
            return failures == 0 or self._clock() >= until

    def failed(self, models) -> None:
        with self._lock:
            now = self._clock()
            for model in models:
                failures = self._open.get(model, (0, 0.0))[0] + 1
                self._open[model] = (failures, now + min(COOLDOWN_S * 2 ** (failures - 1), MAX_COOLDOWN_S))

    def succeeded(self, model) -> None:
        with self._lock:
            self._open.pop(model, None)

    def report(self) -> dict:
        """{model: seconds until a request is allowed} for open breakers (engineering view)."""
        with self._lock:
            now = self._clock()
            return {m: round(until - now, 1) for m, (_, until) in self._open.items() if until > now}


class FailoverPlanner:
    def __init__(self, chain, health: Health, *, ledger=None):
        """chain: the reviewed planners in the approved order, primary first. ledger: the OpenRouter spending ledger
        shared by the paid fallbacks (its summary() names a stop), or None."""
        chain = tuple(chain)
        ids = [p.model_id for p in chain]
        if len(chain) < 2 or len(set(ids)) != len(ids) or not all(isinstance(i, str) for i in ids):
            raise ValueError("FAILOVER_CHAIN_INVALID")
        self.chain, self.health, self.ledger = chain, health, ledger
        self.active = chain[0]
        self.switched: Switch | None = None

    @property
    def model_id(self):
        return self.active.model_id

    @property
    def state(self):
        """The task's model choice, saved in its checkpoint."""
        return {"model": self.active.model_id, "switched": self.switched}

    def restore(self, state) -> None:
        """Resume a saved choice. A choice this chain cannot have made is refused."""
        if state is None:
            return
        try:
            model, switched = state["model"], state["switched"]
        except (TypeError, KeyError):
            raise ValueError("PLANNER_STATE_MISMATCH") from None
        match = next((p for p in self.chain if p.model_id == model), None)
        primary = match is self.chain[0]
        if match is None or (switched is None) != primary or (switched is not None and (
                not isinstance(switched, Switch) or switched.model != model
                or switched.previous != self.chain[0].model_id)):
            raise ValueError("PLANNER_STATE_MISMATCH")
        self.active, self.switched = match, switched

    @property
    def paid_fallback(self) -> bool:
        """The task runs on a paid fallback after its one transition (the session's fallback retry policy)."""
        return self.switched is not None

    @property
    def request_deadline(self) -> float:
        """The longest one request to the active model can take: its transport's absolute request deadline."""
        from . import gemini, openrouter  # read at call time: the configured deadlines
        return openrouter.DEADLINE if self.active.model_id in SHARED else gemini.DEADLINE

    def _fallback(self):
        if self.ledger is not None and self.ledger.summary()["stopped"]:
            return None
        return next((p for p in self.chain[1:] if self.health.allows(p.model_id)), None)

    def _switch(self, to, code, label) -> Switch:
        self.switched = Switch(self.active.model_id, to.model_id, code, label)
        self.active = to
        return self.switched

    def select(self) -> Switch | None:
        """Before a request: a task that has not switched leaves a primary whose breaker is open."""
        if self.switched is None and not self.health.allows(self.active.model_id):
            to = self._fallback()
            if to is not None:
                return self._switch(to, "FAILOVER_CIRCUIT_OPEN", "CircuitOpen")
        return None

    def _affected(self, model, failure):
        if model in SHARED and not failure.detail.startswith("http_"):
            return tuple(p.model_id for p in self.chain if p.model_id in SHARED)
        return (model,)

    async def propose(self, context):
        planner = self.active
        try:
            reply = await planner.propose(context)
        except ProviderFailure as failure:
            kind = classify(failure)
            if kind != Kind.STOP:
                self.health.failed(self._affected(planner.model_id, failure))
                if self.switched is None and (to := self._fallback()) is not None:
                    switch = self._switch(to, kind.value, failure.detail)
                    raise ProviderFailure(failure.issue, transient=failure.transient, detail=failure.detail,
                                          switched=switch) from None
            raise
        if isinstance(reply, Reply) and reply.provider_issue is None:
            self.health.succeeded(planner.model_id)
        return reply
