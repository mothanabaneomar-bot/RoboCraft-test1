"""OpenRouter adapter for the existing one-proposal-per-turn planner (owner-approved, 10 December 2026).

It is a second implementation of the reviewed Planner interface. It is not a second orchestration engine.
- The agent loop, Guard C, the application, the financial engines and the human approval and dispatch services are
  unchanged.
- The planner turn sends exactly what the reviewed Gemini adapter sends, converted to OpenRouter's Chat Completions
  format: the same system text, the same application-owned context JSON and the same function declarations.
  Each turn is rebuilt from application-owned state. Tool results and Guard C rejections reach the model only as
  observations in the next turn's context; no provider transcript is replayed.
- One model per planner, from an explicit allowlist. No `models` array, no router and no cross-model fallback.
- Provider routing stays within the requested model. Requirements:
  - require_parameters: every request parameter must be supported;
  - max_price: a hard price ceiling;
  - data_collection "deny" and zdr: privacy restrictions.
- The response's "model" field must name the requested model. Any other model is refused and stops the ledger.
- Every request passes the durable SpendLedger first:
  - a conservative upper bound of its cost is reserved before sending;
  - the reported cost, or the upper bound when no cost is reported, is recorded afterwards;
  - cumulative request and spending caps are enforced.
  The provider-side key limit is a secondary safeguard.
- The key is read once from the environment by the launcher. It is held only in memory, sent only in the
  Authorization header, and never logged, stored, shown or sent to the model.
- The reviewed agent loop (session.py) and Gemini adapter (gemini.py) are unchanged. Provider stops reuse the
  reviewed issue codes; a sanitized label (ProviderFailure.detail) carries the specific reason:
  - an application budget refusal is PROVIDER_QUOTA_LIMIT with SpendCapReached, RequestCapReached or LedgerStopped;
  - insufficient credit or a key limit is PROVIDER_QUOTA_LIMIT with http_402 or http_403;
  - a response from another model is PROVIDER_MODEL_UNAVAILABLE, as in the Gemini adapter, with that model recorded
    as the reported version.
  The reported cost and upstream route travel with the provider-reported usage (OpenRouterUsage), which the durable
  encoding registers.
"""
import asyncio
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import ssl
import sys
from dataclasses import dataclass
from threading import Lock
import time

from . import gemini
from .session import ProviderFailure, ProviderIssue, Reply, Usage

HOST = "openrouter.ai"
PATH = "/api/v1/chat/completions"
MODELS = ("openai/gpt-oss-120b", "openai/gpt-5.4-mini")
# Hard price ceilings in USD per million tokens (prompt, completion). They are sent as provider.max_price and used
# for the pre-request upper bound. They come from the published provider prices read on 10 December 2026:
# - gpt-oss-120b: the highest listed endpoint was 0.35 / 0.95. The ceiling admits all listed endpoints.
# - gpt-5.4-mini: the standard OpenAI and Azure endpoints were 0.75 / 4.50. The ceiling excludes the 0.825 / 4.95
#   and priority 1.50 / 9.00 endpoints.
PRICE_CEILING = {"openai/gpt-oss-120b": (Decimal("0.40"), Decimal("1.00")),
                 "openai/gpt-5.4-mini": (Decimal("0.75"), Decimal("4.50"))}
LABELS = {"openai/gpt-oss-120b": "GPT-OSS 120B", "openai/gpt-5.4-mini": "GPT-5.4 mini"}
MAX_TOKENS = 4096  # completion limit including reasoning, as the reviewed Gemini maxOutputTokens
EFFORT = "medium"  # as the reviewed Gemini thinkingLevel MEDIUM; reasoning text is excluded from the response
# Silent-failure bounds (Batch 4E.1, owner authorization 11 December 2026; before: 20 s and 25 s). The slowest
# legitimate replies in all recorded live runs took 5.3 s (GPT-5.4 mini, 72 replies) and 7.0 s (GPT-OSS-120B,
# 58 replies), so a 10-second deadline classifies none of them as an outage.
HTTP_TIMEOUT = 5  # seconds for the TCP connection, the TLS negotiation and at most sending; later reads: the deadline
DEADLINE = 10  # seconds for the whole request, below the agent's 30-second planner turn timeout
monotonic = time.monotonic  # the request clock; tests replace this module attribute, never the process-wide clock
MAX_RESPONSE = 256 * 1024
MAX_ARGUMENTS = 64 * 1024
PROMPT_OVERHEAD = 512  # tokens added to the request's byte count for chat templates (bound: tokens <= UTF-8 bytes)
KEY = re.compile(r"sk-or-v1-[0-9a-f]{64}")  # documented OpenRouter API key format
HARD_CAP_USD = Decimal("1.50")  # the owner's testing-key credit limit (10 December 2026); no qualification ledger may exceed it
# Budget profiles (owner-approved, 11 December 2026). Qualification and competition use separate OpenRouter keys and
# separate ledgers: each profile reads only its own environment variable, has its own default ledger file and its own
# hard cap, and a ledger is bound to the profile it was created under. The competition reserve for the judges is
# exactly 3.00 USD; the qualification limit stays 1.50 USD. Ledgers created before profiles existed are qualification.
PROFILES = {"qualification": {"key_env": "OPENROUTER_API_KEY", "hard_cap_usd": HARD_CAP_USD, "ledger": "ledger.json"},
            "competition": {"key_env": "OPENROUTER_COMPETITION_API_KEY", "hard_cap_usd": Decimal("3.00"),
                            "ledger": "competition.json"}}
