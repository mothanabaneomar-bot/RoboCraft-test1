"""Start the integrated RoboCraft application (Batch 4B.2) on the local loopback interface.

Every start names its workspace explicitly:
  .venv\\Scripts\\python -B tools\\run_app.py --new [--case offers|opening-cash|stress] [--faults 2,3] [--workspace DIR]
      Create a fresh synthetic workspace (DIR must not exist; default private/app-workspaces/<time>-<id>).
  .venv\\Scripts\\python -B tools\\run_app.py --reopen DIR [--faults 2,3]
      Reopen an existing workspace: the same SQLite store, inputs, tasks, versions, approvals, audit events and
      dispatch states. Nothing is copied or republished. Saved planning work is revalidated under the existing
      checkpoint rules (Host.resume_open); a task stopped by a provider outage waits for the pharmacist's resume,
      and an uncertain dispatch is never re-sent, approved or retried automatically.
  The workspace is checked before anything is opened for writing (identity, configuration, store, inputs, clock) and
  locked against a second process. A rejected workspace is left unchanged and the launcher exits with code 2.
  Workspaces created before the durable financial clock (no financial-clock.db) are refused: start a new one.

Execution modes (Batch 4C.2-A). A workspace keeps the mode it was created in. Reopening it in another mode, or with a
different Google configuration, is refused (WORKSPACE_MODE_MISMATCH, WORKSPACE_GOOGLE_MISMATCH):

  mode         planner                             Google Sheets and Gmail                  flags
  controlled   controlled test wire (not a model)  Batch 3 HTTP double: simulated, local    --controlled (default)
  live         Gemini 3.5 Flash-Lite               Batch 3 HTTP double: simulated, local    --live --live-approved --free-project-confirmed
  live-google  Gemini 3.5 Flash-Lite               real, reviewed Batch 3 GoogleDemo        the three live flags + --google CONFIG --google-approved
  openrouter   one allowlisted model via OpenRouter Batch 3 HTTP double: simulated, local    --openrouter MODEL --openrouter-approved
                                                                                             --spend-cap-usd X --request-cap N

There is no fallback between modes. A missing key, an invalid Google configuration, a failed consent or a replaced
Google transport stops the launch (exit code 2) before any workspace is created or opened; nothing switches to the
simulated tools. The page's mode bar, the confirmation dialog and the engineering page name the mode, and every task
records it in the audit trail (event execution_mode) before its first external call.

Controlled mode (default, offline):
  - Synthetic CSV fixtures (docs/templates/csv) copied into a new workspace.
  - The real agent, Guard C, Application, financial engines, approval and dispatch services.
  - The planner is the real GeminiPlanner adapter over the controlled transport (tools/controlled_provider.py):
    not a model, no network. Supplier offers and e-mail use the Batch 3 HTTP doubles: delivery is simulated and the
    simulated sent mail is kept in the workspace, so nothing leaves the computer and a restart sees what was sent.
  - Synthetic financial clock: the fixtures' cutoff (2026-11-29 08:00 UTC) plus the real time elapsed since the
    workspace was created, including time the application was stopped. It never restarts, so a reopened workspace
    never regains offer validity: the fixtures' inputs expire 20 hours after creation.
  - Durable financial-time high-water mark (financial-clock.db, see FinancialClock): no financial time is used before
    the workspace has durably recorded a mark at least that late. A reopen never starts earlier than the mark and
    refuses a computer clock that is behind a reading already recorded (WORKSPACE_CLOCK_BEHIND). This detects a clock
    set back below time the workspace has already recorded; it cannot detect a clock that is wrong in a way no earlier
    reading contradicts, or edits to the workspace's own files.
  - --faults applies to this launch only (it is not stored in the workspace).

Live modes (each needs separate owner authorization; never run by the tests):
  GEMINI_API_KEY must be set in this process's environment; a missing or malformed key stops the launch
  (GEMINI_KEY_REQUIRED). Gemini 3.5 Flash-Lite only, no fallback model.
  .venv\\Scripts\\python -B tools\\run_app.py --new --live --live-approved --free-project-confirmed
      live: supplier offers and e-mail use the HTTP double; nothing is read from or sent to Google.
  .venv\\Scripts\\python -B tools\\run_app.py --new --live --live-approved --free-project-confirmed --google CONFIG --google-approved
      live-google: CONFIG is the owner's Batch 3 demonstration configuration (format of
      docs/evidence/agent-batch-3/demo.example.json; keys used: operator_sid, pharmacy, synthetic_demo_only, spreadsheet,
      sender, recipient, demo_recipients, oauth_clients). The OAuth helper library must be importable (Batch 3 setup:
      private/batch3-oauth-runtime on PYTHONPATH). Before the workspace is opened, four interactive consents are taken
      with the reviewed Batch 3 helper, one scope each: sheets (spreadsheets.readonly), send (gmail.send),
      sender_metadata (gmail.metadata, sender account) and inbox (gmail.readonly, recipient account). The access tokens
      stay in this process's memory, are never shown, logged, stored or sent to the planner, and are not used more than
      TOKEN_USE_LIMIT after consent: later Google calls are refused before any request (OAUTH_TOKEN_EXPIRED) and the
      application must be restarted with --reopen. Offers are read from the sheet's "offers" tab through the reviewed
      import path; the order is sent only after the pharmacist's explicit confirmation, only to the configured
      recipient, which must be in demo_recipients.

OpenRouter mode (owner-approved, 10 December 2026; paid, needs separate owner authorization for every live run):
  OPENROUTER_API_KEY must be set in this process's environment. The key is checked for the documented format only,
  and nothing is contacted at launch.
  MODEL is one of robocraft_agent.openrouter.MODELS. A workspace is bound to its model: reopening it with another
  model is refused (WORKSPACE_MODEL_MISMATCH). There is no fallback to another model or mode.
  Every request passes the durable spending ledger (--spend-ledger, default private/openrouter-spend/ledger.json):
  - its conservative cost upper bound is reserved before sending;
  - the ledger refuses once --request-cap requests have been made or --spend-cap-usd would be exceeded;
  - the caps are fixed when the ledger is created, can never exceed robocraft_agent.openrouter.HARD_CAP_USD, and a
    later launch must name the same caps;
  - authentication, credit, configuration and identity failures stop the ledger permanently.
  .venv\\Scripts\\python -B tools\\run_app.py --new --openrouter openai/gpt-oss-120b --openrouter-approved --spend-cap-usd 0.30 --request-cap 60

Budget profiles (owner-approved, 11 December 2026) for --openrouter and --failover, --budget-profile NAME:
  - qualification (default): OPENROUTER_API_KEY, default ledger private/openrouter-spend/ledger.json, at most 1.50 USD;
  - competition: OPENROUTER_COMPETITION_API_KEY, default ledger private/openrouter-spend/competition.json, at most
    3.00 USD (the judges' reserve).
  Each profile reads only its own key variable. A ledger is bound to the profile it was created under, so the two
  budgets are never mixed (LEDGER_PROFILE_MISMATCH). Use tools\\start_failover.ps1, which asks for the keys with hidden
  input.

The printed address carries a one-time access token in the URL fragment. Open it in a browser on this machine.
"""
import argparse
from collections import defaultdict
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
import hashlib
import http.client
import importlib.util
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import threading
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "tests", ROOT / "tools"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from robocraft_ui import import_review  # noqa: E402
from robocraft_ui.horizon import AMMAN, Period, Invalid, source_period, statement  # noqa: E402
from conftest import CUTOFF, SYNTHETIC_LIMITS, run  # noqa: E402  (reviewed synthetic fixtures)
from test_agent_batch2 import TERMS  # noqa: E402
from test_agent_batch3 import GoogleDouble  # noqa: E402
from test_financial_core import cash_event, draws  # noqa: E402
from test_profit import POLICY  # noqa: E402
from test_risk import MAX_AGE, Change, scenario  # noqa: E402
from controlled_provider import CONTROLLED_ID, controlled_planner  # noqa: E402
from robocraft import load_inputs  # noqa: E402
from robocraft_agent import gemini, google_demo, openrouter  # noqa: E402
from robocraft_agent.application import Application  # noqa: E402
from robocraft_agent.contracts import Rejection  # noqa: E402
from robocraft_agent.failover import APPROVED_ORDER, COOLDOWN_S, MAX_COOLDOWN_S, FailoverPlanner, Health  # noqa: E402
from robocraft_agent.finance import Inputs  # noqa: E402
from robocraft_agent.google_demo import GoogleFailure  # noqa: E402
from robocraft_agent.session import Agent, RETRY_DELAYS  # noqa: E402
from robocraft_agent.storage import Principal  # noqa: E402
from robocraft_ui.host import MODES, Host, LocalStore  # noqa: E402

