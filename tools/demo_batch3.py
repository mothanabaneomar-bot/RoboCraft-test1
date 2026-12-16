"""Owner-operated demonstration console. OAuth grants and access tokens stay in memory."""
import argparse
import csv
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

from robocraft import load_inputs
from robocraft.profit import CostPolicy
from robocraft_agent.application import Application
from robocraft_agent.contracts import Action, AssessScenarios, EvaluateBasket, Present, PurchaseBasis, Rejection
from robocraft_agent.finance import Inputs
from robocraft_agent.gateway import Mode, Scope
from robocraft_agent.google_demo import GoogleDemo, GoogleFailure, SCOPES
from robocraft_agent.order_excel import attachment
from robocraft_agent.storage import Principal, Store


def windows_sid():
    result = subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"), "/user", "/fo", "csv", "/nh"], capture_output=True,
                            check=True, encoding="utf-8", errors="replace")
    return next(csv.reader(result.stdout.splitlines()))[-1]


def oauth(client, role):
    if not sys.stdin.isatty():
        raise GoogleFailure("INTERACTIVE_ACCOUNT_CONSENT_REQUIRED", before_submission=True)
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
        flow = InstalledAppFlow.from_client_secrets_file(str(client), [SCOPES[role]], autogenerate_code_verifier=True)
        flow.run_local_server(host="127.0.0.1", port=0, access_type="online", prompt="select_account consent",
                              include_granted_scopes="false", authorization_prompt_message=None, timeout_seconds=180)
        granted = flow.oauth2session.token.get("scope", ())
        if isinstance(granted, str):
            granted = granted.split()
        if set(granted) != {SCOPES[role]}:
            raise ValueError
        return flow.credentials.token
    except Exception:
        raise GoogleFailure("OAUTH_CONSENT_OR_SCOPE_REQUIRED", before_submission=True) from None


