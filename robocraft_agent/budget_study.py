"""One explicit human sensitivity check on the current pending purchase. No planner tool."""
from fractions import Fraction
from time import perf_counter_ns

from robocraft.contracts import Installment, Offer

from . import finance
from .contracts import Action, Present, Rejection
from .encoding import load
from .gateway import check


def latest(db, task):
    row = db.execute("SELECT payload FROM events WHERE pharmacy=? AND task=? AND kind='budget_study' "
                     "ORDER BY seq DESC LIMIT 1", (task["pharmacy"], task["id"])).fetchone()
    if row:
        event = load(row[0])
        if event["run"] == task["run"]:
            return event
    return {}


def eligible(order, inputs):
    budget = order.get("order_budget")
    if not budget or budget[0] != "manual" or budget[1] >= budget[2][-1] or order["selection"] != 0:
        return False
    card = order["card"]
    if not order.get("optimization") or not order.get("risk") or card["status"] != "FEASIBLE":
        return False
    # At and after the last possible supplier payment all invoices have been
    # paid. A binding cash point there rules out any higher total commitment.
    rows = inputs.report.accepted
    if not any(isinstance(r.value, Offer) and r.value.max_packs > card["packs"].get(r.value.offer_id, 0)
               for r in rows):
        return False
    last = max((r.value.due_at for r in rows if isinstance(r.value, Installment)), default=None)
    ledger = card["ledger"]["cash"]
    unused = budget[1] - card["commitment_fils"]
    return bool(last) and all(point["balance"] - point["reserve"] > unused
                              for point in ledger if point["at"] >= last or point is ledger[-1])


def _verified(result, scenarios, inputs):
    sid = inputs.terms.scenario_id
    if (not result["cards"] or result["evidence_basis"] != inputs.terms
            or tuple(result["objectives"]) != inputs.terms.confirmed_priority_order
            or inputs.terms.basis != "scenario" or sid not in scenarios
            or not inputs.required_scenarios <= scenarios.keys()):
        raise Rejection("STUDY_UNAVAILABLE")
    card = result["cards"][0]
    if card["status"] != "FEASIBLE" or card["commitment_fils"] > inputs.budget()[1]:
        raise Rejection("STUDY_UNAVAILABLE")
    for key, scenario in scenarios.items():
        selected = next((b for b in scenario["baskets"] if b["name"] == "selected"), None)
        if (scenario["scenario_id"] != key or scenario["mode"] != "FIXED_BASKETS"
                or scenario["errors"] or not selected or selected["packs"] != card["packs"]
                or selected["status"] != "FEASIBLE" or selected["violations"]
                or selected["first_liquidity_breach"] or key == sid and (
                    Fraction(selected["contribution_fils"]) != card["contribution_fils"]
                    or selected["commitment_fils"] != card["commitment_fils"])):
            raise Rejection("STUDY_UNAVAILABLE")


def _context(app, db, principal, key, order):
    task, version = app._verified_order(db, key, order, "pending", principal)
    original = app._inputs(app.store.snapshot(db, principal.pharmacy))
    if task["approval"] or task["dispatch"] or not eligible(version, original):
        raise Rejection("STUDY_UNAVAILABLE")
    base = app.store.get(db, task, "run", task["run"])["result"]
    risk = app._risk(db, task)
    _verified(base, risk, original)
    return task, original.with_budget("advanced", ""), risk


def _compare(inputs, base, result, risk):
    # Snapshot and comparison digests intentionally differ under the changed cap.
    # Both evaluations originate in the very same immutable Inputs, apart from order_budget.
    _verified(result, risk, inputs)
    fields = ("scenario_id", "tenant_id", "source_ref", "confirmation_ref", "cutoff", "horizon_end",
              "basis", "business_timezone", "rounding", "assumptions", "expected_units", "demand")
    if risk.keys() != base.keys() or any(risk[k][f] != base[k][f] for k in base for f in fields):
        raise Rejection("STUDY_UNAVAILABLE")


def _adopt(app, db, principal, task, order, inputs, base, ref):
    record = app.store.get(db, task, "budget_study", ref)
    if (record["order"] != order or record["budget"] != inputs.order_budget
            or record["run"] != task["run"] or record["base_risk"] != task["risk"]):
        raise Rejection("ORDER_VERSION_CONFLICT")
    result = record["result"]
    _compare(inputs, base, result, record["scenarios"])
    old = app.store.get(db, task, "order", order)
    app._publish(db, principal, inputs, old["snapshot"])
    snap = app.store.snapshot(db, task["pharmacy"])
    run = app.store.put(db, task, "run", dict(snapshot=snap["ref"], revision=snap["revision"], result=result))
    risk = app.store.put(db, task, "risk", dict(run=run, scenarios=record["scenarios"]))
    db.execute("UPDATE tasks SET run=?,risk=? WHERE id=?", (run, risk, task["id"]))
    live = app.store.task(db, principal, task["id"])
    facts, _ = app._view(db, live)
    check(Action("present_recommendation", Present(run)), facts)
    new = app._order(db, live, facts, result["cards"][0], "VERIFIED_SELECTION", order,
                     coverage=result["optimization"])
    app.store.event(db, live, "budget_selected", order=new, parent=order, study=ref, run=run)
    return "selected"


def respond(app, key, order, choice, ref):
    """Commit consent before work. A crash never grants permission to replay it."""
    p = app.principal(human=True)
    with app.store.transaction(write=True) as db:
        task, candidate, base = _context(app, db, p, key, order)
        previous = latest(db, task)
        link = dict(run=task["run"], order=order, actor=p.actor)
        if choice in ("apply", "keep"):
            if (previous.get("code") != "ready" or previous["order"] != order or previous["ref"] != ref):
                raise Rejection("ORDER_VERSION_CONFLICT")
            if choice == "apply":
                return _adopt(app, db, p, task, order, candidate, base, ref)
            app.store.event(db, task, "budget_study", **link, code="kept", ref=ref)
            return "kept"
        if previous or ref or choice not in ("analyze", "decline"):
            raise Rejection("STUDY_UNAVAILABLE")
        if choice == "decline":
            app.store.event(db, task, "budget_study", **link, code="declined")
            return "declined"
        app.store.event(db, task, "budget_study", **link, code="consented", budget=candidate.order_budget)

    started = perf_counter_ns()
    try:
        result = finance.evaluate(candidate)
        if not result["cards"]:
            raise Rejection("STUDY_UNAVAILABLE")
        risk = finance.fixed_risk(candidate, tuple(base), result["cards"])
        _compare(candidate, base, result, risk)
        with app.store.transaction(write=True) as db:
            live, current, _ = _context(app, db, p, key, order)
            if (live["run"] != task["run"] or live["risk"] != task["risk"]
                    or current.order_budget != candidate.order_budget or latest(db, live).get("code") != "consented"):
                raise Rejection("ORDER_VERSION_CONFLICT")
            ref = app.store.put(db, live, "budget_study", dict(order=order, run=live["run"],
                                base_risk=live["risk"], budget=candidate.order_budget, result=result, scenarios=risk))
            app.store.event(db, live, "budget_study", **link, code="ready", ref=ref,
                            duration_ns=perf_counter_ns()-started)
        return "ready"
    except Exception as exc:
        # Optional work has no authority to withdraw the verified original or retry a search.
        with app.store.transaction(write=True) as db:
            app.store.event(db, task, "budget_study", **link, code="failed",
                            reason=exc.code if isinstance(exc, Rejection) else type(exc).__name__,
                            duration_ns=perf_counter_ns()-started)
        raise Rejection("STUDY_UNAVAILABLE") from exc