CASES = ("offers", "opening-cash", "stress", "pharmacy-A", "pharmacy-B", "pharmacy-C")
DEFAULT_GOAL = "جهّز توصية شراء وفق أولوياتي المؤكدة، وافحص الأدلة المتاحة والمخاطر قبل عرضها عليّ."
FORMAT = "robocraft-app-workspace/1"
TENANT = "demo"
META, LOCK, MAIL = "workspace.json", "workspace.lock", "simulated-mail"
TABLES = ("snapshots", "tasks", "evidence", "events", "sheet_status", "deliveries", "forecast_cache")
VALIDITY = timedelta(hours=20)  # the fixtures' valid_until, counted from the cutoff
CLOCK = "financial-clock.db"
LEASE = timedelta(seconds=60)  # the durable mark is written up to this far ahead of the financial time in use
RENEW = timedelta(seconds=30)  # the heartbeat renews the mark when less than this remains
HEARTBEAT = 10.0  # seconds between heartbeat checks while the application runs, also when it is idle
TOLERANCE = timedelta(seconds=60)  # computer-clock step back accepted at reopen; financial time still never goes back
REAL_TRANSPORT = http.client.HTTPSConnection  # google_demo's own transport while nothing has replaced it
GOOGLE_KEYS = ("operator_sid", "pharmacy", "synthetic_demo_only", "spreadsheet", "sender", "recipient", "demo_recipients",
               "oauth_clients")
# (role used by google_demo.request, OAuth client in the configuration, prompt). As in the Batch 3 console, sender
# metadata uses the send client and the sender account; inbox reads use the inbox client and the recipient account.
GOOGLE_ROLES = (
    ("sheets", "sheets", "Google consent 1/4 (sheets, read only): choose the account that can read the synthetic supplier sheet."),
    ("send", "send", "Google consent 2/4 (gmail.send): choose the demonstration SENDER account."),
    ("sender_metadata", "send", "Google consent 3/4 (gmail.metadata): choose the same demonstration SENDER account."),
    ("inbox", "inbox", "Google consent 4/4 (gmail.readonly): choose the demonstration RECIPIENT account."),
)
# Access tokens from the installed-app consent are short-lived and the reused helper does not return their expiry.
# A token is not used after this much time, so an expired token never reaches Google at send time (where a refused
# request after submission would leave the dispatch UNCERTAIN); the call is refused before any request instead.
TOKEN_USE_LIMIT = timedelta(minutes=45)
LAUNCH_TEXT = {"controlled": "controlled provider; simulated Google Sheets and Gmail, nothing leaves this computer",
               "live": "live Gemini planner; simulated Google Sheets and Gmail",
               "live-google": "live Gemini planner; REAL Google Sheets (read only) and Gmail (configured test recipient only)",
               "openrouter": "live OpenRouter planner, PAID within the spending ledger caps; simulated Google Sheets and Gmail",
               "failover": "live Gemini planner with the approved PAID OpenRouter fallbacks within the spending ledger caps; "
                           "simulated Google Sheets and Gmail",
               "failover-google": "live Gemini planner with the approved PAID OpenRouter fallbacks within the spending ledger "
                                  "caps; REAL Google Sheets (read only) and Gmail (configured test recipient only)"}


@dataclass(frozen=True)
class FailoverTransports:
    """The failover modes' provider clients (owner-approved, 11 December 2026): the reviewed Gemini client and the
    OpenRouter client with its spending ledger, which the two paid fallbacks share (one request at a time)."""
    gemini: object
    openrouter: object


def utcnow():
    """Wall clock behind the synthetic financial clock and the workspace checks (tests replace it to simulate downtime)."""
    return datetime.now(UTC)


def ticks():
    """Monotonic seconds for the running financial clock (tests replace it to simulate time passing while running)."""
    return time.monotonic()


class WorkspaceError(Exception):
    """The workspace cannot be created or reopened safely. Raised before anything in it is changed."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


class WorkspaceLock:
    """Exclusive operating-system lock on <workspace>/workspace.lock, held while the application runs. The system
    releases it when the process ends, also after a crash, so a stale lock never blocks recovery."""

    def __init__(self, folder):
        self.stream = open(Path(folder) / LOCK, "a+b")
        try:
            self._lock(True)
        except OSError:
            self.stream.close()
            raise WorkspaceError("WORKSPACE_IN_USE", "another RoboCraft process has this workspace open") from None

    def _lock(self, on):
        if sys.platform == "win32":
            import msvcrt
            # Windows byte-range locks are mandatory: lock a byte far beyond the (empty) file so that the file itself
            # stays readable by other tools while the application runs.
            self.stream.seek(1 << 30)
            msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK if on else msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.stream.fileno(), (fcntl.LOCK_EX | fcntl.LOCK_NB) if on else fcntl.LOCK_UN)

    def release(self):
        if not self.stream.closed:
            try:
                self._lock(False)
            finally:
                self.stream.close()


class WorkspaceMail(GoogleDouble):
    """The Batch 3 HTTP double with its simulated sent mail kept in the workspace, as a real mail provider keeps a
    submitted message across an application restart. Nothing leaves the computer."""

    def __init__(self, inputs, folder):
        super().__init__(inputs)
        # The synthetic judge catalogue embeds the public display name in its SKU.
        # Only the simulated sheet needs this projection. Leave commercial cells intact.
        sku = self.rows[0].index("sku_id")
        source = self.rows[0].index("source_ref")
        for row in self.rows[1:]:
            if (len(row) == len(self.rows[0]) and row[source].startswith("SYNTHETIC-J4-")
                    and row[sku].startswith("RX-") and " " in row[sku]):
                row[-1] = row[sku].split(" ", 1)[1]
        self.folder = Path(folder)
        self.folder.mkdir(exist_ok=True)
        self.posts.extend(p.read_bytes() for p in sorted(self.folder.glob("sent-*.eml")))

    def request(self, method, path, data, headers):
        count = len(self.posts)
        try:
            super().request(method, path, data, headers)
        finally:  # a message that reached the simulated provider is kept even if the reply is lost
            for n in range(count, len(self.posts)):
                target = self.folder / f"sent-{n + 1:04d}.eml"
                temp = target.with_suffix(".tmp")
                temp.write_bytes(self.posts[n])
                os.replace(temp, target)


def operator_sid():
    """The current Windows account's SID: the Batch 3 console's operator check (tools/demo_batch3.windows_sid)."""
    from demo_batch3 import windows_sid
    return windows_sid()


class GoogleAccess:
    """Real Google Sheets and Gmail access for the live-google mode, from the owner's Batch 3 demonstration
    configuration (format of docs/evidence/agent-batch-3/demo.example.json; only GOOGLE_KEYS are used, and the
    configuration is checked as the Batch 3 console checks it). Nothing is contacted while checking.

    Consent uses the reviewed Batch 3 helper (tools/demo_batch3.oauth: one scope per grant, loopback consent in the
    browser, granted scope verified). Access tokens stay in this object's memory: they are passed only to
    google_demo.request through token(), never written, logged, shown in the page or sent to the planner. The
    workspace is bound to a digest of the spreadsheet, sender and recipient, not to the values themselves."""

    def __init__(self, path, *, operator=operator_sid):
        try:
            cfg = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            if type(cfg) is not dict or any(k not in cfg for k in GOOGLE_KEYS):
                raise ValueError
        except (OSError, ValueError, UnicodeError):
            raise WorkspaceError("GOOGLE_CONFIG_INVALID", "the Google configuration is unreadable, not JSON or incomplete") from None
        if cfg["synthetic_demo_only"] is not True or cfg["pharmacy"] != TENANT:
            raise WorkspaceError("GOOGLE_CONFIG_INVALID", f"synthetic_demo_only must be true and pharmacy must be {TENANT!r}")
        if any(type(cfg[k]) is not str or "REPLACE_WITH" in cfg[k] for k in ("operator_sid", "spreadsheet", "sender", "recipient")):
            raise WorkspaceError("GOOGLE_CONFIG_INVALID", "operator_sid, spreadsheet, sender and recipient must be set "
                                 "(the example placeholders are not accepted)")
        try:  # the reviewed adapter's own checks: sheet identifier and address format, sender different from recipient
            google_demo.GoogleDemo(TENANT, cfg["spreadsheet"], None, cfg["sender"], cfg["recipient"], None)
        except Rejection:
            raise WorkspaceError("GOOGLE_CONFIG_INVALID", "malformed spreadsheet identifier or address, or the sender "
                                 "equals the recipient") from None
        if type(cfg["demo_recipients"]) is not list or cfg["recipient"] not in cfg["demo_recipients"]:
            raise WorkspaceError("GOOGLE_RECIPIENT_NOT_ALLOWED", "the recipient is not in demo_recipients")
        clients = cfg["oauth_clients"]
        if type(clients) is not dict or any(type(clients.get(c)) is not str or not Path(clients[c]).is_file()
                                            for _, c, _ in GOOGLE_ROLES):
            raise WorkspaceError("GOOGLE_CONFIG_INVALID", "oauth_clients must name an existing OAuth client file for "
                                 "sheets, send and inbox")
        if operator() != cfg["operator_sid"]:
            raise WorkspaceError("GOOGLE_OPERATOR_DENIED", "operator_sid does not match this Windows account")
        self.spreadsheet, self.sender, self.recipient = cfg["spreadsheet"], cfg["sender"], cfg["recipient"]
        self._clients = {role: Path(clients[client]) for role, client, _ in GOOGLE_ROLES}
        self._tokens = {}
        self.monotonic = time.monotonic

    def __repr__(self):
        return "GoogleAccess(<configured; values not shown>)"

    def binding(self):
        """Digest of the external targets a live-google workspace is bound to."""
        return hashlib.sha256(json.dumps([self.spreadsheet, self.sender.lower(), self.recipient.lower()]).encode()).hexdigest()

    def consent(self, obtain=None, *, out=None):
        """One interactive consent per role, before any workspace is opened. obtain(client_file, role) returns an
        access token (default: the reviewed Batch 3 helper); any failure stops the launch."""
        if obtain is None:
            if importlib.util.find_spec("google_auth_oauthlib") is None:
                raise WorkspaceError("GOOGLE_OAUTH_RUNTIME_MISSING", "google-auth-oauthlib is not importable; put "
                                     "private/batch3-oauth-runtime on PYTHONPATH (Batch 3 setup)")
            from demo_batch3 import oauth as obtain
        for role, _, prompt in GOOGLE_ROLES:
            print(prompt, file=out or sys.stderr, flush=True)
            try:
                token = obtain(self._clients[role], role)
            except GoogleFailure as exc:
                raise WorkspaceError("GOOGLE_CONSENT_FAILED", f"{role}: {exc.code}") from None
            if not isinstance(token, str) or not token:
                raise WorkspaceError("GOOGLE_CONSENT_FAILED", f"{role}: no access token")
            self._tokens[role] = (token, self.monotonic())

    def token(self, role):
        """The access token for one role, for google_demo.request only. Missing or older than TOKEN_USE_LIMIT: refused
        before any request is made."""
        entry = self._tokens.get(role)
        if entry is None:
            raise GoogleFailure("OAUTH_CONSENT_REQUIRED", before_submission=True)
        if self.monotonic() - entry[1] > TOKEN_USE_LIMIT.total_seconds():
            raise GoogleFailure("OAUTH_TOKEN_EXPIRED", before_submission=True)
        return entry[0]


def check_integrations(mode, google):
    """No silent switching: the mode alone decides the integrations, and real ones use google_demo's real transport."""
    if mode not in MODES:
        raise ValueError("unknown execution mode")
    if (MODES[mode]["integrations"] == "google") != (google is not None):
        raise ValueError("a Google configuration is required by, and used only in, the live-google mode")
    if google is not None and google_demo.HTTPSConnection is not REAL_TRANSPORT:
        raise WorkspaceError("INTEGRATION_TRANSPORT_REPLACED", "the Google HTTPS transport was replaced in this process "
                             "(for example by the simulated double); start a new process")