MAX_REQUEST_CAP = 500
TRANSIENT_STATUS = frozenset({500, 502, 503, 504, 524, 529})
# Statuses documented as refusals before generation: not charged by the provider, so the ledger records zero.
NOT_CHARGED = frozenset({400, 401, 402, 403, 404, 413, 422, 429})
_ISSUES = {400: ProviderIssue.CONFIG, 401: ProviderIssue.AUTH, 402: ProviderIssue.QUOTA, 403: ProviderIssue.AUTH,
           404: ProviderIssue.MISSING, 408: ProviderIssue.TIMEOUT, 413: ProviderIssue.CONFIG, 422: ProviderIssue.CONFIG,
           429: ProviderIssue.QUOTA}
# Refusals after which every further request would fail the same way, or must not be sent before the owner reviews:
# invalid request, authentication, insufficient credit, key or account limits, no eligible endpoint.
_LEDGER_STOP = frozenset({400, 401, 402, 403, 404, 413, 422})
# A response beyond its reserved bound (independent review, 10 December 2026): refused, never retried.
_BOUND_FAILURES = {"COST_ABOVE_BOUND": (ProviderIssue.QUOTA, "CostAboveBound"),
                   "TOKEN_BOUND_EXCEEDED": (ProviderIssue.INVALID, "TokenBoundExceeded")}
_BUDGET_SOURCES = frozenset({"openrouter_key_limit", "openrouter_workspace_budget", "openrouter_guardrail_budget"})
SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,31}/[a-z0-9][a-z0-9.:_-]{0,63}")
COST = re.compile(r"(?:0|[1-9][0-9]{0,2})(?:\.[0-9]{1,18})?")
ROUTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()/-]{0,63}")


@dataclass(frozen=True)
class OpenRouterUsage(Usage):
    """Provider-reported usage of one request:
    - output_tokens: completion tokens, reasoning included;
    - thought_tokens: reasoning tokens;
    - cost: usage.cost in OpenRouter credits, as a plain decimal string;
    - route: the upstream provider that served the request."""
    cost: str | None = None
    route: str | None = None

    def __post_init__(self):
        if self.cost is not None and not (type(self.cost) is str and COST.fullmatch(self.cost)):
            raise ValueError("invalid reported cost")
        if self.route is not None and not (type(self.route) is str and ROUTE.fullmatch(self.route)):
            raise ValueError("invalid reported route")


def _schema(node):
    """Gemini OpenAPI-subset schema to JSON Schema: the same structure with lower-case type names."""
    if isinstance(node, dict):
        return {k: (v.lower() if k == "type" and isinstance(v, str) else _schema(v)) for k, v in node.items()}
    if isinstance(node, list):
        return [_schema(v) for v in node]
    return node


def request_body(context, model):
    """The reviewed Gemini turn (gemini.request_body), unchanged in content, in Chat Completions form."""
    if model not in MODELS:
        raise ValueError("UNAPPROVED_MODEL")
    g = gemini.request_body(context)
    prompt, completion = PRICE_CEILING[model]
    return {
        "model": model,
        "messages": [{"role": "system", "content": g["systemInstruction"]["parts"][0]["text"]},
                     {"role": "user", "content": g["contents"][0]["parts"][0]["text"]}],
        "tools": [{"type": "function", "function": {"name": f["name"], "description": f["description"],
                                                    "parameters": _schema(f["parameters"])}}
                  for f in g["tools"][0]["functionDeclarations"]],
        "tool_choice": "required",
        "max_tokens": MAX_TOKENS,
        "reasoning": {"effort": EFFORT, "exclude": True},
        "provider": {"require_parameters": True, "allow_fallbacks": True, "data_collection": "deny", "zdr": True,
                     "max_price": {"prompt": float(prompt), "completion": float(completion), "request": 0}},
    }


