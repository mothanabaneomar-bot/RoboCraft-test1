"""Pharmacy-scoped host service. The planner sees only the six Batch 1 wire contracts."""

from dataclasses import asdict, fields, replace
from datetime import UTC, datetime
import sqlite3
from time import perf_counter_ns
import unicodedata
from uuid import uuid4

from robocraft import VerificationError, load_inputs
from robocraft.contracts import Item, Scenario, Severity
from robocraft.risk import ForecastAuthority

from .contracts import ID, OBJECTIVE_SCOPE, Action, AssessScenarios, EvaluateBasket, Present, Rejection, Tool
from .encoding import digest, dump, load
from .finance import Inputs, evaluate, fixed_risk
from .gateway import BasketRecord, Facts, Mode, Outcome, Scope, check
from .order_excel import purchase_order
from .storage import Principal
from .integrations import DemoOperations, SHEET_TOOL
from .google_demo import GoogleDemo, LocalOnly


UNVERIFIED = "HUMAN-MODIFIED / NOT FINANCIALLY VERIFIED"
SNAPSHOT_V2 = "RoboCraft snapshot 2\n"


def _handle(value):
    if ID.fullmatch(value) and not value.startswith("ref."):
        return value
    return "ref." + digest(value)[:60]


def _snapshot_values(inputs):
    return {field.name: getattr(inputs, field.name) for field in fields(inputs)
            if field.name not in ("sheet_source", "order_budget", "experiment") or getattr(inputs, field.name) is not None}


def _snapshot_payload(inputs):
    """Represent accepted original rows by position. Keep derived rows in full."""
    values = _snapshot_values(inputs)
    report = inputs.report
    positions = {row.origin: index for index, row in enumerate(report.originals)}
    accepted = []
    for row in report.accepted:
        index = positions.get(row.origin)
        if index is not None:
            original = report.originals[index]
            if original is row or dump(original) == dump(row):
                accepted.append(index)
                continue
        accepted.append(row)
    values["report"] = replace(report, accepted=())
    values["accepted_v2"] = tuple(accepted)
    return SNAPSHOT_V2 + dump(values)


