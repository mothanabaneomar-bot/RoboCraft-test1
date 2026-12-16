"""Synthetic end-to-end boundaries using the reviewed financial engines and a real SQLite file."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from fractions import Fraction
import sqlite3
import subprocess
import sys
from threading import Barrier

import pytest
from openpyxl import load_workbook

from conftest import CUTOFF, SYNTHETIC_LIMITS, TEMPLATES, add_row, read_table, run, write_table
from test_financial_core import cash_event, draws, edit
from test_profit import POLICY
from test_risk import MAX_AGE, scenario
from robocraft import financial_verifier
from robocraft_agent.application import Application, UNVERIFIED
from robocraft_agent.contracts import Action, AssessScenarios, EvaluateBasket, Present, PurchaseBasis, Rejection
from robocraft_agent.durable import DurableAgent
from robocraft_agent.finance import Inputs, evaluate as evaluate_purchase
from robocraft_agent.gateway import Mode, Scope
from robocraft_agent.session import Reply, Status
from robocraft_agent.storage import Principal, Store
from tools.build_template import build


PRINCIPAL = Principal("demo","pharmacist",True,frozenset({"demo-inbox"}))
TERMS = PurchaseBasis("POL-DEMO",("PROFIT","AVAILABILITY","SAFETY"),"scenario",2,"SCN-DEMO")


def setup_case(folder, dbfile):
    app = Application(Store(dbfile), lambda: PRINCIPAL, now=lambda: CUTOFF)
    snapshot = Inputs(run(folder), TERMS, draws(), MAX_AGE, SYNTHETIC_LIMITS,
                      CUTOFF+timedelta(hours=20), cost_policy=POLICY, scenarios=())
    app.publish(snapshot)
    key = app.start("compare purchases")
    return app, snapshot, key


@pytest.fixture
def case(inputs, tmp_path):
    return setup_case(inputs,tmp_path/"test.db")


def review(app,key):
    return app.review(Scope("demo",key,Mode.PURCHASE))


def search(app,key,method="mip"):
    f = review(app,key)
    return app.execute(key,Action("evaluate_basket",EvaluateBasket(f.snapshot_id,f.terms,method)),"r").evidence_refs[0]


def assess_run(app,key,ref):
    f = review(app,key)
    return app.execute(key,Action("assess_scenarios",AssessScenarios(ref,tuple(sorted(f.scenarios)))),"a")


def present(app,key,ref):
    return app.execute(key,Action("present_recommendation",Present(ref)),"p").evidence_refs[0]


def pending(app,key):
    ref = search(app,key)
    assess_run(app,key,ref)
    return present(app,key,ref)


def approve(app,key,order):
    return app.approve(key,order,recipient="demo-inbox",intent_to_send=True)


def test_engine_cards_units_proofs_risk_and_slot(case):
    app, _, key = case
    ref = search(app,key)
    result = app.inspect(key,"run",ref)["result"]
    assert result["status"] == "OPTIMAL" and result["proven_ranks"] == len(result["cards"]) == 4
    c = result["cards"][0]
    assert c["packs"] == {"OFF-A":1,"OFF-B":1} and c["commitment_fils"] == 3000
    assert c["currency"] == "JOD" and c["contribution_fils"] == Fraction(6000)
    assert c["base_units"] == {"SKU-DEMO":"UNIT"} and c["ledger"]["stock"][-1]["shortage"] == 1
    assert all("/" in source for source in c["evidence"])
    with pytest.raises(Rejection,match="FIXED_BASKET_REQUIRED"):
        present(app,key,ref)
    evidence = assess_run(app,key,ref)
    risk = app.inspect(key,"risk",evidence.evidence_refs[0])["scenarios"]["SCN-DEMO"]
    assert risk["mode"] == "FIXED_BASKETS" and risk["search_status"] is None
    assert risk["baskets"][0]["contribution_fils"] == "6000"
    order = present(app,key,ref)
    assert app.inspect(key,"order",order)["risk"] == evidence.evidence_refs[0]
    with pytest.raises(Rejection,match="PURCHASE_ALREADY_ACTIVE"):
        app.start("competing")


def test_unproven_and_fewer_alternatives(case,inputs):
    app, settings, key = case
    result = evaluate_purchase(settings, "greedy")
    assert result["status"] == "FEASIBLE_UNPROVEN" and "ORDERING_UNPROVEN" in result["warnings"]
    assert result["cards"] and not any(c["rank_proven"] for c in result["cards"])
    edit(inputs,"policy",budget_remaining="1.000")
    app.publish(replace(settings,report=run(inputs)))
    cards = app.inspect(key,"run",search(app,key))["result"]["cards"]
    assert len(cards) == 1 and cards[0]["packs"] == {"OFF-A":1}


def test_discrepancy_revokes_run(case,monkeypatch):
    app,_,key = case
    previous = search(app,key)
    monkeypatch.setattr(financial_verifier,"verify",lambda *args: False)
    with pytest.raises(Rejection,match="INDEPENDENT_VERIFICATION_FAILED"):
        search(app,key)
    assert app.state(key)["run"] is None
    with pytest.raises(Rejection,match="UNKNOWN_RESULT"):
        present(app,key,previous)


def test_price_change_requires_full_new_evidence(case,inputs):
    app,settings,key = case
    order = pending(app,key)
    approval = approve(app,key,order)
    assert app.publish(settings) == review(app,key).snapshot_id
    assert app.state(key)["approval"] == approval
    edit(inputs,"offers",2,pack_price="1.000")
    app.publish(replace(settings,report=run(inputs)))
    assert app.state(key)["approval"] is None and app.state(key)["run"] is None
    with pytest.raises(Rejection,match="STALE_APPROVAL"):
        app.reserve_dispatch(key,approval)
    new = search(app,key)
    assert app.inspect(key,"run",new)["result"]["cards"][0]["packs"] == {"OFF-C":1}
    with pytest.raises(Rejection,match="FIXED_BASKET_REQUIRED"):
        present(app,key,new)
    assess_run(app,key,new)
    assert approve(app,key,present(app,key,new)) != approval
    assert app.inspect(key,"order",order)["card"]["commitment_fils"] == 3000


def test_edit_decline_and_explicit_restudy(case):
    app,_,key = case
    original = pending(app,key)
    a = approve(app,key,original)
    edited = app.edit(key,original,{"OFF-B":1})
    assert app.decline_restudy(key,edited) == UNVERIFIED
    assert app.inspect(key,"order",edited)["run"] is None and app.state(key)["approval"] is None
    with pytest.raises(Rejection):
        approve(app,key,edited)
    with pytest.raises(Rejection):
        app.reserve_dispatch(key,a)
    ref = app.restudy(key,edited)
    with pytest.raises(Rejection,match="FIXED_BASKET_REQUIRED"):
        present(app,key,ref)
    assess_run(app,key,ref)
    v = present(app,key,ref)
    order = app.inspect(key,"order",v)
    assert order["parent"] == edited and order["label"] == "HUMAN_MODIFIED_RESTUDIED"
    assert order["card"]["contribution_fils"] == 4000 and not order["card"]["rank_proven"]
    assert approve(app,key,v) != a and app.inspect(key,"order",original)["card"]["contribution_fils"] == 6000


def test_concurrent_start_and_dispatch_reservation_restart(case):
    app,_,key = case
    app.cancel(key)
    barrier = Barrier(4)
    def contender(_):
        barrier.wait()
        try:
            return app.start("purchase")
        except Rejection as error:
            return error.code
    with ThreadPoolExecutor(max_workers=4) as pool:
        starts = list(pool.map(contender,range(4)))
    assert starts.count("PURCHASE_ALREADY_ACTIVE") == 3
    key, = [s for s in starts if s != "PURCHASE_ALREADY_ACTIVE"]
    order = pending(app,key)
    a = approve(app,key,order)
    barrier = Barrier(2)
    def reserve(_):
        barrier.wait()
        try:
            return app.reserve_dispatch(key,a)
        except Rejection as error:
            return error.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = list(pool.map(reserve,range(2)))
    assert attempts.count("ORDER_VERSION_CONFLICT") == 1
    identity = app.state(key)["dispatch"]
    assert identity in attempts
    assert app.validate_reservation(key,identity)["approval"] == a
    app.mark_uncertain(key,identity)
    restarted = Application(Store(app.store.path),lambda: PRINCIPAL,now=lambda:CUTOFF)
    assert restarted.state(key)["phase"] == "uncertain" and restarted.state(key)["dispatch"] == identity
    for call in (lambda:restarted.start("compete"), lambda:restarted.cancel(key), lambda:restarted.reserve_dispatch(key,a)):
        with pytest.raises(Rejection):
            call()
    assert restarted.start("read history",Mode.QUERY)


def test_approval_context_intent_expiry_and_immutable_records(case):
    app,_,key = case
    o = pending(app,key)
    for recipient,intent in (("other",True),("demo-inbox",False),("demo-inbox",1)):
        with pytest.raises(Rejection):
            app.approve(key,o,recipient=recipient,intent_to_send=intent)
    for ctx in (replace(PRINCIPAL,pharmacy="other"),replace(PRINCIPAL,actor="other"),
                replace(PRINCIPAL,pharmacist=False),None):
        other = Application(app.store,lambda: ctx,now=lambda:CUTOFF)
        for call in (lambda:other.state(key),lambda:other.inspect(key,"order",o),lambda:approve(other,key,o)):
            with pytest.raises(Rejection):
                call()
    a = approve(app,key,o)
    with app.store.transaction(write=True) as db, pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE evidence SET payload='other' WHERE kind='approval'")
    app.authenticate = lambda:replace(PRINCIPAL,recipients=frozenset())
    with pytest.raises(Rejection,match="APPROVAL_BINDING_INVALID"):
        app.reserve_dispatch(key,a)
    app.authenticate = lambda:PRINCIPAL
    app.now = lambda:CUTOFF+timedelta(hours=20)
    with pytest.raises(Rejection,match="STALE"):
        app.reserve_dispatch(key,a)


def test_missing_mandatory_scenario(case):
    app,settings,key = case
    app.publish(replace(settings,required_scenarios=frozenset({"mandatory"})))
    ref = search(app,key)
    with pytest.raises(Rejection,match="MISSING_SCENARIO_EVIDENCE"):
        assess_run(app,key,ref)
    with pytest.raises(Rejection,match="FIXED_BASKET_REQUIRED"):
        present(app,key,ref)


def test_unsupported_then_confirmed_limited_forecast(case,inputs):
    app,settings,key = case
    edit(inputs,"policy",basis="FORECAST")
    spec = dict(methods={"SKU-DEMO":"historical"},history_start=CUTOFF.date()-timedelta(days=8),
                scenario_id="statistical",rounding="LOWER")
    settings = replace(settings,report=run(inputs),terms=replace(TERMS,basis="forecast",scenario_id=None),forecast_spec=spec)
    app.publish(settings)
    with pytest.raises(Rejection,match="FORECAST_UNAVAILABLE"):
        search(app,key)
    for day in range(1,8):
        add_row(inputs,"sales",sku_id="SKU-DEMO",sales_date=str(CUTOFF.date()-timedelta(days=day)),
                availability_state="AVAILABLE",day_complete="true",units_sold=2)
    app.publish(replace(settings,report=run(inputs)))
    with pytest.raises(Rejection,match="FORECAST_CONFIRMATION_REQUIRED"):
        search(app,key)
    sr,dr,draft = app.forecast_preview()
    assert len(draft.demand)==2 and draft.expected[0][1][0][1] == Fraction(2)
    app.confirm_forecast(sr,dr)
    restarted = Application(Store(app.store.path),lambda: PRINCIPAL,now=lambda:CUTOFF)
    run_id = search(restarted,key)
    result = restarted.inspect(key,"run",run_id)["result"]
    assert "LIMITED_EVIDENCE" in result["warnings"] and result["forecast_limitations"]
    assert result["forecast"].expected == draft.expected
    with pytest.raises(Rejection,match="FIXED_BASKET_REQUIRED"):
        present(restarted,key,run_id)
    assert assess_run(restarted,key,run_id).code == "FIXED_BASKET_ASSESSED"
    edit(inputs,"policy",basis="SCENARIO")
    app.publish(replace(settings,report=run(inputs),terms=TERMS,forecast_spec=None))
    assert app.inspect(key,"run",search(app,key))["result"]["evidence_basis"] == TERMS


class Script:
    model_id="scripted-boundary"
    def __init__(self,*actions):
        self.actions = iter(actions)
        self.contexts = []
    async def propose(self,c):
        self.contexts.append(c)
        name,args = next(self.actions)(c)
        return Reply(dict(version=1,plan=[name],reason="verify",action=dict(name=name,args=args)))


def ev(c):
    return "evaluate_basket", dict(snapshot_id=c.snapshot_id,policy_version=c.terms.policy_version,
                                  confirmed_priority_order=list(c.terms.confirmed_priority_order),basis="scenario",
                                  scenario_id="SCN-DEMO",horizon_days=2)


def test_runtime_planner_and_restart(case):
    app,_,key = case
    planner = Script(ev)  # next call raises; the checkpoint keeps the financial result and budget
    first = DurableAgent(app,planner)
    cp = asyncio.run(first.run(key))
    assert cp.status == Status.OUTAGE and cp.model_calls == 2 and cp.tool_calls == 1
    second = DurableAgent(Application(Store(app.store.path),lambda: PRINCIPAL,now=lambda:CUTOFF),
                          Script(lambda c:("present_recommendation",{"run_id":c.run_id}),
                                 lambda c:("assess_scenarios",{"run_id":c.run_id,"scenario_ids":list(c.scenario_ids)}),
                                 lambda c:("present_recommendation",{"run_id":c.run_id})))
    cp = asyncio.run(second.run(key,resume=True))
    assert cp.status == Status.PRESENTED and cp.model_calls == 5 and cp.tool_calls == 2
    assert any(e.code == "FIXED_BASKET_REQUIRED" for e in cp.events)
    assert app.state(key)["phase"] == "pending" and cp.last_verified_refs
    assert len(second.planner.contexts[0].observations) == 1
    events = app.audit(key,engineering=True)
    assert sum(e["kind"] == "agent.model_call" for e in events)==5
    assert all(e["details"]["event"].usage is None for e in events if e["kind"] == "agent.model_call")
    assert len(app.audit(key)) < len(events) and "SYNTHETIC-offers" not in str(events)
    with pytest.raises(Rejection,match="SESSION_REPLACED"):
        first._save(first._tasks[key])


def test_durable_incomplete_recovery(case,inputs):
    app,settings,key=case
    cash_event(inputs,"cut","EXISTING_PAYABLE","3",CUTOFF.isoformat())
    app.publish(replace(settings,report=run(inputs)))
    agent=DurableAgent(app,Script(ev,lambda c:("clarify",{"issue_id":"FINANCIAL_INPUTS_INCOMPLETE"})))
    cp=asyncio.run(agent.run(key))
    assert cp.status==Status.WAITING and cp.observations[0].outcome.code=="FINANCIAL_INPUTS_INCOMPLETE"
    app.publish(settings)
    app.answer(key,"FINANCIAL_INPUTS_INCOMPLETE")
    resumed=DurableAgent(app,Script(lambda c:("stop",{})))
    assert asyncio.run(resumed.run(key,resume=True)).status==Status.STOPPED
    assert app.start("new task")


@pytest.mark.parametrize("flag,expected", [("true",10000),("false",8000),("",None),("conflict",None),("legacy",None)])
def test_cash_template_parity(inputs,tmp_path,flag,expected):
    from robocraft import evaluate_basket
    cash_event(inputs,"cut","EXISTING_PAYABLE","2",CUTOFF.isoformat())
    add_row(inputs,"sales",sku_id="SKU-DEMO",sales_date="2026-11-28",units_sold=3,availability_state="AVAILABLE",day_complete="true")
    header,rows=read_table(inputs,"cash_events")
    field="included_in_opening_cash"
    assert header.count(field)==1
    rows[0][field]="true" if flag=="conflict" else flag
    if flag=="conflict":
        rows.append({**rows[0],field:"false","source_ref":"conflicting-record"})
    if flag=="legacy":
        header.remove(field)
        rows[0].pop(field)
    write_table(inputs,"cash_events",header,rows)
    workbook=tmp_path/"inputs.xlsx"
    if flag=="legacy":
        build(workbook)
        book=load_workbook(workbook)
        for name in ("cash_events","sales"):
            sheet=book[name]
            sheet.delete_rows(1,sheet.max_row)
            heads,data=read_table(inputs,name)
            sheet.append(heads)
            for row in data:
                sheet.append([row[h] or None for h in heads])
        book.save(workbook)
        book.close()
    else:
        build(workbook,inputs)
    for source in (inputs,workbook):
        r=run(source)
        assert [v.units_sold for v in r.forecast_observations()]==[3]
        if expected is None:
            reason="SOURCE_CONFLICT" if flag=="conflict" else "CASH_CUTOFF_UNCONFIRMED"
            with pytest.raises(ValueError,match=reason):
                r.financial_inputs("liquidity")
        else:
            assert evaluate_basket(r,{},scenario_id="SCN-DEMO",draw_at=draws()).result.cash[0].balance==expected


def test_forecast_dependencies_separate_from_liquidity_and_prices(case,inputs):
    app,settings,key = case
    for n in range(1,8):
        add_row(inputs,"sales",sku_id="SKU-DEMO",sales_date=str(CUTOFF.date()-timedelta(days=n)),
                units_sold=3,day_complete="true",availability_state="AVAILABLE")
    spec = dict(methods={"SKU-DEMO":"historical"},history_start=CUTOFF.date()-timedelta(days=8),
                scenario_id="stat",rounding="UPPER")
    settings = replace(settings,report=run(inputs),forecast_spec=spec)
    app.publish(settings)
    before = app.forecast_analysis(key)
    assert app.inspect(key,"forecast",before)["predictions"][0]["points"][0][1] == Fraction(3)
    edit(inputs,"offers",pack_price="1.001")
    cash_event(inputs,"cut","EXISTING_PAYABLE","2",CUTOFF.isoformat())
    app.publish(replace(settings,report=run(inputs)))
    assert app.forecast_analysis(key) == before and review(app,key).input_blockers()
    edit(inputs,"sales",units_sold=2)
    app.publish(replace(settings,report=run(inputs)))
    assert app.forecast_analysis(key) != before


def test_reserved_change_blocks_final_gate_and_retains_slot(case,inputs):
    app,settings,key = case
    identity = app.reserve_dispatch(key,approve(app,key,pending(app,key)))
    edit(inputs,"offers",pack_price="1.001")
    app.publish(replace(settings,report=run(inputs)))
    assert app.state(key)["phase"] == "reserved"
    with pytest.raises(Rejection):
        app.validate_reservation(key,identity)
    with pytest.raises(Rejection,match="PURCHASE_ALREADY_ACTIVE"):
        app.start("competing")


def test_checkpoint_corruption_fails_before_provider(case):
    app,_,key = case
    first=DurableAgent(app,Script())
    first.attach(key)
    with app.store.transaction(write=True) as db:
        db.execute("UPDATE tasks SET checkpoint_hash='invalid' WHERE id=?",(key,))
    planner=Script()
    with pytest.raises(Rejection,match="CHECKPOINT_INTEGRITY_FAILURE"):
        asyncio.run(DurableAgent(app,planner).run(key))
    assert not planner.contexts


def test_protected_order_history_query_cannot_create_purchase(case):
    app,_,purchase=case
    key = app.start("read query",Mode.QUERY)
    f=review(app,purchase)
    with pytest.raises(Rejection,match="PURCHASE_ACTION_REQUIRED"):
        app.execute(key,Action("read_snapshot",EvaluateBasket(f.snapshot_id,TERMS,"mip")),"r")
    assert app.state(key)["current_order"] is None


def test_readiness_for_confirmed_targets_is_explicit(case,inputs):
    from robocraft.optimization import ApplicablePolicy
    from robocraft.contracts import Objective
    app,settings,key=case
    edit(inputs,"policy",basis="TARGET")
    target = replace(settings,terms=replace(TERMS,basis="target",scenario_id=None),report=run(inputs))
    app.publish(target)
    with pytest.raises(Rejection,match="FINANCIAL_EVIDENCE_REQUIRED"):
        search(app,key)
    app.publish(replace(target,applicable_policy=ApplicablePolicy("demo","explicit-target-priorities",
                                                                  (Objective.AVAILABILITY,Objective.SAFETY))))
    ref=search(app,key)
    result=app.inspect(key,"run",ref)["result"]
    assert result["cards"] and result["cards"][0]["contribution_fils"] is None
    with pytest.raises(Rejection,match="FINANCIAL_EVALUATION_REQUIRED"):
        present(app,key,ref)


def test_process_exit_inside_provider_restores_consumed_budget(case):
    app,_,key = case
    code = """