def upper_bound(model, body_bytes, max_tokens=MAX_TOKENS):
    """Conservative cost bound in USD. Prompt tokens cannot exceed the request's UTF-8 bytes plus the template
    allowance (byte-level tokenizers). Completion and reasoning tokens cannot exceed max_tokens. The prices cannot
    exceed the max_price ceilings sent with the request."""
    prompt, completion = PRICE_CEILING[model]
    tokens_in = body_bytes + PROMPT_OVERHEAD
    cost = (Decimal(tokens_in) * prompt + Decimal(max_tokens) * completion) / Decimal(1_000_000)
    return cost.quantize(Decimal("0.000000001"), ROUND_CEILING), tokens_in


def identity_ok(reported, requested):
    """The response model must be the requested slug, optionally with a dated snapshot suffix."""
    return isinstance(reported, str) and re.fullmatch(
        re.escape(requested) + r"(?:-[0-9]{2,8}(?:-[0-9]{2}){0,2})?", reported) is not None


def _cost(usage):
    value = usage.get("cost") if isinstance(usage, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        d = Decimal(repr(value)) if isinstance(value, float) else Decimal(value)
    except InvalidOperation:
        return None
    if not d.is_finite() or d < 0 or d >= 1000:
        return None
    text = format(d.normalize(), "f")
    return text if COST.fullmatch(text) else None


def _route(raw):
    value = raw.get("provider") if isinstance(raw, dict) else None
    return value if isinstance(value, str) and ROUTE.fullmatch(value) else None


def _usage(raw):
    usage = raw.get("usage") if isinstance(raw, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("completion_tokens_details")
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    counts = [usage.get("prompt_tokens"), usage.get("completion_tokens"), reasoning, usage.get("total_tokens")]
    counts = [v if type(v) is int and v >= 0 else None for v in counts]
    cost, route = _cost(usage), _route(raw)
    if not any(v is not None for v in counts) and cost is None and route is None:
        return None
    return OpenRouterUsage(*counts, cost=cost, route=route)


def decode_reply(raw, requested):
    """Strictly decode one Chat Completions result into the planner's message shape.
    - Identity: the response model must be the requested model.
    - Exactly one choice, finished by "tool_calls" or "stop".
    - Exactly one function tool call, whose arguments are a JSON object.
    Anything else yields no message, which Guard C rejects; nothing is executed. Free-form content and reasoning
    text are never read into the message."""
    if not isinstance(raw, dict):
        raise ProviderFailure(ProviderIssue.INVALID)
    usage, version = _usage(raw), raw.get("model")
    if version is None or not isinstance(version, str):
        return Reply(None, usage, None, ProviderIssue.INVALID)
    if not identity_ok(version, requested):
        # As in the reviewed Gemini adapter: no message, and the task stops. The substituted model is recorded
        # when it has the form of a model slug, never as arbitrary text.
        return Reply(None, usage, version if SLUG.fullmatch(version) else None, ProviderIssue.MISSING)
    message = None
    choices = raw.get("choices")
    if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
        choice = choices[0]
        reply = choice.get("message")
        if (choice.get("finish_reason") in ("tool_calls", "stop") and "error" not in choice
                and isinstance(reply, dict) and reply.get("role") == "assistant"):
            calls = reply.get("tool_calls")
            if isinstance(calls, list) and len(calls) == 1 and isinstance(calls[0], dict):
                call = calls[0]
                function = call.get("function")
                if call.get("type") == "function" and isinstance(function, dict):
                    name, text = function.get("name"), function.get("arguments")
                    args = None
                    if isinstance(name, str) and isinstance(text, str) and len(text) <= MAX_ARGUMENTS:
                        try:
                            args = json.loads(text)
                        except (ValueError, RecursionError):
                            args = None
                    if isinstance(args, dict):
                        message = {"version": 1, "plan": args.get("plan"), "action": {
                            "name": name, "args": {k: v for k, v in args.items() if k not in ("plan", "reason")}}}
                        if "reason" in args:
                            message["reason"] = args["reason"]
    return Reply(message, usage, version)


class _FileLock:
    """Exclusive operating-system lock held while the ledger is open; released by the system if the process ends."""

    def __init__(self, path):
        self.stream = open(path, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt
                self.stream.seek(1 << 30)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.stream.close()
            raise ValueError("LEDGER_IN_USE") from None

    def release(self):
        if not self.stream.closed:
            self.stream.close()


class SpendLedger:
    """Durable, cumulative request and spending budget for OpenRouter calls, shared by every workspace that names
    the same file.

    - Before a request, a slot holding its conservative upper bound is written and flushed. The request is refused
      when the request cap is reached or when spent + bound would exceed the spending cap.
    - After the request, the slot records what was charged:
      - the reported usage.cost;
      - zero for a documented pre-generation refusal;
      - otherwise the upper bound: timeouts, outages, and replies without a cost.
    - A slot left "sent" by a crash counts at its upper bound when the ledger is next opened.
    - A stop condition is permanent for the ledger. The owner reviews it and authorizes a new ledger.
    - The caps are fixed when the ledger is created. A later open must name the same caps, so they cannot be
      raised silently.
    - The ledger is bound to its budget profile (PROFILES): a qualification ledger never opens as a competition ledger
      or the reverse, so the two budgets are never mixed."""
    FORMAT = "robocraft-openrouter-ledger/1"

    def __init__(self, path, *, cap_usd, cap_requests, profile="qualification"):
        if profile not in PROFILES:
            raise ValueError("LEDGER_PROFILE_INVALID")
        try:
            cap = Decimal(str(cap_usd))
        except InvalidOperation:
            raise ValueError("LEDGER_CAP_INVALID") from None
        if (not cap.is_finite() or cap <= 0 or cap > PROFILES[profile]["hard_cap_usd"] or type(cap_requests) is not int
                or not 1 <= cap_requests <= MAX_REQUEST_CAP):
            raise ValueError("LEDGER_CAP_INVALID")
        cap = format(cap.normalize(), "f")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._file_lock = _FileLock(self.path.with_name(self.path.name + ".lock"))
        try:
            if self.path.exists():
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8"))
                    valid = (data.get("format") == self.FORMAT and isinstance(data.get("requests"), list)
                             and all(isinstance(s, dict) and Decimal(s["reserve_usd"]) >= 0 for s in data["requests"]))
                except (OSError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
                    valid = False
                if not valid:
                    raise ValueError("LEDGER_INVALID")
                if data.get("profile", "qualification") != profile:
                    raise ValueError("LEDGER_PROFILE_MISMATCH")
                if data.get("cap_usd") != cap or data.get("cap_requests") != cap_requests:
                    raise ValueError("LEDGER_CAP_MISMATCH")
                self.data = data
                for slot in self.data["requests"]:
                    if slot["state"] == "sent":  # interrupted: the outcome is unknown, so the bound is counted
                        slot.update(state="settled", charged_usd=slot["reserve_usd"], cost_source="interrupted_upper_bound",
                                    outcome="interrupted")
                self._save()
            else:
                self.data = {"format": self.FORMAT, "profile": profile, "cap_usd": cap, "cap_requests": cap_requests,
                             "created_utc": _now(), "stopped": None, "requests": []}
                self._save()
        except BaseException:
            self._file_lock.release()
            raise

    def _save(self):
        temp = self.path.with_name(self.path.name + ".tmp")
        with temp.open("w", encoding="utf-8") as fh:
            json.dump(self.data, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp, self.path)

    def spent(self):
        return sum((Decimal(s.get("charged_usd") or s["reserve_usd"]) for s in self.data["requests"]), Decimal(0))

    def summary(self):
        with self._lock:
            return {"profile": self.data.get("profile", "qualification"),
                    "requests": len(self.data["requests"]), "cap_requests": self.data["cap_requests"],
                    "spent_usd": str(self.spent()), "cap_usd": self.data["cap_usd"], "stopped": self.data["stopped"]}

    def reserve(self, model, bound):
        with self._lock:
            if self.data["stopped"]:
                raise ProviderFailure(ProviderIssue.QUOTA, detail="LedgerStopped")
            if len(self.data["requests"]) >= self.data["cap_requests"]:
                raise ProviderFailure(ProviderIssue.QUOTA, detail="RequestCapReached")
            if self.spent() + bound > Decimal(self.data["cap_usd"]):
                raise ProviderFailure(ProviderIssue.QUOTA, detail="SpendCapReached")
            n = len(self.data["requests"]) + 1
            self.data["requests"].append({"n": n, "utc": _now(), "model": model, "reserve_usd": str(bound),
                                          "state": "sent"})
            self._save()
            return n

    def settle(self, n, charged, source, outcome, *, stop=None):
        with self._lock:
            slot = self.data["requests"][n - 1]
            slot.update(state="settled", charged_usd=str(charged), cost_source=source, outcome=outcome)
            if stop and not self.data["stopped"]:
                self.data["stopped"] = stop
            self._save()

    def close(self):
        self._file_lock.release()


def _now():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _error(raw):
    """(code, limit_source) from an OpenRouter error object, or (None, None)."""
    error = raw.get("error") if isinstance(raw, dict) else None
    if not isinstance(error, dict):
        return None, None
    code = error.get("code")
    metadata = error.get("metadata")
    source = metadata.get("limit_source") if isinstance(metadata, dict) else None
    return (code if type(code) is int else None), (source if isinstance(source, str) else None)


def classify(status, limit_source=None):
    """(issue, transient) for an HTTP status or an in-body error code."""
    if status == 403 and limit_source in _BUDGET_SOURCES:
        return ProviderIssue.QUOTA, False
    if status in TRANSIENT_STATUS:
        return ProviderIssue.OUTAGE, True
    return _ISSUES.get(status, ProviderIssue.OUTAGE), False


class OpenRouterREST:
    """One bounded HTTPS request through the spending ledger. No redirects, SDK retries, key in a URL, or logging.
    It classifies failures only; the agent loop owns the bounded retry, so retries never nest."""

    def __init__(self, key, ledger, *, paid_usage_approved=False):
        if paid_usage_approved is not True:
            raise ValueError("PAID_USAGE_APPROVAL_REQUIRED")
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise ValueError("OPENROUTER_KEY_REQUIRED")
        if not isinstance(ledger, SpendLedger):
            raise ValueError("SPEND_LEDGER_REQUIRED")
        self._key = key
        self.ledger = ledger
        self._in_flight = Lock()

    def __repr__(self):
        return "OpenRouterREST(key=<hidden>)"

    def request(self, model, body):
        if model not in MODELS or not isinstance(body, dict) or body.get("model") != model:
            raise ValueError("UNAPPROVED_MODEL")
        if not self._in_flight.acquire(blocking=False):
            raise ProviderFailure(ProviderIssue.OUTAGE, detail="in_flight")
        try:
            return self._request(model, body)
        finally:
            self._in_flight.release()

    def _request(self, model, body):
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        bound, tokens_in = upper_bound(model, len(data), body.get("max_tokens", MAX_TOKENS))
        n = self.ledger.reserve(model, bound)  # refuses before any connection when a cap would be exceeded
        started = monotonic()
        conn = HTTPSConnection(HOST, timeout=min(HTTP_TIMEOUT, DEADLINE))
        settled = False
        sock = None

        def settle(charged, source, outcome, stop=None):
            nonlocal settled
            self.ledger.settle(n, charged, source, outcome, stop=stop)
            settled = True

        def beyond_bound(usage, cost, charged):
            """A reported cost above the reserved bound, or reported tokens above the request's bounds. The charge has
            already been incurred upstream and is recorded; the response itself is never used."""
            if cost is not None and charged > bound:
                return "COST_ABOVE_BOUND"
            if isinstance(usage, dict) and (
                    (type(usage.get("prompt_tokens")) is int and usage["prompt_tokens"] > tokens_in) or
                    (type(usage.get("completion_tokens")) is int
                     and usage["completion_tokens"] > body.get("max_tokens", MAX_TOKENS))):
                return "TOKEN_BOUND_EXCEEDED"
            return None

        def remaining():
            left = DEADLINE - (monotonic() - started)
            if left <= 0:
                raise TimeoutError("deadline")
            return left
        try:
            gemini.bounded_request(conn, remaining, "POST", PATH, data, {"Authorization": "Bearer " + self._key,
                                                                         "Content-Type": "application/json"})
            response, sock = gemini.bounded_response(conn, remaining)
            chunks, size = [], 0
            while True:
                remaining()  # checked before every read, also for a double without a real socket
                chunk = response.read1(65536)  # bounded by the deadline through the response's reader (4E.1 final)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_RESPONSE:
                    settle(bound, "upper_bound", "oversized", stop="RESPONSE_OVERSIZED")
                    raise ProviderFailure(ProviderIssue.INVALID)
                chunks.append(chunk)
            try:
                raw = json.loads(b"".join(chunks), parse_float=Decimal)
            except (ValueError, RecursionError):
                raw = None
            if response.status != 200:
                code, source = _error(raw)
                issue, transient = classify(response.status, source)
                cost = _cost(raw.get("usage")) if isinstance(raw, dict) else None
                charged = Decimal(cost) if cost is not None else (Decimal(0) if response.status in NOT_CHARGED else bound)
                stop = beyond_bound(raw.get("usage") if isinstance(raw, dict) else None, cost, charged) or (
                    f"{issue.value}:http_{response.status}" if response.status in _LEDGER_STOP else None)
                settle(charged, "reported" if cost is not None else "not_charged" if response.status in NOT_CHARGED
                       else "upper_bound", f"http_{response.status}", stop=stop)
                raise ProviderFailure(issue, transient=transient and stop is None, detail=f"http_{response.status}")
            if not isinstance(raw, dict):
                settle(bound, "upper_bound", "invalid_body")
                raise ProviderFailure(ProviderIssue.INVALID)
            cost = _cost(raw.get("usage"))
            charged = Decimal(cost) if cost is not None else bound
            source_text = "reported" if cost is not None else "upper_bound"
            code, source = _error(raw)
            choices = raw.get("choices")
            if code is None and isinstance(choices, list):
                inner = [c.get("error") for c in choices if isinstance(c, dict) and isinstance(c.get("error"), dict)]
                if inner:
                    code, source = _error({"error": inner[0]})
                    code = code or 502
            if code is not None:  # an error reported inside an HTTP 200 body: no identity to check, nothing to use
                issue, transient = classify(code, source)
                stop = beyond_bound(raw.get("usage"), cost, charged) or (
                    f"{issue.value}:body_{code}" if code in _LEDGER_STOP else None)
                settle(charged, source_text, f"body_{code}", stop=stop)
                raise ProviderFailure(issue, transient=transient and stop is None, detail="ProviderError")
            # Another model: returned so the decoder records the substituted model; it yields no message.
            stop = "PROVIDER_MODEL_MISMATCH" if not identity_ok(raw.get("model"), model) else beyond_bound(
                raw.get("usage"), cost, charged)
            settle(charged, source_text, "http_200", stop=stop)
            if stop in _BOUND_FAILURES:  # refused: the proposal in this response never reaches the agent
                issue, label = _BOUND_FAILURES[stop]
                raise ProviderFailure(issue, detail=label)
            return raw
        except TimeoutError as exc:
            if not settled:
                settle(bound, "upper_bound", "timeout")
            raise ProviderFailure(ProviderIssue.TIMEOUT, transient=True, detail=type(exc).__name__) from None
        except ssl.SSLCertVerificationError as exc:
            if not settled:
                settle(Decimal(0), "not_sent", "certificate", stop="CERTIFICATE_REFUSED")
            raise ProviderFailure(ProviderIssue.OUTAGE, detail=type(exc).__name__) from None
        except (OSError, HTTPException) as exc:
            if not settled:
                settle(bound, "upper_bound", "connection")
            raise ProviderFailure(ProviderIssue.OUTAGE, transient=True, detail=type(exc).__name__) from None
        except ProviderFailure:
            raise
        except BaseException:
            if not settled:
                settle(bound, "upper_bound", "interrupted")
            raise
        finally:
            conn.close()
            if sock is not None:
                sock.close()  # an abandoned response is closed here; late bytes have nowhere to go


class OpenRouterPlanner:
    """The reviewed Planner interface over OpenRouter, for one allowlisted model."""

    paid_requests = True  # every request may be charged: an interrupted one counts as an attempt (12 December 2026)

    def __init__(self, model_id, transport, *, synthetic_goal: str):
        if model_id not in MODELS:
            raise ValueError("UNAPPROVED_MODEL")
        self.model_id = model_id
        self.transport = transport
        self.synthetic_goal = synthetic_goal

    async def propose(self, context):
        # The host attests the synthetic goal. A reopened unrelated task cannot send its goal.
        if context.goal != self.synthetic_goal:
            raise ProviderFailure(ProviderIssue.CONFIG)
        raw = await asyncio.to_thread(self.transport.request, self.model_id, request_body(context, self.model_id))
        return decode_reply(raw, self.model_id)