class Application:
    def __init__(self, store, authenticate, *, now=lambda: datetime.now(UTC), demo=None):
        self.store, self.authenticate, self.now = store, authenticate, now
        self._last_snapshot = None
        self.check_budget_source = None
        self.external = DemoOperations(self, demo) if demo is not None else None
        self._local_provider = demo if type(demo) is GoogleDemo and type(demo.token) is LocalOnly else None

    def require_isolation(self, inputs, service=None):
        if inputs.experiment is None:
            if self._local_provider is not None:
                raise Rejection("SIMULATION_ONLY")
            return
        if (self._local_provider is None or self.external is None
                or self.external.provider is not self._local_provider
                or service is not None and service is not self.external):
            raise Rejection("SIMULATION_ONLY")

    def principal(self, *, human=False):
        p = self.authenticate()
        if (type(p) is not Principal or not p.actor or not p.pharmacy or type(p.pharmacist) is not bool
                or human and not p.pharmacist):
            raise Rejection("AUTHORIZATION_REQUIRED")
        return p

    def import_snapshot(self, paths, *, as_of, business_tz, max_age, warn_above, reviews=(), **confirmed):
        principal = self.principal(human=True)
        report = load_inputs(paths, tenant_id=principal.pharmacy, as_of=as_of, business_tz=business_tz,
                             max_age=max_age, warn_above=warn_above, reviews=reviews)
        return self.publish(Inputs(report=report, max_age=max_age, warn_above=warn_above, **confirmed))

    def publish(self, inputs, *, expected=None):
        """Trusted import path for validated engine reports, including incomplete evidence."""
        p = self.principal(human=True)
        if inputs.report.tenant_id != p.pharmacy:
            raise Rejection("SNAPSHOT_SCOPE_DENIED")
        with self.store.transaction(write=True) as db:
            return self._publish(db, p, inputs, expected)

    def _publish(self, db, p, inputs, expected):
        self.require_isolation(inputs)
        inputs.check_contract()
        payload = _snapshot_payload(inputs)
        ref = digest(payload)
        old = self.store.snapshot(db, p.pharmacy)
        if old and self._inputs(old).experiment != inputs.experiment:
            raise Rejection("SIMULATION_ONLY")
        if expected is not None and (not old or old["ref"] != expected):
            raise Rejection("REVISION_CHANGED")
        if old and old["ref"] == ref:
            self._inputs(old)
            return ref
        if old and not old["payload"].startswith(SNAPSHOT_V2):
            # Preserve outstanding approvals on identical pre-correction snapshots.
            if dump(_snapshot_values(inputs)) == dump(_snapshot_values(self._inputs(old))):
                return old["ref"]
        revision = old["revision"] + 1 if old else 1
        db.execute("INSERT INTO snapshots VALUES (?,?,?,?)", (p.pharmacy, revision, ref, payload))
        if old and inputs.sheet_source:
            previous = self._inputs(old)
            if previous.sheet_source == inputs.sheet_source and previous.report == inputs.report:
                db.execute("UPDATE sheet_status SET snapshot=? WHERE pharmacy=? AND state='READY' AND snapshot=?",
                           (ref, p.pharmacy, old["ref"]))
        for t in db.execute("SELECT * FROM tasks WHERE pharmacy=? AND phase NOT IN ('cancelled','stopped')",
                            (p.pharmacy,)).fetchall():
            # An outstanding dispatch keeps its reservation and must be reconciled.
            if t["phase"] not in ("reserved", "uncertain"):
                db.execute("UPDATE tasks SET phase='planning',run=NULL,risk=NULL,current_order=NULL,approval=NULL WHERE id=?",
                           (t["id"],))
            self.store.event(db, t, "snapshot_changed", revision=revision, previous_order=t["current_order"])

        return ref

    def _inputs(self, row):
        if row is None:
            raise Rejection("NO_SNAPSHOT")
        if digest(row["payload"]) != row["ref"]:
            raise Rejection("SNAPSHOT_INTEGRITY_FAILURE")
        identity = row["pharmacy"], row["ref"]
        cached = self._last_snapshot
        if cached and cached[0] == identity:
            return cached[1]
        payload = row["payload"]
        values = load(payload.removeprefix(SNAPSHOT_V2))
        if payload.startswith(SNAPSHOT_V2):
            report = values["report"]
            accepted = []
            for item in values.pop("accepted_v2"):
                if type(item) is int:
                    if not 0 <= item < len(report.originals):
                        raise Rejection("SNAPSHOT_INTEGRITY_FAILURE")
                    item = report.originals[item]
                accepted.append(item)
            values["report"] = replace(report, accepted=tuple(accepted))
        inputs = Inputs(**values)
        if inputs.report.tenant_id != row["pharmacy"]:
            raise Rejection("SNAPSHOT_SCOPE_DENIED")
        self._last_snapshot = identity, inputs
        return inputs

    def forecast_preview(self):
        p = self.principal(human=True)
        with self.store.transaction() as db:
            s = self.store.snapshot(db, p.pharmacy)
            inputs = self._inputs(s)
            _, draft = inputs.forecast_draft(ForecastAuthority())
            return s["ref"], digest(dump(draft)), draft

    def forecast_analysis(self, key):
        """Historical demand analysis can survive a price revision and an unresolved cash cutoff."""
        with self.store.transaction(write=True) as db:
            t = self.store.task(db, self.principal(), key)
            inputs = self._inputs(self.store.snapshot(db, t["pharmacy"]))
            r = inputs.report
            eligibility = next(v for v in r.readiness if v.capability == "forecast")
            # These are the inputs consumed by forecast/history, including rejected observations.
            relevant = lambda records: tuple(v for v in records if v.origin.table in ("items","sales"))
            dependencies = digest(dump(("forecast-2", r.tenant_id, r.as_of, r.business_tz, r.sales_max_age,
                                        eligibility, relevant(r.originals), relevant(r.accepted),
                                        inputs.terms.horizon_days, inputs.forecast_spec)))
            index = db.execute("SELECT ref FROM forecast_cache WHERE pharmacy=? AND task=? AND dependencies=?",
                               (t["pharmacy"], key, dependencies)).fetchone()
            if index:
                self.store.get(db, t, "forecast", index[0])
                self.store.event(db, t, "dated_forecast_reused", ref=index[0])
                return index[0]
            result = dict(dependencies=dependencies, cutoff=r.as_of, readiness=eligibility,
                          predictions=tuple(asdict(p) for p in inputs.forecasts()))
            ref = self.store.put(db, t, "forecast", result)
            db.execute("INSERT INTO forecast_cache VALUES (?,?,?,?)",(t["pharmacy"],key,dependencies,ref))
            self.store.event(db, t, "dated_forecast_evaluated", ref=ref)
            return ref

    def confirm_forecast(self, snapshot, draft_hash):
        p = self.principal(human=True)
        with self.store.transaction() as db:
            s = self.store.snapshot(db, p.pharmacy)
            inputs = self._inputs(s)
            _, draft = inputs.forecast_draft(ForecastAuthority())
            if snapshot != s["ref"] or digest(dump(draft)) != draft_hash:
                raise Rejection("STALE_FORECAST_DRAFT")
        confirmed = replace(inputs, forecast_confirmation=dict(draft_hash=draft_hash, actor=p.actor,
                                                                at=self.now(), ref=uuid4().hex))
        return self.publish(confirmed, expected=snapshot)

    def start(self, goal, mode=Mode.PURCHASE):
        p = self.principal(human=mode == Mode.PURCHASE)
        if type(mode) is not Mode or type(goal) is not str or not 1 <= len(goal.strip()) <= 2048:
            raise ValueError("invalid task")
        if not any(unicodedata.category(c)[0] in "LN" for c in goal):
            # Only punctuation, symbols or marks (Q08: «؟؟»): nothing to plan from. Any letter or digit is enough,
            # so short replies such as «نعم», «1» or «ok» stay valid (owner authorization, 11 December 2026).
            raise Rejection("GOAL_WITHOUT_CONTENT")
        key = uuid4().hex
        with self.store.transaction(write=True) as db:
            try:
                db.execute("INSERT INTO tasks(id,pharmacy,actor,goal,mode,phase) VALUES (?,?,?,?,?,'planning')",
                           (key, p.pharmacy, p.actor, goal, mode))
            except sqlite3.IntegrityError as exc:
                raise Rejection("PURCHASE_ALREADY_ACTIVE") from exc
            self.store.event(db, self.store.task(db, p, key), "task_created", mode=mode)
        return key

    def _view(self, db, t, selection=0):
        scope = Scope(t["pharmacy"], t["id"], Mode(t["mode"]))
        perms = frozenset((Tool.READ, Tool.CLARIFY))
        if scope.mode == Mode.PURCHASE:
            perms |= {Tool.EVALUATE, Tool.ASSESS}
        files, dispatch_ids = frozenset(), frozenset()
        if self.external and self.external.provider.pharmacy == scope.pharmacy_id:
            if scope.mode == Mode.PURCHASE:
                perms |= {Tool.IMPORT}
                files = frozenset({SHEET_TOOL})
            dispatch_ids = self.external.visible_dispatches(db, t)
            if dispatch_ids:
                perms |= {Tool.RECONCILE}
        s = self.store.snapshot(db, scope.pharmacy_id)
        if not s:
            return Facts(scope, 0, perms, False, True, False, True, issues=frozenset({"NO_SNAPSHOT"})), None
        inputs = self._inputs(s)
        r = inputs.report
        terms = replace(inputs.terms, policy_version=_handle(inputs.terms.policy_version),
                        scenario_id=_handle(inputs.terms.scenario_id) if inputs.terms.scenario_id else None)
        readiness = {v.capability: v for v in r.readiness}
        capability = "scenario_inventory" if terms.basis == "scenario" else "target_planning"
        ready = readiness[capability]
        # The complete issue ledger stays in the snapshot. Bound only the planner's reference list.
        issues = set(sorted(i.identity(r.tenant_id, r.as_of) for i in r.issues if i.severity != Severity.INFO)[:500])
        if ready.state != "READY":
            issues.add("FINANCIAL_INPUTS_INCOMPLETE")
        match = inputs.terms_match()
        if not match:
            issues.add("CONFIRMED_BASIS_REQUIRED")
        if terms.basis == "forecast" and not inputs.forecast_confirmation:
            issues.add("FORECAST_EVIDENCE")
        catalog = None if inputs.scenarios is None else frozenset(_handle(k) for k in inputs.risk_catalog())
        required = inputs.required_scenarios
        # Missing mandatory scenarios remain missing evidence even if the host checked an empty catalog.
        if catalog is not None:
            catalog |= {_handle(k) for k in required}
            if len(catalog) > 512:
                issues.add("SCENARIO_CATALOG_EXCEEDS_CONTEXT")
                catalog = None
        fresh = inputs.current(self.now()) and not {"EXPIRED_QUOTE","STALE"}.intersection(ready.limitations)
        external = db.execute("SELECT state,snapshot FROM sheet_status WHERE pharmacy=?", (t["pharmacy"],)).fetchone()
        snapshot_source = None
        if external and (external["state"] != "READY" or external["snapshot"] != s["ref"]):
            issues.add("SHEET_REFRESH_REQUIRED")
            fresh = False
        elif (external and SHEET_TOOL in files and inputs.sheet_source
              and inputs.sheet_source[0] == self.external.provider.spreadsheet):
            snapshot_source = SHEET_TOOL
        if not fresh:
            issues.add("FINANCIAL_INPUTS_STALE")
        run = self.store.get(db, t, "run", t["run"]) if t["run"] else None
        basket, warnings = None, ()
        if run and run["snapshot"] == s["ref"] and run["revision"] == s["revision"]:
            result = run["result"]
            warnings = result["warnings"]
            if result["cards"]:
                if type(selection) is not int or not 0 <= selection < len(result["cards"]):
                    raise Rejection("UNKNOWN_ALTERNATIVE")
                selected = result["cards"][selection]
                risk_name = "selected" if selection == 0 else f"alternative-{selection}"
                risk = self._risk(db, t)
                statuses = {k: b["status"] for k, item in risk.items() for b in item["baskets"]
                            if b["name"] == risk_name and b["packs"] == selected["packs"]
                            and item["mode"] == "FIXED_BASKETS"
                            and not any(e["basket"] in (None,risk_name) for e in item["errors"])}
                passed = {k for k, status in statuses.items() if status == "FEASIBLE" or
                          k not in required and status == "INFEASIBLE"}
                if "INFEASIBLE" in statuses.values():
                    warnings += ("SCENARIO_CONSTRAINT_BREACH",)
                basket = BasketRecord(scope, t["run"], s["ref"], s["revision"], digest(dump(selected)),
                                      terms, True, True, True, selected["contribution_fils"] is not None,
                                      selected["status"] == "FEASIBLE", t["run"], frozenset(_handle(k) for k in passed))
        facts = Facts(scope, s["revision"], perms, ready.state == "READY",
                      match and not any("CONFLICT" in reason for reason in ready.limitations), bool(fresh), True,
                      s["ref"], terms, files=files, dispatch_ids=dispatch_ids, issues=frozenset(issues), scenarios=catalog, basket=basket,
                      sku_ids=frozenset(sorted(_handle(v.value.sku_id) for v in r.accepted
                                              if isinstance(v.value, Item))[:512]),
                      snapshot_as_of=r.as_of.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                      snapshot_source=snapshot_source,
                      warnings=frozenset(warnings), demand_scenarios=frozenset(
                          terms.scenario_id for v in r.accepted if isinstance(v.value, Scenario)
                          and v.value.scenario_id == inputs.terms.scenario_id))
        if not facts.validated(scope):
            raise Rejection("INVALID_APPLICATION_CONTEXT")
        return facts, inputs

    def answer_objective(self, key, question_id, answer):
        """Bind untrusted text to exactly one outstanding question. Retire stale runner epochs."""
        if (type(answer) is not str or not 1 <= len(answer) <= 512
                or not any(c.isalnum() for c in answer)
                or any(unicodedata.category(c) in ("Cc", "Cs") for c in answer)):
            raise Rejection("CLARIFICATION_INVALID")
        with self.store.transaction(write=True) as db:
            task = self.store.task(db, self.principal(human=True), key)
            if task["phase"] != "planning" or task["mode"] != Mode.PURCHASE or not task["checkpoint"]:
                raise Rejection("CLARIFICATION_NOT_REQUIRED")
            if digest(task["checkpoint"]) != task["checkpoint_hash"]:
                raise Rejection("CHECKPOINT_INTEGRITY_FAILURE")
            cp = load(task["checkpoint"])
            question = cp.get("objective_question")
            if (cp["issue"] != OBJECTIVE_SCOPE or not question or question[0] != question_id
                    or cp["scope"] != Scope(task["pharmacy"], key, Mode.PURCHASE)):
                raise Rejection("CLARIFICATION_NOT_REQUIRED")
            cp["objective_answers"] = (*cp.get("objective_answers", ()), (question[1], answer.strip()))
            cp["objective_question"] = None
            payload = dump(cp)
            db.execute("UPDATE tasks SET checkpoint=?, checkpoint_hash=?, epoch=epoch+1 WHERE id=?",
                       (payload, digest(payload), key))
            self.store.event(db, task, "objective_answer", question_id=question_id)

    def answer(self, key, issue):
        """Record the human's resolution after the corrected evidence has been imported."""
        with self.store.transaction(write=True) as db:
            t = self.store.task(db, self.principal(human=True), key)
            f, _ = self._view(db, t)
            if (not t["checkpoint"] or digest(t["checkpoint"]) != t["checkpoint_hash"]
                    or load(t["checkpoint"])["issue"] != issue or issue in f.issues):
                raise Rejection("ISSUE_RESOLUTION_REQUIRED")
            self.store.event(db, t, "human_answer", issue=issue, revision=f.revision)

    def _risk(self, db, t):
        if not t["risk"]:
            return {}
        record = self.store.get(db, t, "risk", t["risk"])
        if record["run"] != t["run"]:
            raise Rejection("EVIDENCE_INTEGRITY_FAILURE")
        return record["scenarios"]

    def review(self, scope):
        p = self.principal()
        with self.store.transaction() as db:
            t = self.store.task(db, p, scope.task_id)
            facts, _ = self._view(db, t)
            if facts.scope != scope:
                raise Rejection("TASK_ACCESS_DENIED")
            return facts

    def _gate(self, db, key, action, epoch=None):
        t = self.store.task(db, self.principal(), key)
        names = {EvaluateBasket: Tool.EVALUATE, AssessScenarios: Tool.ASSESS, Present: "present_recommendation"}
        if t["mode"] != Mode.PURCHASE or names.get(type(action.arguments)) != action.name:
            raise Rejection("PURCHASE_ACTION_REQUIRED")
        if epoch is not None and epoch != t["epoch"]:
            raise Rejection("SESSION_REPLACED")
        if t["phase"] != "planning":
            raise Rejection("ORDER_LIFECYCLE_LOCKED")
        if t["checkpoint"]:
            if digest(t["checkpoint"]) != t["checkpoint_hash"]:
                raise Rejection("CHECKPOINT_INTEGRITY_FAILURE")
            if load(t["checkpoint"]).get("objective_question"):
                raise Rejection("OBJECTIVE_ANSWER_REQUIRED")
        f, inputs = self._view(db, t)
        check(action, f)
        return t, f, inputs

    def execute(self, key, action, rid, *, epoch=None):
        """Compute outside the write transaction, then compare all input and result identities."""
        args = action.arguments
        with self.store.transaction() as db:
            t, f, inputs = self._gate(db, key, action, epoch)
            cards = None
            if isinstance(args, AssessScenarios):
                cards = self.store.get(db, t, "run", t["run"])["result"]["cards"]
        started = perf_counter_ns()
        try:
            if isinstance(args, EvaluateBasket):
                if args.method != "mip":
                    raise Rejection("PURCHASE_METHOD_MANAGED")
                result = evaluate(inputs)
            elif isinstance(args, AssessScenarios):
                ids = {_handle(k): k for k in inputs.risk_catalog()}
                if set(args.scenario_ids) - ids.keys():
                    raise Rejection("MISSING_SCENARIO_EVIDENCE")
                result = fixed_risk(inputs, tuple(ids[k] for k in args.scenario_ids), cards)
            elif not isinstance(args, Present):
                raise Rejection("UNSUPPORTED_ACTION")
        except VerificationError:
            with self.store.transaction(write=True) as db:
                live, current, _ = self._gate(db, key, action, epoch)
                if current.revision == f.revision and live["run"] == t["run"]:
                    db.execute("UPDATE tasks SET run=NULL,risk=NULL WHERE id=?", (key,))
                    self.store.event(db, live, "verification_failed", duration_ns=perf_counter_ns()-started)
            raise Rejection("INDEPENDENT_VERIFICATION_FAILED") from None
        except Rejection:
            raise
        except ValueError:
            raise Rejection("FINANCIAL_EVIDENCE_REQUIRED") from None
        with self.store.transaction(write=True) as db:
            live, current, _ = self._gate(db, key, action, epoch)
            if (current.revision, live["run"]) != (f.revision, t["run"]):
                raise Rejection("REVISION_CHANGED")
            if isinstance(args, EvaluateBasket):
                ref = self.store.put(db, live, "run", dict(snapshot=f.snapshot_id, revision=f.revision, result=result))
                db.execute("UPDATE tasks SET run=?,risk=NULL WHERE id=?", (ref, key))
                code = result["status"]
                warnings = result["warnings"] + result["optimization"]["disclosure"]
            elif isinstance(args, AssessScenarios):
                risk = self._risk(db, live) | result
                ref = self.store.put(db, live, "risk", dict(run=t["run"], scenarios=risk))
                db.execute("UPDATE tasks SET risk=? WHERE id=?", (ref, key))
                complete = all(v["baskets"] and not v["errors"] for v in result.values())
                code = "FIXED_BASKET_ASSESSED" if complete else "FIXED_BASKET_BLOCKED"
                warnings = ()
            else:
                run = self.store.get(db, live, "run", live["run"])
                parent = run.get("edited_version")
                label = "HUMAN_MODIFIED_RESTUDIED" if parent else "SYSTEM_RECOMMENDATION"
                coverage = run["result"].get("optimization")
                ref = self._order(db, live, current, run["result"]["cards"][0], label, parent, coverage=coverage)
                code = "VERIFIED_REFERENCE"
                warnings = tuple(sorted(f.warnings)) + (() if f.scenarios else ("NO_VALID_SCENARIO_BASIS",))
                if coverage:
                    warnings += coverage["disclosure"]
            self.store.event(db, live, action.name, code=code, ref=ref, duration_ns=perf_counter_ns()-started)
            return Outcome(rid, code, warnings=warnings, evidence_refs=(ref,))

    def select_alternative(self, key, order, index):
        """Trusted zero-based selection from the same evaluated run, including after approval."""
        p = self.principal(human=True)
        with self.store.transaction(write=True) as db:
            t = self.store.task(db, p, key)
            if t["phase"] not in ("planning","pending","approved") or not t["run"]:
                raise Rejection("ORDER_VERSION_CONFLICT")
            if order != (t["current_order"] or t["run"]):
                raise Rejection("ORDER_VERSION_CONFLICT")
            run = self.store.get(db, t, "run", t["run"])
            if run.get("edited_version"):
                raise Rejection("UNKNOWN_ALTERNATIVE")
            facts, _ = self._view(db, t, index)
            check(Action("present_recommendation", Present(t["run"])), facts)
            ref = self._order(db, t, facts, run["result"]["cards"][index], "VERIFIED_SELECTION",
                              t["current_order"], selection=index, coverage=run["result"].get("optimization"))
            self.store.event(db, t, "alternative_selected", order=ref, run=t["run"], index=index)
            return ref

    def _order(self, db, task, facts, selected, label, parent=None, selection=0, coverage=None):
        record = dict(selection=selection, snapshot=facts.snapshot_id, revision=facts.revision, card=selected, label=label, parent=parent,
                      run=task["run"], risk=task["risk"], warnings=tuple(sorted(facts.warnings)) +
                      (() if facts.scenarios else ("NO_VALID_SCENARIO_BASIS",)), nonce=uuid4().hex)
        if coverage:
            record["optimization"] = coverage
            record["warnings"] += coverage["disclosure"]
        inputs = self._inputs(self.store.snapshot(db, task["pharmacy"]))
        if inputs.order_budget is not None:
            record["order_budget"] = inputs.order_budget
        if inputs.sheet_source:
            record["purchase_order"] = purchase_order(selected, inputs, self.now())
        ref = self.store.put(db, task, "order", record)
        db.execute("UPDATE tasks SET phase='pending',current_order=?,approval=NULL WHERE id=?", (ref, task["id"]))
        return ref

    def inspect(self, key, kind, ref):
        """Authenticated historical evidence lookup. Current actionability is checked separately."""
        with self.store.transaction() as db:
            t = self.store.task(db, self.principal(), key)
            return self.store.get(db, t, kind, ref, detached=True)

    def state(self, key):
        with self.store.transaction() as db:
            t = self.store.task(db, self.principal(), key)
            return {name: t[name] for name in ("phase", "current_order", "approval", "dispatch", "run")}

    @staticmethod
    def check_period(db, pharmacy, key=None):
        # This workspace represents one fixed accounting cutoff. An unreleased
        # delivery needs an authoritative new statement before any further spend.
        if db.execute("""SELECT 1 FROM deliveries d JOIN tasks t ON t.id=d.task
                         WHERE d.pharmacy=? AND d.task IS NOT ?
                         AND NOT (t.phase='cancelled' AND d.state IN ('FAILED','NOT_ATTEMPTED'))""",
                      (pharmacy, key)).fetchone():
            raise Rejection("PERIOD_REFRESH_REQUIRED")

    def _verified_order(self, db, key, order, phase, principal):
        t = self.store.task(db, principal, key)
        if t["mode"] != Mode.PURCHASE or t["phase"] != phase or order != t["current_order"] or not order:
            raise Rejection("ORDER_VERSION_CONFLICT")
        version = self.store.get(db, t, "order", order)
        if version["label"] == UNVERIFIED:
            raise Rejection("UNVERIFIED_ORDER_BLOCKED")
        selection = version.get("selection", 0)
        f, inputs = self._view(db, t, selection)
        self.require_isolation(inputs)
        check(Action("present_recommendation", Present(t["run"])), f)
        if inputs.order_budget is not None:
            if (version.get("order_budget") != inputs.order_budget or
                    version["card"]["commitment_fils"] > inputs.budget()[1]):
                raise Rejection("BUDGET_STALE")
        self.check_period(db, t["pharmacy"], key)
        if self.check_budget_source:
            self.check_budget_source(self.store.snapshot(db, t["pharmacy"]))
        run = self.store.get(db, t, "run", t["run"])
        if (version["snapshot"], version["revision"], version["run"], version["risk"], version["card"]) != (
                f.snapshot_id, f.revision, t["run"], t["risk"], run["result"]["cards"][selection]):
            raise Rejection("EVIDENCE_INTEGRITY_FAILURE")
        return t, version

    def approve(self, key, order, *, recipient, intent_to_send):
        p = self.principal(human=True)
        with self.store.transaction(write=True) as db:
            t, v = self._verified_order(db, key, order, "pending", p)
            if intent_to_send is not True or not recipient or recipient not in p.recipients:
                raise Rejection("SEND_CONSENT_OR_RECIPIENT_REQUIRED")
            binding = self.external.binding(db, t, v, recipient) if self.external else {}
            approval = self.store.put(db, t, "approval", dict(order=order, actor=p.actor, pharmacy=p.pharmacy,
                                      recipient=recipient, intent_to_send=True, snapshot=v["snapshot"],
                                      revision=v["revision"], run=v["run"], risk=v["risk"], at=self.now(), **binding))
            db.execute("UPDATE tasks SET phase='approved',approval=? WHERE id=?", (approval, key))
            self.store.event(db, t, "human_approved", order=order, approval=approval)
            return approval

    def _check_consent(self, db, t, principal, phase):
        a = self.store.get(db, t, "approval", t["approval"])
        _, version = self._verified_order(db, t["id"], a["order"], phase, principal)
        if (a["actor"] != principal.actor or a["pharmacy"] != principal.pharmacy
                or a["recipient"] not in principal.recipients or a["intent_to_send"] is not True
                or any(a[k] != version[k] for k in ("snapshot", "revision", "run", "risk"))):
            raise Rejection("APPROVAL_BINDING_INVALID")
        return a

    def reserve_dispatch(self, key, approval):
        """Protected final gate. Reserve once, without contacting any external system."""
        p = self.principal(human=True)
        with self.store.transaction(write=True) as db:
            t = self.store.task(db, p, key)
            if approval != t["approval"] or not approval:
                raise Rejection("STALE_APPROVAL")
            self._check_consent(db, t, p, "approved")
            ref = uuid4().hex
            db.execute("UPDATE tasks SET phase='reserved',dispatch=? WHERE id=?", (ref, key))
            db.execute("INSERT INTO deliveries(id,pharmacy,task,approval,state) VALUES (?,?,?,?,?)",
                       (ref, p.pharmacy, key, approval, "NOT_ATTEMPTED"))
            self.store.event(db, t, "dispatch_identity_reserved", dispatch=ref, approval=approval)
            return ref

    def validate_reservation(self, key, dispatch):
        """Check the reserved envelope against live authority immediately before a future transport."""
        p = self.principal(human=True)
        with self.store.transaction() as db:
            t = self.store.task(db, p, key)
            if t["phase"] != "reserved" or not dispatch or dispatch != t["dispatch"]:
                raise Rejection("DISPATCH_IDENTITY_CONFLICT")
            a = self._check_consent(db, t, p, "reserved")
            return dict(dispatch=dispatch, recipient=a["recipient"], order=a["order"], approval=t["approval"])

    def mark_uncertain(self, key, dispatch):
        with self.store.transaction(write=True) as db:
            t = self.store.task(db, self.principal(human=True), key)
            if t["phase"] != "reserved" or dispatch != t["dispatch"]:
                raise Rejection("DISPATCH_IDENTITY_CONFLICT")
            db.execute("UPDATE tasks SET phase='uncertain' WHERE id=?", (key,))
            db.execute("UPDATE deliveries SET state='UNCERTAIN',retryable=0,cause='CAUSE_UNKNOWN' WHERE id=?",
                       (dispatch,))
            self.store.event(db, t, "dispatch_uncertain", dispatch=dispatch)

    def cancel(self, key):
        with self.store.transaction(write=True) as db:
            t = self.store.task(db, self.principal(), key)
            if t["phase"] not in ("planning","edited","pending","approved"):
                raise Rejection("TERMINAL_DISPOSITION_DENIED")
            db.execute("UPDATE tasks SET phase='cancelled',approval=NULL WHERE id=?", (key,))
            self.store.event(db, t, "cancelled")

    def edit(self, key, order, packs):
        p = self.principal(human=True)
        with self.store.transaction(write=True) as db:
            t = self.store.task(db, p, key)
            if t["phase"] not in ("pending", "approved") or not order or order != t["current_order"]:
                raise Rejection("ORDER_VERSION_CONFLICT")
            original = self.store.get(db, t, "order", order)
            if (type(packs) is not dict or not packs or not packs.keys() <= original["card"]["packs"].keys()
                    or any(type(n) is not int or n < 0 for n in packs.values())):
                raise Rejection("EDIT_REQUIRES_EXISTING_LINES")
            updated = {k:v for k,v in packs.items() if v}
            if not updated or updated == original["card"]["packs"]:
                raise Rejection("MATERIAL_EDIT_REQUIRED")
            ref = self.store.put(db, t, "order", dict(label=UNVERIFIED, parent=order, packs=updated, actor=p.actor,
                                 snapshot=original["snapshot"], revision=original["revision"], run=None, risk=None))
            db.execute("UPDATE tasks SET phase='edited',current_order=?,run=NULL,risk=NULL,approval=NULL WHERE id=?",
                       (ref,key))
            self.store.event(db, t, "restudy_offered", version=ref)
            return ref

    def decline_restudy(self, key, order):
        with self.store.transaction(write=True) as db:
            t = self.store.task(db, self.principal(human=True), key)
            if t["phase"] != "edited" or order != t["current_order"]:
                raise Rejection("ORDER_VERSION_CONFLICT")
            self.store.event(db, t, "restudy_declined", version=order)
            return UNVERIFIED

    def restudy(self, key, order):
        p = self.principal(human=True)
        with self.store.transaction(write=True) as db:
            t = self.store.task(db, p, key)
            if t["phase"] != "edited" or order != t["current_order"]:
                raise Rejection("ORDER_VERSION_CONFLICT")
            edited = self.store.get(db, t, "order", order)
            f, inputs = self._view(db, t)
            if f.input_blockers() or (edited["snapshot"], edited["revision"]) != (f.snapshot_id, f.revision):
                raise Rejection("CURRENT_INPUTS_REQUIRED")
            result = evaluate(inputs, None, edited=edited["packs"])
            ref = self.store.put(db, t, "run", dict(snapshot=f.snapshot_id, revision=f.revision, result=result,
                                                    edited_version=order))
            db.execute("UPDATE tasks SET phase='planning',run=?,risk=NULL,current_order=NULL WHERE id=?", (ref,key))
            self.store.event(db, t, "fixed_edit_restudied", run=ref, parent=order)
            return ref

    def audit(self, key, *, engineering=False):
        with self.store.transaction() as db:
            t = self.store.task(db, self.principal(), key)
            rows = db.execute("SELECT kind,at,payload FROM events WHERE pharmacy=? AND task=? ORDER BY seq",
                              (t["pharmacy"], key))
            return [dict(kind=r[0], at=r[1], details=load(r[2])) if engineering else dict(kind=r[0], at=r[1])
                    for r in rows if engineering or not r[0].startswith("agent.")
                    or r[0] in ("agent.guard_rejected", "agent.finished", "agent.human_input_received")]