class FinancialClock:
    """The workspace's synthetic financial clock with a durable high-water mark (<workspace>/financial-clock.db).

    - Financial time = this launch's start plus the larger of the monotonic and the computer-clock time elapsed since
      the launch, and never decreases. A computer clock set back while the application runs cannot move it back; time
      while the computer sleeps (when the monotonic clock may stop) still counts.
    - No financial time is returned before the record holds a mark at least that late: a SQLite commit
      (synchronous=FULL), written up to LEASE ahead. Every caller, including approval and dispatch preparation, only
      ever sees time the record already covers. A heartbeat renews the mark while the application runs, also when it
      is idle, so an abrupt stop leaves a mark later than any time used. The latest computer-clock reading is recorded
      with it. A clean close records the exact financial time at closing (later than any time used) and retires
      the clock.
    - If the record cannot be written, no financial time is returned (FINANCIAL_CLOCK_UNAVAILABLE): the operation that
      needed it is refused and nothing is recorded or sent.
    """

    def __init__(self, folder, identity, start, launched, computer, *, create=False):
        self.path, self.identity = Path(folder) / CLOCK, identity
        self.start, self.launched, self.origin = start, launched, ticks()
        self.latest, self.mark, self.computer = start, None, max(computer, launched)
        self.guard, self.stopping, self.closed, self.db = threading.Lock(), threading.Event(), False, None
        try:
            self.db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode={'rwc' if create else 'rw'}", uri=True,
                                      timeout=10, isolation_level=None, check_same_thread=False)
            self.db.execute("PRAGMA synchronous=FULL")
            if create:
                self.db.execute("CREATE TABLE clock(id INTEGER PRIMARY KEY CHECK (id = 1), workspace TEXT NOT NULL, "
                                "financial TEXT NOT NULL, computer TEXT NOT NULL)")
                self.db.execute("INSERT INTO clock VALUES (1, ?, ?, ?)",
                                (identity, (start + LEASE).isoformat(), self.computer.isoformat()))
            self._record(start + LEASE, self.computer)
        except (sqlite3.Error, OSError):
            if self.db:
                self.db.close()
            raise WorkspaceError("WORKSPACE_CLOCK_UNWRITABLE", "the financial clock record cannot be written") from None
        self.thread = threading.Thread(target=self._beat, name="financial-clock", daemon=True)
        self.thread.start()

    def __call__(self):
        return self._advance(timedelta(0))

    def _advance(self, ahead):
        with self.guard:
            if self.closed:
                raise Rejection("FINANCIAL_CLOCK_UNAVAILABLE")
            computer = self._tick()
            if self.latest + ahead > self.mark:
                try:
                    self._record(self.latest + LEASE, computer)
                except (sqlite3.Error, OSError):
                    raise Rejection("FINANCIAL_CLOCK_UNAVAILABLE") from None
            return self.latest

    def _tick(self):
        """Advance `latest` to the current financial time; return the latest computer-clock reading."""
        computer = utcnow()
        elapsed = max(timedelta(seconds=ticks() - self.origin), computer - self.launched)
        self.latest = max(self.latest, self.start + elapsed)
        return max(self.computer, computer)

    def _record(self, mark, computer):
        changed = self.db.execute("UPDATE clock SET financial=?, computer=? WHERE id=1 AND workspace=?",
                                  (mark.isoformat(), computer.isoformat(), self.identity)).rowcount
        if changed != 1:
            raise sqlite3.DatabaseError("financial clock record missing")
        self.mark, self.computer = mark, computer

    def _beat(self):
        while not self.stopping.wait(HEARTBEAT):
            try:
                self._advance(RENEW)
            except Rejection:
                pass  # financial use is refused until the record can be written again

    def close(self):
        self.stopping.set()
        self.thread.join()
        with self.guard:
            if self.closed:
                return
            self.closed = True
            try:  # the clock is retired: the financial time now is later than any time it returned
                computer = self._tick()
                self._record(self.latest, computer)
            except (sqlite3.Error, OSError):
                pass  # the renewed mark, later than any time used, stays
            finally:
                self.db.close()