def initialize(app, cfg):
    settings = cfg["financial"]
    tenant = app.principal(human=True).pharmacy
    source = Path(cfg["companions"])
    files = [f for f in source.glob("*.csv") if f.name.lower() != "offers.csv"]
    if not files:
        raise Rejection("COMPANIONS_REQUIRED")
    with app.store.transaction() as db:
        if app.store.snapshot(db, tenant) is not None:
            raise Rejection("ALREADY_INITIALIZED")
    ages = {k:timedelta(seconds=v) for k,v in settings["max_age_seconds"].items()}
    limits = {(table,k):Decimal(v) for table,fields in settings["warn_above"].items() for k,v in fields.items()}
    cutoff = datetime.fromisoformat(settings["as_of"])
    report = load_inputs(files, tenant_id=tenant, as_of=cutoff, business_tz=UTC if settings["timezone"] == "UTC" else ZoneInfo(settings["timezone"]),
                         max_age=ages, warn_above=limits)
    terms = dict(settings["basis"])
    terms["confirmed_priority_order"] = tuple(terms["confirmed_priority_order"])
    draws = {date.fromisoformat(k):datetime.fromisoformat(v) for k,v in settings["draw_at"].items()}
    inputs = Inputs(report, PurchaseBasis(**terms), draws, ages, limits, datetime.fromisoformat(settings["valid_until"]),
                    cost_policy=CostPolicy(tenant,**settings["cost_policy"]), scenarios=(),
                    required_scenarios=frozenset(settings["required_scenarios"]))
    if not inputs.terms_match():
        raise Rejection("CONFIRMED_BASIS_REQUIRED")
    return app.publish(inputs)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("config", type=Path, help="OS-protected local JSON")
    cli.add_argument("command",choices=("init","start","read","evaluate","assess","present","select","preview",
                                        "approve","reserve","send","retry","reconcile","status","audit","release-unsent"))
    cli.add_argument("task", nargs="?")
    cli.add_argument("reference", nargs="?", help="Exact order, approval, dispatch or run for this operation")
    cli.add_argument("--index", type=int, help="Zero-based card index")
    opts = cli.parse_args()
    cfg = json.loads(opts.config.read_text(encoding="utf-8-sig"))
    sid = windows_sid()
    def authenticate():
        current = json.loads(opts.config.read_text(encoding="utf-8-sig"))
        if (sid != current["operator_sid"] or current.get("synthetic_demo_only") is not True
                or any(current[k] != cfg[k] for k in ("pharmacy","sender","recipient","spreadsheet","database","companions"))):
            raise Rejection("DEMO_SCOPE_DENIED")
        recipients = current["demo_recipients"]
        if not isinstance(recipients, list) or current["recipient"] not in recipients:
            raise Rejection("RECIPIENT_DENIED")
        return Principal(current["pharmacy"], sid, True, frozenset(recipients))
    actor = authenticate()
    tokens = {}
    grant_errors = {}
    def token(role):
        if role in grant_errors:
            raise grant_errors[role]
        if role not in tokens:
            raise GoogleFailure("OAUTH_CONSENT_REQUIRED", before_submission=True)
        return tokens[role]
    provider = GoogleDemo(actor.pharmacy,cfg["spreadsheet"],Path(cfg["companions"]),cfg["sender"],cfg["recipient"],token)
    app = Application(Store(Path(cfg["database"])),authenticate,demo=provider)
    key, ref, cmd = opts.task, opts.reference, opts.command
    if cmd == "reconcile":
        if app.external.reconciliation_needs_accounts(key,ref):
            for role, client, prompt in (("sender_metadata","send","Select the demonstration SENDER for metadata access."),
                                         ("inbox","inbox","Select the demonstration RECIPIENT for inbox verification.")):
                print(prompt, file=sys.stderr, flush=True)
                try:
                    tokens[role] = oauth(cfg["oauth_clients"][client],role)
                except GoogleFailure as error:
                    grant_errors[role] = error
                    break
        return app.external.reconcile(key,ref,manual=True)
    role = {"read":"sheets","send":"send","retry":"send"}.get(cmd)
    if role:
        app.state(key)
        if role == "send":
            status = app.external.status(key,ref)
            if status["state"] in ("ACCEPTED","RECEIVED","UNCERTAIN"):
                return status["state"]
        tokens[role] = oauth(cfg["oauth_clients"][role],role)
    if cmd == "init":
        return initialize(app,cfg)
    if cmd == "start":
        return app.start("Review the synthetic demonstration purchase")
    if cmd == "read":
        return app.external.refresh(key)
    if cmd == "evaluate":
        facts = app.review(Scope(actor.pharmacy,key,Mode.PURCHASE))
        result = app.execute(key,Action("evaluate_basket",EvaluateBasket(facts.snapshot_id,facts.terms,"mip")),"host")
        run = result.evidence_refs[0]
        cards = app.inspect(key,"run",run)["result"]["cards"]
        return dict(run=run, choices=[dict(index=i,packs=c["packs"],commitment_fils=c["commitment_fils"],
                                            proven=c["rank_proven"]) for i,c in enumerate(cards)])
    if cmd == "assess":
        facts = app.review(Scope(actor.pharmacy,key,Mode.PURCHASE))
        return app.execute(key,Action("assess_scenarios",AssessScenarios(ref,tuple(sorted(facts.scenarios or ())))),"host").evidence_refs
    if cmd == "present":
        return app.execute(key,Action("present_recommendation",Present(ref)),"host").evidence_refs
    if cmd == "select":
        return app.select_alternative(key,ref,opts.index)
    if cmd in ("preview","approve"):
        order = app.inspect(key,"order",ref)
        payload = attachment(ref,order)
        if cmd == "preview":
            target = opts.config.resolve().parent / (ref+".xlsx")
            target.write_bytes(payload)
            return dict(preview=str(target),sha256=sha256(payload).hexdigest())
        if not sys.stdin.isatty():
            raise Rejection("TRUSTED_TERMINAL_REQUIRED")
        print(json.dumps(dict(order=ref, sender=provider.sender, recipient=provider.recipient,
                  attachment_sha256=sha256(payload).hexdigest(),risk=order["risk"],snapshot=order["snapshot"],
                  warnings=order["warnings"],card=order["card"]),default=str,ensure_ascii=False,indent=2))
        intent = input("To authorize sending this synthetic order, type SEND followed by a space and its full order ID: ")
        return app.approve(key,ref,recipient=provider.recipient,intent_to_send=intent == "SEND "+ref)
    if cmd == "reserve":
        return app.reserve_dispatch(key,ref)
    if cmd in ("send","retry"):
        return app.external.send(key,ref,retry=cmd=="retry")
    if cmd == "release-unsent":
        return app.external.release_unsent(key,ref)
    if cmd == "audit":
        return app.audit(key,engineering=True)
    return app.external.status(key,ref) if ref else app.state(key)


if __name__ == "__main__":
    try:
        print(json.dumps(main(),default=str,ensure_ascii=False,indent=2))
    except Rejection as error:
        sys.exit(error.code)
    except (OSError, KeyError, ValueError, TypeError, subprocess.SubprocessError):
        sys.exit("LOCAL_CONFIGURATION_OR_INPUT_ERROR")

