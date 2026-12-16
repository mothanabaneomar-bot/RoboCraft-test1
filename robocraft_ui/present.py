"""Display models from application records: one builder for the recorded preview and the integrated app.

All values come from recorded engine and application outputs. Every order is reconciled exactly (invoices,
payments, profit, cash ledger, risk records) and an inconsistency raises instead of being displayed.
"""
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from robocraft.identity import zone_key
from robocraft_ui.horizon import AMMAN
from decimal import Decimal

from robocraft_ui.viewmodel import (COMPLETE_BASKET, PACK, PLAN_STEPS, PRIORITIES, counted, days_text, expiry_view,
                                    liquidity_state, money, orders_heading, pack_note, payment_ability, per_medicine,
                                    reason_text, shortage_view, unit_forms)

LIMITS = {
    "Conditional scenario outcomes. No probabilities assigned.": "النتائج مبنية على حالة الطلب التي أكدتها، دون احتمالات.",
    "Each scenario requires new decision review before action.": "أي تغيّر في الطلب أو العروض يتطلب تقييمًا جديدًا قبل أي إجراء.",
    "Imported daily units from the explicitly selected purchase demand scenario.":
        "الكميات اليومية مأخوذة من حالة الطلب التي اخترتها للشراء.",
}


def plain(v):
    if isinstance(v, dict):
        return {str(k): plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [plain(x) for x in v]
    if hasattr(v, "__dataclass_fields__"):
        return {k: plain(getattr(v, k)) for k in v.__dataclass_fields__}
    if hasattr(v, "value") and not isinstance(v, (int, str)):
        return str(v.value)
    return v


def matched(scenario, card):
    """The scenario's basket record for this order (same packs), or None."""
    if scenario is None:
        return None
    return next((b for b in scenario["baskets"] if b["packs"] == card["packs"]), None)


def assessed(scenario, basket):
    """True when this basket's own assessment completed: a final status and no error naming it or all baskets."""
    return (basket is not None and basket["status"] in (COMPLETE_BASKET, "INFEASIBLE")
            and not any(e.get("basket") in (None, basket["name"]) for e in scenario["errors"]))


def when(value):
    """UTC minute text from a recorded datetime or ISO string."""
    if isinstance(value, datetime):
        return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def instant(value):
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def short(ref):
    return ref[:12] if isinstance(ref, str) else None


def step_text(code):
    if code.startswith("private-step-"):
        return {"code": "private-step", "text": "خطوة من صياغة النموذج (محجوبة في السجل)"}
    return {"code": code, "text": PLAN_STEPS.get(code, code)}


def order_detail(i, card, ctx):
    """One ranked order, reconciled exactly. Raises on any inconsistency instead of displaying it."""
    supplier_of, names, scenario, start = ctx["supplier_of"], ctx["names"], ctx["scenario"], ctx["start"]
    basket = matched(scenario, card)
    # Completeness belongs to this order's own basket record, never to the scenario's aggregate status:
    # one breached basket makes a scenario MIXED or INFEASIBLE while every other basket stays complete.
    complete = assessed(scenario, basket)
    # Per-line supplier amounts exist only on the dispatch-ready (sheet-sourced) path; never derived here.
    commercial = (card.get("commercial") or {}).get("lines", {})
    lines = []
    for line in card["lines"]:
        unit = card["base_units"].get(line["sku"])
        lines.append({"medicine": names.get(line["sku"]), "sku": line["sku"], "offer": line["offer"],
                      "supplier": supplier_of[line["terms"]], "packs": line["packs"], "units_per_pack": line["units_per_pack"],
                      "packs_text": counted(line["packs"], PACK), "pack_content": counted(line["units_per_pack"], unit_forms(unit)),
                      "total_units": counted(line["packs"] * line["units_per_pack"], unit_forms(unit)),
                      "pack_price": money(Decimal(line["pack_price_jod"]).scaleb(3)),
                      "line_total": money(commercial[line["offer"]]) if line["offer"] in commercial else None})
    invoices = card["ledger"]["invoices"]
    goods, tax, fees = (sum(inv[k] for inv in invoices) for k in ("net", "tax", "fee"))
    assert goods + tax + fees == card["commitment_fils"], "invoice totals differ from the order cost"
    if commercial and all(l["offer"] in commercial for l in card["lines"]):
        assert sum(commercial.values()) == goods + tax, "line totals differ from the invoices"
    pf = card["profit_fils"]
    assert pf["revenue"] - pf["variable"] - pf["sold_cost"] - pf["expiry_loss"] - pf["order_fees"] == card["contribution_fils"]
    payments = sorted(({"supplier": inv["supplier"], "due": when(p[1]), "due_at": p[1], "amount": p[2]}
                       for inv in invoices for p in inv["payments"]), key=lambda x: (x["due_at"], x["supplier"]))
    assert sum(p["amount"] for p in payments) == card["commitment_fils"], "payment schedule differs from the order cost"
    due_now = sum(p["amount"] for p in payments if p["due_at"] <= start)
    cash = card["ledger"]["cash"]
    rows = [{"at": when(r["at"]), "receipts": money(r["receipts"]), "existing_payables": money(r["existing_payables"]),
             "order_payments": money(r["basket_payments"]), "balance": money(r["balance"]), "reserve": money(r["reserve"]),
             "surplus": money(r["balance"] - r["reserve"])} for r in cash]
    min_surplus = min(r["balance"] - r["reserve"] for r in cash)
    shortage = sum(d["shortage"] for d in card["ledger"]["stock"])
    expired = sum(d["expired_physical"] for d in card["ledger"]["stock"])
    # First breach: the first cash point below the reserve (robocraft/risk.py), never the lowest point.
    breach = next((r["at"] for r in cash if r["balance"] < r["reserve"]), None)
    if basket is not None:
        assert basket["minimum_surplus_fils"] == min_surplus, "risk surplus differs from the order ledger"
        assert basket["shortage_units"] == shortage and basket["expired_units"] == expired
        recorded = basket["first_liquidity_breach"]
        assert (recorded is None) == (breach is None) and (breach is None or instant(recorded) == instant(breach)), \
            "first breach differs from the order ledger"
    # A breach adds a LIQUIDITY violation, so the engine marks the basket INFEASIBLE with a complete cash ledger.
    # Only INDETERMINATE (unconfirmed capacity) or a failed assessment leaves the payment ability unknown.
    # A known breach stays visible even when the assessment is incomplete.
    liquidity = liquidity_state(evaluated=basket is not None, complete=complete, breach_at=when(breach) if breach else None)
    # Medicine-level risks: grouped from the engine's daily stock ledger, reconciled with the order totals.
    meds = per_medicine(card["ledger"]["stock"], card["base_units"], names)
    duplicates = Counter(names.values())
    for med in meds:
        if med["name"] and duplicates[med["name"]] > 1:
            med["name"] = f"{med['name']} ({med['sku']})"
    assert sum(m["shortage"] for m in meds) == shortage and sum(m["expired"] for m in meds) == expired
    done = complete and basket["status"] == COMPLETE_BASKET and card["status"] == COMPLETE_BASKET
    short_v = shortage_view(meds, days=ctx["days"], complete=done)
    expiry_v = expiry_view(meds, days=ctx["days"], complete=done, expiry_loss_fils=pf["expiry_loss"],
                           exposures=pf["exposures"], horizon_end=ctx["end"], names=names,
                           base_units=card["base_units"])
    for field, view in (("shortage", short_v), ("expired", expiry_v)):
        affected = [m for m in meds if m[field]]
        # Keep SKU identity, including when display names overlap. Never
        # aggregate boxes and other units into one apparent quantity.
        totals = {}
        for m in affected:
            totals[m["unit"]] = totals.get(m["unit"], 0) + m[field]
        view["quantities"] = [counted(q, unit_forms(u)) for u, q in totals.items()]
        view["items"] = [item for m, item in sorted(zip(affected, view["items"], strict=True),
                                                    key=lambda pair: (-pair[0][field], pair[0]["sku"]))]
    low = next(r for r in cash if r["balance"] - r["reserve"] == min_surplus)
    reserves = {r["reserve"] for r in cash}
    # Other assessed scenarios (stress cases): their recorded first breach and lowest surplus, per basket.
    others, unassessed = [], []
    for name, other in sorted(ctx["others"].items()):
        b = matched(other, card)
        if not assessed(other, b):
            unassessed.append(name)
        elif b["first_liquidity_breach"]:
            others.append((name, when(b["first_liquidity_breach"]), money(b["minimum_surplus_fils"])))
    payment = payment_ability(liquidity, minimum_surplus_fils=min_surplus, low_at=when(low["at"]),
                              minimum_balance_fils=min(r["balance"] for r in cash), breach_at=when(breach) if breach else None,
                              scenario_breaches=others, unassessed=unassessed,
                              reserve=money(max(reserves)) | ({} if len(reserves) == 1 else {"note": "أعلى قيمة خلال الفترة"}))
    # One warning list, rendered with the same details on the cards, in the order review and in the confirmation.
    warnings = []
    if payment["tone"] in ("failed", "warning"):
        warnings.append({"kind": "payment", "tone": payment["tone"], "text": payment["text"]})
    for kind, view in (("shortage", short_v), ("expiry", expiry_v)):
        if view["state"] in ("listed", "unknown"):
            warnings.append({"kind": kind, "tone": "warning", "text": view["text"]})
    suppliers = list(dict.fromkeys(l["supplier"] for l in lines))
    return {
        "rank": card["rank"], "rank_proven": card["rank_proven"], "recommended": i == 0, "suppliers": suppliers,
        "cost": money(card["commitment_fils"]), "profit": money(card["contribution_fils"]),
        "reason": reason_text(ctx["diffs"][i] if i < len(ctx["diffs"]) else None, ctx["priority_codes"]),
        "warnings": warnings, "lines": lines, "pack_note": pack_note(card["base_units"].values()),
        "totals": {"goods": money(goods), "tax": money(tax), "fees": money(fees), "total": money(card["commitment_fils"])},
        "profit_breakdown": {"revenue": money(pf["revenue"]), "sold_cost": money(pf["sold_cost"]),
                             "variable": money(pf["variable"]), "order_fees": money(pf["order_fees"]),
                             "expiry_loss": money(pf["expiry_loss"]), "profit": money(card["contribution_fils"])},
        "payments": [{"supplier": p["supplier"], "due": p["due"], "amount": money(p["amount"])} for p in payments],
        "due_now": money(due_now),
        "cash": {"rows": rows, "start_balance": money(cash[0]["balance"]), "order_payments": money(sum(r["basket_payments"] for r in cash)),
                 "reserve": money(max(r["reserve"] for r in cash)), "reserve_constant": len({r["reserve"] for r in cash}) == 1,
                 "ending_balance": money(cash[-1]["balance"]), "minimum_balance": money(min(r["balance"] for r in cash)),
                 "minimum_surplus": money(min_surplus), "liquidity": liquidity},
        "risk": {"shortage": short_v, "expiry": expiry_v, "payment": payment, "liquidity": liquidity,
                 "shortage_units": shortage, "expired_units": expired},
        "blocking": payment["blocking"], "version": None,
    }


def decision(evidence, names=None):
    run, risk, order = evidence["run"]["result"], evidence["risk"], evidence["order"]
    basis, opt = run["evidence_basis"], run["optimization"]
    scenarios = risk["scenarios"] if risk else {}
    # Payment ability uses the purchase-basis scenario: the order's own cash ledger was computed under it.
    scenario_id = basis.get("scenario_id")
    if scenario_id not in scenarios:
        scenario_id = next(iter(scenarios)) if len(scenarios) == 1 else None
    scenario = scenarios.get(scenario_id)
    supplier_of = {inv["terms"]: inv["supplier"] for c in run["cards"] for inv in c["ledger"]["invoices"]}
    if names is None:
        names = {line[1]: line[2] for line in order["purchase_order"]["lines"]}
    start = run["cards"][0]["ledger"]["cash"][0]["at"]
    days = basis["horizon_days"]
    zone = AMMAN if scenario and scenario.get("business_timezone") == zone_key(AMMAN) else UTC
    first_day = start.astimezone(zone).date()
    end_date = first_day + timedelta(days=days - 1)
    if scenario is not None:
        end = scenario["horizon_end"]
        assert (end if isinstance(end, date) else date.fromisoformat(str(end))) == end_date, \
            "study period differs from the recorded horizon"
    ctx = {"supplier_of": supplier_of, "names": names, "scenario": scenario, "start": start, "days": days,
           "end": str(end_date), "others": {k: v for k, v in scenarios.items() if k != scenario_id},
           "diffs": run["differences"], "priority_codes": basis["confirmed_priority_order"]}
    orders = [order_detail(i, c, ctx) for i, c in enumerate(run["cards"])]
    sel = orders[order["selection"]]
    sel["version"] = {"label": "توصية النظام المتحقق منها" if order["label"] == "SYSTEM_RECOMMENDATION" else order["label"],
                      "ref": None, "warnings": list(order["warnings"])}
    proven = opt["fallback"] is None and opt["proven_ranks"] == len(orders) and all(o["rank_proven"] for o in orders)
    fewer = None
    if len(orders) < opt["requested_ranks"]:
        limits = " ".join(str(s).lower() for s in run.get("limitations", ()))
        if "time or candidate limit" in limits:
            fewer = "بلغ البحث حدّ الوقت أو عدد السلال التي يمكن تقييمها."
        elif "time limit" in limits:
            fewer = "انتهت مهلة البحث قبل العثور على العدد المطلوب."
        elif "evaluation limit" in limits or "candidate limit" in limits:
            fewer = "بلغ البحث حدّ التقييمات."
        elif proven and run.get("proof_method") == "exhaustive":
            fewer = "اكتمل فحص جميع الاحتمالات المتاحة ضمن القيود."
        else:
            fewer = "هذه النتائج المتاحة. لم يُسجَّل سبب محدد لقلة البدائل."
    return {
        "priorities": [{"code": p, "text": PRIORITIES[p]} for p in basis["confirmed_priority_order"]],
        "study_period": {"days": days, "days_text": days_text(days), "start": str(first_day), "end": str(end_date)},
        "heading": orders_heading(len(orders), proven),
        "fewer": fewer,
        "orders": orders,
        "risk_notes": [LIMITS.get(x, x) for x in (scenario["limitations"] + scenario["assumptions"] if scenario else [])],
        "technical": {
            "method": opt["method"].upper(), "proven_ranks": opt["proven_ranks"], "requested_ranks": opt["requested_ranks"],
            "fallback": opt["fallback"], "evaluated": run["evaluated"], "policy": basis["policy_version"],
            "scenario": scenario_id, "assessment": scenario["mode"] if scenario else None,
            "assessment_status": scenario["status"] if scenario else None, "other_scenarios": sorted(ctx["others"]),
            "evidence_rows": len(run["cards"][0]["evidence"]), "revision": order["revision"], "order_ref": None,
            "run_ref": short(order["run"]), "snapshot_ref": short(order["snapshot"]), "risk_ref": short(order["risk"]),
            "proof": run["proof_method"], "priority_codes": basis["confirmed_priority_order"],
        },
    }