class AppHost(Host):
    """The host of one workspace. Closing it retires its financial clock and releases the workspace lock."""

    def __init__(self, *args, folder, lock, clock=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.folder, self.workspace_lock, self.clock = Path(folder), lock, clock
        self._confirmation = ContextVar("local_input_verification", default=None)

    def confirm(self, key, order, recipient):
        # Only local files may reuse their decode. Never cache a decision,
        # consent, supplier read, receipt, or the result of a financial gate.
        principal = self.app.principal(human=True)
        scope = (principal, key, order, recipient, {})
        mark = self._confirmation.set(scope)
        try:
            return super().confirm(key, order, recipient)
        finally:
            scope[-1].clear()
            self._confirmation.reset(mark)

    def _release_workspace(self):
        try:
            if self.clock:
                self.clock.close()
        finally:
            self.workspace_lock.release()


def check_planner(mode, model, transport):
    """The OpenRouter mode needs one allowlisted model and the real OpenRouter transport; other modes take no model.
    The failover modes need the Gemini client and the real OpenRouter transport; their models are the approved order."""
    if mode not in MODES:
        raise ValueError("unknown execution mode")
    if MODES[mode]["planner"] == "openrouter":
        if model not in openrouter.MODELS or not isinstance(transport, openrouter.OpenRouterREST):
            raise ValueError("the openrouter mode needs an allowlisted model and the OpenRouter transport")
    elif model is not None:
        raise ValueError("a planner model is chosen only in the openrouter mode")
    if MODES[mode]["planner"] == "failover" and not (
            isinstance(transport, FailoverTransports) and transport.gemini is not None
            and isinstance(transport.openrouter, openrouter.OpenRouterREST)):
        raise ValueError("the failover modes need the Gemini client and the OpenRouter transport with its ledger")


def configured(mode, model=None, ledger=None):
    """Configured limits, read from the code (not measured values)."""
    turn = inspect.signature(Agent.__init__).parameters["planner_timeout"].default
    if MODES[mode]["planner"] == "failover":
        names = {APPROVED_ORDER[0]: "Gemini 3.5 Flash-Lite", **{m: openrouter.LABELS[m] for m in APPROVED_ORDER[1:]}}
        s = ledger.summary()
        rows = [["حد الإنفاق المعتمد في التطبيق", f"{s['cap_usd']} دولار أمريكي و{s['cap_requests']} طلبًا كحد أقصى "
                                                   "للنموذجين البديلين معًا، في سجل إنفاق دائم مشترك بين المهام"],
                ["سقف السعر المرسل مع كل طلب مدفوع", "؛ ".join(
                    f"{names[m]}: {openrouter.PRICE_CEILING[m][0]} / {openrouter.PRICE_CEILING[m][1]}" for m in APPROVED_ORDER[1:])
                 + " دولار أمريكي لكل مليون توكن (إدخال / إخراج)"]]
        failover_rows = [
            ["ترتيب النماذج المعتمد", " ← ".join(f"{names[m]} ({'مجاني' if i == 0 else 'مدفوع'})"
                                                  for i, m in enumerate(APPROVED_ORDER))],
            ["قاعدة الانتقال", "انتقال تلقائي واحد على الأكثر في المهمة، فورًا ودون انتظار، عند تعذّر الخدمة أو تجاوز حد "
                              "الطلبات أو غياب النموذج فقط؛ لا انتقال عند رفض الاعتماد أو حد الإنفاق أو رد غير صالح. "
                              "تبقى المهمة بعده على النموذج البديل حتى نهايتها"],
            ["قاطع الدائرة", f"يُستبعد النموذج المتعثر {COOLDOWN_S:g} ث، وتتضاعف المدة مع كل تعثر متتالٍ حتى "
                             f"{MAX_COOLDOWN_S:g} ث؛ يُجرَّب بعدها بطلب فعلي واحد، ولا فحص في الخلفية"]]
        return {"http_timeout": f"{gemini.DEADLINE} ث (Gemini) و{openrouter.DEADLINE} ث (OpenRouter) للطلب كاملًا، منها "
                                f"{gemini.CONNECT_TIMEOUT} ث على الأكثر لإنشاء الاتصال", "turn_timeout": f"{turn:g} ث",
                "retry_delays": " ثم ".join(f"{x:g} ث" for x in RETRY_DELAYS) + " (عند عدم توفر بديل، أو بعد الانتقال)",
                "max_attempts": len(RETRY_DELAYS) + 1, "model": APPROVED_ORDER[0], "chain": list(APPROVED_ORDER),
                "provider": "Gemini 3.5 Flash-Lite عبر Gemini Developer API، مع بديلين مدفوعين عبر OpenRouter",
                "api": "Gemini وOpenRouter", "billing": True, "failover": True, "cost_unit": "رصيد OpenRouter (credits)",
                "providers": {APPROVED_ORDER[0]: "Gemini", **{m: "OpenRouter" for m in APPROVED_ORDER[1:]}},
                "free_models": [APPROVED_ORDER[0]],
                "source": "شيفرة التطبيق الحالية (robocraft_agent/failover.py وgemini.py وopenrouter.py وsession.py)",
                "billing_rows": rows, "failover_rows": failover_rows}
    if MODES[mode]["planner"] == "openrouter":
        prompt, completion = openrouter.PRICE_CEILING[model]
        rows = [["سقف السعر المرسل مع كل طلب", f"{prompt} / {completion} دولار أمريكي لكل مليون توكن (إدخال / إخراج)"],
                ["قيود التوجيه", "النموذج المطلوب وحده؛ كل المعاملات مدعومة (require_parameters)؛ "
                                 "دون جمع بيانات (data_collection=deny)؛ دون احتفاظ بالبيانات (zdr)"]]
        if ledger is not None:
            s = ledger.summary()
            rows.insert(0, ["حد الإنفاق المعتمد في التطبيق", f"{s['cap_usd']} دولار أمريكي و{s['cap_requests']} طلبًا "
                                                             "كحد أقصى، في سجل إنفاق دائم مشترك بين المهام"])
        return {"http_timeout": f"{openrouter.DEADLINE} ث للطلب كاملًا، منها {openrouter.HTTP_TIMEOUT} ث على الأكثر لإنشاء "
                                "الاتصال", "turn_timeout": f"{turn:g} ث",
                "retry_delays": " ثم ".join(f"{x:g} ث" for x in RETRY_DELAYS), "max_attempts": len(RETRY_DELAYS) + 1,
                "model": model, "provider": f"{openrouter.LABELS[model]} ({model}) عبر OpenRouter",
                "api": "OpenRouter", "billing": True, "cost_unit": "رصيد OpenRouter (credits)",
                "source": "شيفرة التطبيق الحالية (robocraft_agent/openrouter.py و session.py)", "billing_rows": rows}
    live = MODES[mode]["planner"] == "gemini"
    return {"http_timeout": f"{gemini.DEADLINE} ث للطلب كاملًا، منها {gemini.CONNECT_TIMEOUT} ث على الأكثر لإنشاء الاتصال"
                            + ("" if live else " (لا ينطبق على المزوّد المضبوط)"),
            "turn_timeout": f"{turn:g} ث", "retry_delays": " ثم ".join(f"{x:g} ث" for x in RETRY_DELAYS),
            "max_attempts": len(RETRY_DELAYS) + 1, "model": gemini.CANDIDATES[1] if live else CONTROLLED_ID,
            "provider": "Gemini 3.5 Flash-Lite عبر Gemini Developer API" if live
            else "مزوّد اختبار مضبوط محلي (ليس نموذج ذكاء اصطناعي)"}


def _open(folder, lock, identity, start, launched, computer, *, failures, patch, mode, transport, clock=None,
          create=False, google=None, model=None, experiment=None):
    """Application and host over the workspace's own store, inputs and financial clock, with the integrations of the
    mode: the simulated mail double, or the real adapter with `google` (GoogleAccess). Publishes nothing. `start` is
    this launch's initial financial time; `clock` (tests only) replaces the durable clock, and a workspace built with
    it has no clock record, so it is never reopened."""
    check_integrations(mode, google)
    if experiment is not None and (mode != "controlled" or google is not None or clock is not None):
        raise WorkspaceError("SIMULATION_ONLY", "local workbook requires an isolated simulator")
    durable = None if clock else FinancialClock(folder, identity, start, launched, computer, create=create)
    try:
        inputs = folder / "inputs"
        if google is not None:
            # The reviewed Batch 3 adapter over google_demo's own HTTPS transport. Companion financial files stay local;
            # the sheet supplies offers only (DemoOperations.refresh).
            api, recipient = None, google.recipient
            provider = google_demo.GoogleDemo(TENANT, google.spreadsheet, inputs, google.sender, recipient, google.token)
        else:
            api = WorkspaceMail(inputs, folder / MAIL)
            if experiment is None:
                patch(google_demo, "HTTPSConnection", lambda host, timeout: api)
            recipient = api.profile
            provider = google_demo.GoogleDemo(TENANT, "sheetOne", inputs, "sender@example.invalid", recipient,
                                              google_demo.LocalOnly(api) if experiment is not None else
                                              lambda role: "private.test-token." + role)
        # The pharmacist may send to the one configured recipient only; the planner has no dispatch tool at all.
        principal = Principal(TENANT, "pharmacist", True, frozenset({recipient}))
        app = Application(LocalStore(folder / "app.db"), lambda: principal, now=clock or durable, demo=provider)
        def current(snapshot):
            try:
                scope = host._confirmation.get()
                if scope is None:
                    _check_inputs(snapshot, inputs)
                    return
                # _inputs verifies the payload digest on every call. The
                # snapshot binds cutoff, horizon, supplier identity and budget.
                stored = app._inputs(snapshot)
                if stored.experiment is None:
                    _check_inputs(snapshot, inputs, stored=stored)
                    return
                principal, key, order, target, verified = scope
                if principal != app.principal(human=True) or target != host.recipient:
                    raise Rejection("RECIPIENT_DENIED")
                binding = (principal.pharmacy, key, order, target, snapshot["ref"], snapshot["revision"])
                # Re-read all files at EACH gate. No size/mtime shortcut.
                if (hashlib.sha256((inputs / "source.xlsx").read_bytes()).hexdigest()
                        != stored.experiment["workbook_sha256"]
                        or csv_identity(inputs) != stored.experiment["derived_files"]):
                    raise Rejection("BUDGET_STALE")
                if verified.get("binding") != binding:
                    _check_inputs(snapshot, inputs, stored=stored)
                    verified["binding"] = binding
            except (WorkspaceError, OSError) as exc:
                raise Rejection("BUDGET_STALE") from exc
        app.check_budget_source = current
        if MODES[mode]["planner"] == "gemini":
            planner_for = lambda goal: gemini.GeminiPlanner(gemini.CANDIDATES[1], transport, synthetic_goal=goal)  # noqa: E731
        elif MODES[mode]["planner"] == "openrouter":
            planner_for = lambda goal: openrouter.OpenRouterPlanner(model, transport, synthetic_goal=goal)  # noqa: E731
        elif MODES[mode]["planner"] == "failover":
            # One breaker registry for this running application; one failover planner per task, in the approved order.
            health = Health()
            planner_for = lambda goal: FailoverPlanner(  # noqa: E731
                (gemini.GeminiPlanner(APPROVED_ORDER[0], transport.gemini, synthetic_goal=goal),
                 *(openrouter.OpenRouterPlanner(m, transport.openrouter, synthetic_goal=goal) for m in APPROVED_ORDER[1:])),
                health, ledger=transport.openrouter.ledger)
        else:
            planner_for = lambda goal: controlled_planner(goal, failures)  # noqa: E731
        failover = MODES[mode]["planner"] == "failover"
        config = configured(mode, model, transport.ledger if model else transport.openrouter.ledger if failover else None)
        host = AppHost(app, planner_for, inputs_dir=inputs, recipient=recipient, mode=mode, config=config,
                       folder=folder, lock=lock, clock=durable)
        return host, api
    except BaseException:
        if durable:
            durable.close()
        raise


def workbook_evidence(book, original, report, received, period):
    def result(r):
        return {v.capability: v.state for v in r.readiness}
    source = statement(original)
    return dict(workbook_sha256=hashlib.sha256(book.read_bytes()).hexdigest(),
                imported_at=received.isoformat(), cutoff=original.as_of.isoformat(),
                source_end=source.horizon_end.isoformat(), authority=str(source.budget_remaining),
                days=period.days, end=period.end.isoformat(), source_validation=result(original),
                derived_validation=result(report), derived_files=csv_identity(book.parent))


def csv_identity(folder):
    return {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted(folder.glob("*.csv"))}


def dated_inputs(path, period, now, *, discover=False):
    # First read is for discovery only. Validate the entire source at its true cutoff.
    probe = run(path / "policy.csv" if path.is_dir() else path, as_of=now, business_tz=AMMAN)
    import_review.diagnostics(probe, probe=True)
    if discover:
        period, now = source_period(probe, now, period.days)
    # Only these post-decode validation issues may differ at the source cutoff.
    # In particular, never replay originals after a skipped or malformed row.
    workbook = path.is_file() and path.suffix.lower() == ".xlsx"
    replay = (workbook and not probe.applied_reviews and all(i.code in {
                  "HORIZON", "EXPIRED_QUOTE", "OFFER_TIMING", "PAST_CASH_EVENT"
              } for i in probe.issues))
    if workbook:
        from io import BytesIO
        from zipfile import ZipFile
        from defusedxml import ElementTree
        from robocraft.contracts import TABLES
        from robocraft.validation import analyze
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if not probe.originals or any(r.origin.digest != digest or r.origin.filename != path.name for r in probe.originals):
            raise Invalid("تغيّر المصنف أثناء التحقق.")
        # The frozen reader already checked the archive and resolved the sheets.
        # Only reuse decoded originals within this call. Current workbooks still
        # use the actual clock in period.check/bind and a fresh CSV read in build.
        with ZipFile(BytesIO(data)) as archive:
            index = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
        names = [s.get("name") for s in index.findall(f"{ns}sheets/{ns}sheet")]
        if not discover and (missing := sorted(set(TABLES) - set(names))):
            raise Invalid("أوراق مطلوبة مفقودة من المصنف: " + "، ".join(missing))
        if len(names) != len(TABLES) or set(names) != set(TABLES):
            raise Invalid("يجب أن يضم المصنف أوراق القالب الثلاث عشرة.")
    elif path.is_file():
        raise Invalid("يلزم مصنف XLSX أو مجلد جداول CSV.")
    cutoff = period.check(probe, now)
    if replay:
        # Same context as conftest.run. Re-evaluate ALL originals, never just
        # rows accepted at upload time. No state shared across requests.
        report = analyze(probe.originals, (), TENANT, cutoff.astimezone(UTC),
                         {t: timedelta(days=300) for t in TABLES}, SYNTHETIC_LIMITS,
                         (), names, business_tz=AMMAN)
    else:
        report = run(path, as_of=cutoff, business_tz=AMMAN)
    import_review.diagnostics(report)
    base = Inputs(report, TERMS, {}, MAX_AGE, SYNTHETIC_LIMITS, cutoff + VALIDITY,
                  cost_policy=POLICY, scenarios=())
    return period.bind(base, now, VALIDITY)


def build(folder, *, case="offers", failures=(), patch=setattr, mode="controlled", transport=None, clock=None,
          google=None, model=None, imported=None, period=None, confirmation=None, experiment=None, _staged=None):
    """Create a fresh synthetic workspace and return (host, google_double), the double being None in live-google mode.
    The folder must not exist yet. `patch` installs the HTTP double (monkeypatch in tests)."""
    # Only the local intake launcher supplies the private, prevalidated staging directory.
    if (google is not None and imported is not None and period is None
            or experiment is not None and (not period or mode != "controlled" or google is not None or clock is not None)):
        raise WorkspaceError("SIMULATION_ONLY", "workbook simulations cannot use external services")
    if period is not None and (case != "imported" or not isinstance(period, Period)):
        raise ValueError("analysis period requires staged import")
    if (imported is None and case not in CASES) or (imported is not None and case != "imported"):
        raise ValueError("unknown case")
    check_integrations(mode, google)  # before anything is created
    check_planner(mode, model, transport)
    folder = Path(folder)
    try:
        folder.mkdir(parents=True)
    except FileExistsError:
        raise WorkspaceError("WORKSPACE_EXISTS", "a new workspace needs a new folder; use --reopen for an existing one") from None
    lock = WorkspaceLock(folder)
    host = None
    try:
        source = ROOT / "docs/templates/csv"
        if imported is not None:
            source = Path(imported)
        elif case.startswith("pharmacy-"):
            source = ROOT / "docs/evidence/product-2026-12-13/datasets" / case[-1]
        inputs = Path(shutil.copytree(source, folder / "inputs"))
        if case == "opening-cash":
            # FIN-INT-01: a 2.000 JOD payment recorded at the opening instant, inclusion not stated.
            cash_event(inputs, "SYNTHETIC-opening-payment", "EXISTING_PAYABLE", "2.000", CUTOFF.isoformat().replace("+00:00", "Z"))
        created, identity = utcnow(), uuid4().hex
        reference = created
        if experiment is not None:
            reference = datetime.fromisoformat(experiment["cutoff"])
            if (not reference <= datetime.fromisoformat(experiment["imported_at"]) <= created
                    or experiment["days"] != period.days or experiment["end"] != period.end.isoformat()
                    or hashlib.sha256((inputs/"source.xlsx").read_bytes()).hexdigest() != experiment["workbook_sha256"]
                    or csv_identity(inputs) != experiment["derived_files"]):
                raise Invalid("تغيّر مصدر التجربة أو مدتها أو توقيت الاستيراد. أعد التحقق من المصنف.")
            experiment = dict(experiment, created_at=created.isoformat())
        if _staged is not None:
            # Private hand-off from this POST only, after verifying every copied
            # byte above. Direct builds, current imports and recovery read afresh.
            dated, bound = _staged
            if (experiment is None or dated.report.tenant_id != TENANT or dated.report.as_of != reference
                    or bound != (source, period, experiment["workbook_sha256"], experiment["derived_files"])
                    or dated.experiment is not None or dated.terms.horizon_days != period.days):
                raise Invalid("لم تتطابق هوية بيانات التجربة بعد النسخ.")
        else:
            dated = dated_inputs(inputs, period, reference) if period else None
        if experiment is not None:
            if dated.report.as_of != reference or str(statement(dated.report).budget_remaining) != experiment["authority"]:
                raise Invalid("تغيّر القطع أو سقف البيان الأصلي.")
            dated = replace(dated, experiment=experiment)
        if dated:
            proof, _ = import_review.evidence(dated.report, period.days, inputs)
            if proof != confirmation:
                raise Invalid("تحتاج هذه النسخة إلى مراجعة وتأكيد جديدين.")
            if not (inputs/"source.xlsx").exists():
                original = folder/"original"
                original.mkdir()
                for path in inputs.glob("*.csv"):
                    shutil.copyfile(path, original/path.name)
        # Current imports must not regain time between the statement cutoff and launch.
        start = reference if dated else CUTOFF
        host, api = _open(folder, lock, identity, start, created, created, failures=failures, patch=patch, mode=mode,
                          transport=transport, clock=clock, create=True, google=google, model=model, experiment=experiment)
        # Bind the store to this workspace: the first snapshot is content-addressed and identical in every new
        # workspace of a case, so the store also carries the workspace's random identifier in its SQLite header
        # (user_version, otherwise unused; no schema change).
        store_id = int(identity[:8], 16) & 0x7FFFFFFF or 1
        with host.app.store.transaction(write=True) as db:
            db.execute(f"PRAGMA user_version={store_id}")
        stress = (scenario("PRICE", changes=(Change("offers", ("OFF-C",), "pack_price", "11.000"),)),) if case == "stress" else ()
        origin = host.app.publish(dated or Inputs(run(inputs), TERMS, draws(), MAX_AGE, SYNTHETIC_LIMITS, CUTOFF + VALIDITY,
                                         cost_policy=POLICY, scenarios=stress))
        # Written last: a folder without it is an incomplete creation and is never reopened.
        meta = {"format": FORMAT, "id": identity, "store_id": store_id, "case": case, "mode": mode, "tenant": TENANT,
                "created_at": created.isoformat(), "cutoff": CUTOFF.isoformat(), "origin_snapshot": origin,
                "clock": "cutoff + real time since created_at, including time the application was stopped"}
        if dated:
            if proof:
                meta["review"] = dict(proof, actor=host.app.principal(human=True).actor,
                                      confirmed_at=created.isoformat(), snapshot=origin)
            meta.update(cutoff=dated.report.as_of.isoformat(), days=period.days,
                        clock="current UTC with durable high-water mark")
            if experiment is not None:
                meta.update(experiment=experiment, clock="local simulation from statement cutoff plus elapsed time")
            bind_review(host, meta)
        if google is not None:
            meta["google"] = google.binding()  # digest of spreadsheet, sender and recipient; reopen must match it
        if model is not None:
            meta["planner_model"] = model  # reopen must name the same model; no substitution across restarts
        if MODES[mode]["planner"] == "failover":
            meta["planner_chain"] = list(APPROVED_ORDER)  # reopen must use the same approved order
        temp = folder / (META + ".tmp")
        temp.write_text(json.dumps(meta, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(temp, folder / META)
        return host, api
    except BaseException:
        host.close() if host else lock.release()
        raise


def bind_review(host, meta):
    host.dated_import = True
    host.experiment = meta.get("experiment")
    host.import_review = meta.get("review")
    expected = (host.import_review or {}).get("offers", import_review.fingerprint([]))
    host.app.external.review_offers = lambda report: import_review.old_offers(report) == expected


def _metadata(folder):
    try:
        meta = json.loads((folder / META).read_text(encoding="utf-8"))
        if meta.get("format") != FORMAT:
            raise WorkspaceError("WORKSPACE_FORMAT_UNSUPPORTED", f"format {meta.get('format')!r}, expected {FORMAT}")
        created = datetime.fromisoformat(meta["created_at"])
        if (meta["case"] not in (*CASES, "imported") or meta["mode"] not in MODES or meta["tenant"] != TENANT
                or not isinstance(meta["origin_snapshot"], str) or type(meta["store_id"]) is not int
                or created.tzinfo is None):
            raise ValueError
        if (MODES[meta["mode"]]["planner"] == "openrouter") != ("planner_model" in meta) or (
                "planner_model" in meta and meta["planner_model"] not in openrouter.MODELS):
            raise ValueError
        if (MODES[meta["mode"]]["integrations"] == "google") != ("google" in meta) or (
                "google" in meta and not (type(meta["google"]) is str and re.fullmatch(r"[0-9a-f]{64}", meta["google"]))):
            raise ValueError
    except WorkspaceError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise WorkspaceError("WORKSPACE_METADATA_INVALID", f"{META} is unreadable or incomplete") from None
    return meta, created


def check_review(db, folder, meta):
    # Check against revision one. Later revisions can carry budget and supplier changes.
    row = db.execute("SELECT pharmacy, revision, ref, payload FROM snapshots WHERE pharmacy=? AND revision=1",
                     (TENANT,)).fetchone()
    try:
        first = Application(None, None)._inputs(dict(zip(("pharmacy", "revision", "ref", "payload"), row)))
        if first.experiment != meta.get("experiment"):
            raise ValueError
        if first.experiment is not None and (meta["mode"] != "controlled"
                or first.experiment["created_at"] != meta["created_at"]
                or first.experiment["cutoff"] != meta["cutoff"] or first.experiment["days"] != meta["days"]):
            raise ValueError
        original = folder/"original" if (folder/"original").is_dir() else folder/"inputs"
        proof, _ = import_review.evidence(first.report, meta["days"], original)
        expected = dict(proof, snapshot=meta["origin_snapshot"], actor="pharmacist",
                        confirmed_at=meta["created_at"]) if proof else None
        if meta.get("review") != expected:
            raise ValueError
    except (ValueError, Rejection, OSError):
        raise WorkspaceError("WORKSPACE_REVIEW_INVALID", "missing or mismatched dated record confirmation") from None


def _check_store(path, meta):
    """Checks of the store with reads only: integrity, schema, and that it is this workspace's store. Returns the time
    of the latest recorded event (wall clock, or None) and the latest published snapshot row."""
    if not path.is_file():
        raise WorkspaceError("WORKSPACE_DATABASE_MISSING", "app.db not found")
    try:
        # mode=rw never creates a file. Only reads run here; SQLite may first roll back a transaction left open
        # by a crash (its own journal recovery), which restores the last committed state.
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=10)
        try:
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise WorkspaceError("WORKSPACE_DATABASE_INVALID", "SQLite integrity check failed")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if missing := sorted(set(TABLES) - tables):
                raise WorkspaceError("WORKSPACE_DATABASE_INVALID", "missing tables: " + ", ".join(missing))
            origin = db.execute("SELECT ref FROM snapshots WHERE pharmacy=? AND revision=1", (TENANT,)).fetchone()
            if (db.execute("PRAGMA user_version").fetchone()[0] != meta["store_id"]
                    or origin is None or origin[0] != meta["origin_snapshot"]):
                raise WorkspaceError("WORKSPACE_IDENTITY_MISMATCH", "app.db does not belong to this workspace")
            if "days" in meta:
                check_review(db, path.parent, meta)
            last = db.execute("SELECT MAX(at) FROM events").fetchone()[0]
            snapshot = db.execute("SELECT pharmacy, revision, ref, payload FROM snapshots WHERE pharmacy=? "
                                  "ORDER BY revision DESC LIMIT 1", (TENANT,)).fetchone()
        finally:
            db.close()
    except sqlite3.DatabaseError:
        raise WorkspaceError("WORKSPACE_DATABASE_INVALID", "app.db is not a readable RoboCraft store") from None
    return (datetime.fromisoformat(last) if last else None), dict(zip(("pharmacy", "revision", "ref", "payload"), snapshot))


def _check_inputs(snapshot, folder, *, stored=None):
    """The local input files must be exactly those of the last published snapshot (offers excluded: they come from
    the supplier sheet). Nothing is republished: a difference is reported, never adopted."""
    try:
        # The application's own snapshot decoder, which also verifies the snapshot's integrity digest. It needs no store.
        if stored is None:
            stored = Application(None, None)._inputs(snapshot)
    except Rejection as exc:
        raise WorkspaceError("WORKSPACE_DATABASE_INVALID", exc.code) from None
    r = stored.report
    try:
        if (stored.experiment is not None and
                hashlib.sha256((folder/"source.xlsx").read_bytes()).hexdigest() != stored.experiment["workbook_sha256"]):
            raise ValueError("workbook changed")
        report = load_inputs(sorted(folder.glob("*.csv")), tenant_id=r.tenant_id, as_of=r.as_of,
                             business_tz=r.business_tz, max_age=stored.max_age, warn_above=stored.warn_above,
                             reviews=r.applied_reviews)
    except Exception:
        raise WorkspaceError("WORKSPACE_INPUTS_UNREADABLE", "the input files cannot be read") from None

    def local(rep):
        tables = defaultdict(list)
        for row in rep.originals:
            if row.origin.table != "offers":
                tables[row.origin.table].append(row)
        return tables
    now, then = local(report), local(r)
    changed = sorted(t for t in set(now) | set(then) if now.get(t) != then.get(t))
    if changed:
        raise WorkspaceError("WORKSPACE_INPUTS_CHANGED",
                             "input files differ from the last published snapshot: " + ", ".join(changed))


def _check_clock(folder, meta, created):
    """The workspace's financial-clock record, with reads only. Returns (mark, latest computer-clock reading): the
    mark is at least as late as any financial time the workspace has used."""
    path = folder / CLOCK
    if not path.is_file():
        raise WorkspaceError("WORKSPACE_CLOCK_MISSING", "no financial clock record: the workspace was created before "
                             "the durable financial clock, or the record was removed; start a new workspace")
    try:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=rw", uri=True, timeout=10)  # never creates a file
        try:
            row = db.execute("SELECT workspace, financial, computer FROM clock WHERE id=1").fetchone()
        finally:
            db.close()
        mark, seen = datetime.fromisoformat(row[1]), datetime.fromisoformat(row[2])
        lower = datetime.fromisoformat(meta["cutoff"]) if meta.get("experiment") else (created if "days" in meta else CUTOFF)
        if row[0] != meta["id"] or mark.tzinfo is None or seen.tzinfo is None or mark < lower or seen < created:
            raise ValueError
    except (sqlite3.Error, TypeError, ValueError):
        raise WorkspaceError("WORKSPACE_CLOCK_INVALID", "the financial clock record is unreadable or does not belong "
                             "to this workspace") from None
    return mark, seen


def reopen(folder, *, case=None, failures=(), patch=setattr, mode="controlled", transport=None, google=None, model=None):
    """Reopen an existing workspace and return (host, google_double). Nothing is copied, rewritten or republished.
    After the checks, the host revalidates saved planning work under the existing checkpoint rules (resume_open)."""
    check_integrations(mode, google)
    check_planner(mode, model, transport)
    folder = Path(folder)
    if not folder.is_dir():
        raise WorkspaceError("WORKSPACE_NOT_FOUND", "no such folder")
    if not (folder / META).is_file():
        raise WorkspaceError("WORKSPACE_METADATA_MISSING", "not a RoboCraft workspace, or its creation did not complete")
    lock = WorkspaceLock(folder)
    host = None
    try:
        meta, created = _metadata(folder)
        if meta["mode"] != mode:
            raise WorkspaceError("WORKSPACE_MODE_MISMATCH", f"the workspace was created in {meta['mode']} mode")
        if MODES[mode]["planner"] == "failover" and meta.get("planner_chain") != list(APPROVED_ORDER):
            raise WorkspaceError("WORKSPACE_MODEL_MISMATCH", "the workspace was created with another planner order")
        if model is not None and meta["planner_model"] != model:
            raise WorkspaceError("WORKSPACE_MODEL_MISMATCH", f"the workspace was created with {meta['planner_model']}; "
                                 "a workspace keeps one planner model")
        if google is not None and meta["google"] != google.binding():
            raise WorkspaceError("WORKSPACE_GOOGLE_MISMATCH", "the workspace was created with a different spreadsheet, "
                                 "sender or recipient")
        if case is not None and case != meta["case"]:
            raise WorkspaceError("WORKSPACE_CASE_MISMATCH", f"the workspace holds the {meta['case']} case")
        if "days" not in meta and meta["cutoff"] != CUTOFF.isoformat():
            raise WorkspaceError("WORKSPACE_CONFIG_MISMATCH", "the fixtures' cutoff differs from this code version")
        if not (folder / "inputs").is_dir():
            raise WorkspaceError("WORKSPACE_INPUTS_MISSING", "inputs folder not found")
        last, snapshot = _check_store(folder / "app.db", meta)
        _check_inputs(snapshot, folder / "inputs")
        stored = Application(None, None)._inputs(snapshot)
        experiment = stored.experiment
        if (experiment != meta.get("experiment") or experiment is not None and
                (mode != "controlled" or google is not None or "days" not in meta)):
            raise WorkspaceError("SIMULATION_ONLY", "workbook simulation binding changed")
        if "days" in meta or stored.report.business_tz == AMMAN:
            try:
                cutoff = stored.report.as_of
                anchor = cutoff if experiment is not None else created
                period = Period(anchor.astimezone(AMMAN).date(), meta.get("days"))
                if (meta["case"] != "imported" or meta["cutoff"] != cutoff.isoformat()
                        or cutoff.astimezone(AMMAN).date() != period.start or cutoff > created
                        or stored.report.business_tz != AMMAN or stored.terms.horizon_days != period.days
                        or not stored.terms_match() or stored.draw_at != period.draws()
                        or stored.valid_until != period.expiry(cutoff, VALIDITY)):
                    raise ValueError
            except ValueError:
                raise WorkspaceError("WORKSPACE_CONFIG_MISMATCH", "statement or service period mismatch") from None
        mark, seen = _check_clock(folder, meta, created)
        launched = utcnow()
        if launched < created or (last is not None and launched < last) or launched < seen - TOLERANCE:
            raise WorkspaceError("WORKSPACE_CLOCK_BEHIND", "the computer clock is earlier than time this workspace "
                                 "has already recorded; financial time would move backwards")
        # Financial time continues from creation (downtime included) and never starts before the recorded mark.
        start = max(launched if "days" in meta and experiment is None
                    else (stored.report.as_of if experiment is not None else CUTOFF) + (launched - created), mark)
        # All checks passed: open the store for writing and let the host revalidate saved planning work.
        host, api = _open(folder, lock, meta["id"], start, launched, seen, failures=failures, patch=patch, mode=mode,
                          transport=transport, google=google, model=model, experiment=experiment)
        if "days" in meta:
            bind_review(host, meta)
        host.resume_open()
        return host, api
    except BaseException:
        host.close() if host else lock.release()
        raise


def summary(host):
    """Plain startup summary of the reopened state (no financial values beyond the synthetic clock and validity)."""
    app = host.app
    with app.store.transaction() as db:
        tasks = db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        revision = app.store.snapshot(db, TENANT)["revision"]
        dispatches = dict(db.execute("SELECT state, COUNT(*) FROM deliveries GROUP BY state").fetchall())
    now, until = app.now(), host._current_inputs().valid_until
    lines = [f"Tasks: {tasks}; snapshot revision {revision}; dispatches {dispatches or 'none'}",
             f"Synthetic financial time {now:%Y-%m-%d %H:%M} UTC; inputs valid until {until:%Y-%m-%d %H:%M} UTC"
             + ("" if now < until else " (expired: approval is refused under the existing rules)")]
    key = host.active()
    if key:
        cp, phase = host._checkpoint(key), app.state(key)["phase"]
        note = "" if phase != "planning" else ("; saved work is being revalidated" if host.busy(key)
                                               else "; not resumed automatically: the pharmacist decides")
        lines.append(f"Active task {key}: phase {phase}, checkpoint {cp and cp['status']}{note}")
    return "\n".join(lines)


def main():
    cli = argparse.ArgumentParser(description="RoboCraft integrated application (local only).")
    start = cli.add_mutually_exclusive_group(required=True)
    start.add_argument("--new", action="store_true", help="create a fresh synthetic workspace")
    start.add_argument("--reopen", metavar="WORKSPACE", help="reopen an existing workspace and recover its saved work")
    cli.add_argument("--controlled", action="store_true", help="offline: controlled provider, simulated tools (default)")
    cli.add_argument("--live", action="store_true", help="live Gemini planner (needs the two confirmation flags)")
    cli.add_argument("--live-approved", action="store_true")
    cli.add_argument("--free-project-confirmed", action="store_true")
    cli.add_argument("--google", metavar="CONFIG", help="live-google: real Google Sheets and Gmail from the owner's "
                     "Batch 3 demonstration configuration (needs --live and --google-approved)")
    cli.add_argument("--google-approved", action="store_true", help="owner authorization for real Sheets reads and "
                     "Gmail sends to the configured test recipient")
    cli.add_argument("--openrouter", metavar="MODEL", choices=openrouter.MODELS,
                     help="paid OpenRouter planner with one allowlisted model (needs --openrouter-approved and the caps)")
    cli.add_argument("--failover", action="store_true", help="live Gemini primary with the approved paid OpenRouter "
                     "fallbacks (gpt-5.4-mini, then gpt-oss-120b); needs the live flags, --openrouter-approved and the caps")
    cli.add_argument("--openrouter-approved", action="store_true", help="owner authorization for paid OpenRouter usage")
    cli.add_argument("--spend-cap-usd", help="--openrouter: the spending ledger's cap in USD (fixed when the ledger is created)")
    cli.add_argument("--request-cap", type=int, help="--openrouter: the spending ledger's cumulative request cap")
    cli.add_argument("--spend-ledger", help="--openrouter: ledger file (default: the budget profile's ledger)")
    cli.add_argument("--budget-profile", choices=tuple(openrouter.PROFILES), default="qualification",
                     help="--openrouter or --failover: which OpenRouter key variable, ledger and hard cap are used")
    cli.add_argument("--case", choices=CASES, help="--new: fixture case (default offers); --reopen: must match")
    cli.add_argument("--faults", default="", help="controlled mode, this launch only: request numbers answered with http_503")
    cli.add_argument("--port", type=int, default=8766, help="0 picks a free port")
    cli.add_argument("--workspace", help="--new only: folder to create (default: private/app-workspaces/<time>-<id>)")
    args = cli.parse_args()
    if args.reopen and args.workspace:
        cli.error("--workspace names a new folder; use --reopen WORKSPACE alone to reopen one")
    # One explicit mode; combinations that could be read two ways are refused.
    if args.openrouter and (args.live or args.google or args.controlled or args.faults):
        cli.error("--openrouter cannot be combined with --live, --google, --controlled or --faults")
    if args.failover and (args.openrouter or args.controlled or args.faults):
        cli.error("--failover uses the approved order; it cannot be combined with --openrouter, --controlled or --faults")
    if args.failover and not args.live:
        cli.error("--failover needs the live Gemini planner: add --live --live-approved --free-project-confirmed")
    if args.controlled and (args.live or args.google):
        cli.error("--controlled cannot be combined with --live or --google")
    if args.google_approved and not args.google:
        cli.error("--google-approved needs --google CONFIG")
    if args.google and not args.live:
        cli.error("real Google Sheets and Gmail run only with the live planner: add --live --live-approved --free-project-confirmed")
    if args.google and not args.google_approved:
        cli.error("--google needs --google-approved (owner authorization for real Sheets reads and Gmail sends)")
    if args.live and not (args.live_approved and args.free_project_confirmed):
        cli.error("live mode needs --live-approved and --free-project-confirmed (owner authorization)")
    if args.live and args.faults:
        cli.error("--faults applies to the controlled provider only")
    paid = args.openrouter or args.failover
    flag = "--openrouter" if args.openrouter else "--failover"
    if (args.openrouter_approved or args.spend_cap_usd or args.request_cap or args.spend_ledger
            or args.budget_profile != "qualification") and not paid:
        cli.error("--openrouter-approved and the spending options need --openrouter MODEL or --failover")
    if paid and not args.openrouter_approved:
        cli.error(f"{flag} needs --openrouter-approved (owner authorization for paid usage)")
    if paid and (args.spend_cap_usd is None or args.request_cap is None):
        cli.error(f"{flag} needs --spend-cap-usd and --request-cap")
    from robocraft_ui.app_server import make_server  # noqa: E402
    mode, transport, google, model, ledger = "controlled", None, None, None, None
    failures = tuple(int(x) for x in args.faults.split(",") if x.strip())
    try:
        if paid:
            profile = openrouter.PROFILES[args.budget_profile]
            key = os.environ.get(profile["key_env"])  # only this profile's variable is read
            if not isinstance(key, str) or not openrouter.KEY.fullmatch(key):  # format only; nothing is contacted
                raise WorkspaceError("OPENROUTER_KEY_REQUIRED", f"set {profile['key_env']} in this PowerShell session; "
                                     "the key is never printed or stored")
            try:
                ledger = openrouter.SpendLedger(Path(args.spend_ledger) if args.spend_ledger else
                                                ROOT / "private" / "openrouter-spend" / profile["ledger"],
                                                cap_usd=args.spend_cap_usd, cap_requests=args.request_cap,
                                                profile=args.budget_profile)
            except ValueError as exc:
                raise WorkspaceError(str(exc), "the spending ledger is invalid, in use, belongs to another budget profile "
                                     "or names other caps; caps are fixed when a ledger is created and cannot exceed "
                                     f"{profile['hard_cap_usd']} USD in the {args.budget_profile} profile") from None
            transport = openrouter.OpenRouterREST(key, ledger, paid_usage_approved=True)
            del key
            if args.openrouter:
                mode, model = "openrouter", args.openrouter
        if args.live:
            try:  # checks the key's presence and form only; nothing is contacted
                live = gemini.GeminiREST(os.environ.get("GEMINI_API_KEY"), free_project_confirmed=True)
            except ValueError as exc:
                raise WorkspaceError(str(exc), "set GEMINI_API_KEY in this PowerShell session; the key is never "
                                     "printed or stored") from None
            transport, mode = (FailoverTransports(live, transport), "failover") if args.failover else (live, "live")
        if args.google:
            google = GoogleAccess(args.google)  # configuration checks, no network
            google.consent()  # interactive, before any workspace is created or opened
            mode = "failover-google" if args.failover else "live-google"
        if args.reopen:
            folder = Path(args.reopen)
            host, _ = reopen(folder, case=args.case, failures=failures, mode=mode, transport=transport, google=google,
                             model=model)
        else:
            folder = Path(args.workspace) if args.workspace else (
                ROOT / "private" / "app-workspaces" / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}")
            host, _ = build(folder, case=args.case or "offers", failures=failures, mode=mode, transport=transport,
                            google=google, model=model)
    except WorkspaceError as exc:
        if ledger is not None:
            ledger.close()
        print(f"RoboCraft did not start: {exc.code} — {exc.detail}. The workspace was not changed.", file=sys.stderr, flush=True)
        sys.exit(2)
    server, token = make_server(host, args.port)
    port = server.server_address[1]
    print(f"RoboCraft ({LAUNCH_TEXT[mode]}): "
          f"http://127.0.0.1:{port}/#token={token}\nWorkspace: {folder}\n"
          + (f"Reopened.\n{summary(host)}\n" if args.reopen else f"New workspace. Reopen later with: --reopen \"{folder}\"\n")
          + (f"OpenRouter model {model}; spending ledger: {ledger.summary()}\n" if ledger and model else "")
          + (f"Planner order {' -> '.join(APPROVED_ORDER)}; spending ledger: {ledger.summary()}\n"
             if ledger and not model else "")
          + "Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        host.close()
        if ledger is not None:
            print(f"Spending ledger at exit: {ledger.summary()}", flush=True)
            ledger.close()


if __name__ == "__main__":
    main()