import asyncio, os, sys
from pathlib import Path
from robocraft_agent.application import Application
from robocraft_agent.durable import DurableAgent
from robocraft_agent.storage import Store, Principal
from datetime import datetime
class Interrupted:
    model_id = 'synthetic-exit'
    async def propose(self, context):
        os._exit(19)
host = Application(Store(Path(sys.argv[1])), lambda: Principal('demo','pharmacist',True,frozenset()),
                   now=lambda: datetime.fromisoformat(sys.argv[3]))
asyncio.run(DurableAgent(host,Interrupted()).run(sys.argv[2]))
"""
    child = subprocess.run([sys.executable,"-B","-c",code,str(app.store.path),key,CUTOFF.isoformat()],
                           timeout=30,check=False)
    assert child.returncode == 19
    planner = Script(lambda c:("stop",{}))
    cp = asyncio.run(DurableAgent(app,planner).run(key,resume=True))
    assert cp.model_calls == 2 and planner.contexts[0].remaining_calls == 11
    assert [e.model_id for e in cp.events if e.kind == "model_requested"] == ["synthetic-exit","scripted-boundary"]
    assert all(e.model_id != "synthetic-exit" for e in cp.events if e.kind == "model_call")


def test_every_nonterminal_phase_keeps_slot(case):
    app,_,key = case
    def occupied():
        with pytest.raises(Rejection,match="PURCHASE_ALREADY_ACTIVE"):
            Application(Store(app.store.path),lambda:PRINCIPAL).start("another purchase")
    occupied()
    order = pending(app,key)
    occupied()
    approval = approve(app,key,order)
    occupied()
    reserved = app.reserve_dispatch(key,approval)
    occupied()
    app.mark_uncertain(key,reserved)
    occupied()


def test_original_workbook_matches_generated_template():
    book = load_workbook(TEMPLATES/"purchasing.xlsx",read_only=True)
    try:
        for sheet in book:
            header, rows = read_table(TEMPLATES/"csv",sheet.title)
            values = list(sheet.values)
            assert list(values[0]) == header
            assert [list(row) for row in values[1:]] == [[r[k] or None for k in header] for r in rows]
    finally:
        book.close()


def test_changed_policy_with_unconfirmed_terms_invalidates_approval(case,inputs):
    app,settings,key = case
    approval = approve(app,key,pending(app,key))
    edit(inputs,"policy",priority_1="SAFETY",priority_3="PROFIT")
    app.publish(replace(settings,report=run(inputs)))
    assert not review(app,key).consistent
    assert app.state(key)["approval"] is None
    with pytest.raises(Rejection,match="STALE_APPROVAL"):
        app.reserve_dispatch(key,approval)
    with pytest.raises(Rejection,match="INCONSISTENT"):
        search(app,key)


def test_detached_historical_read_cannot_change_cached_order(case):
    app,_,key = case
    order=pending(app,key)
    copy=app.inspect(key,"order",order)
    copy["card"]["commitment_fils"]=1
    a=approve(app,key,order)
    assert app.inspect(key,"approval",a)["order"] == order
    assert app.inspect(key,"order",order)["card"]["commitment_fils"] == 3000

