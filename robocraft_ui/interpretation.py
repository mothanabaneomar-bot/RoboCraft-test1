"""Read-only comparisons for the integrated purchase view. Never publish or approve a basket here."""
from fractions import Fraction

from robocraft.contracts import Offer
from robocraft.risk import assess
from robocraft_agent.contracts import Rejection
from .present import assessed, matched, plain
from .viewmodel import COMPLETE_BASKET, money, per_medicine, unit_forms


def _valid(scenario, basket):
    return (assessed(scenario, basket) and basket["status"] == COMPLETE_BASKET
            and not basket["violations"] and not basket["first_liquidity_breach"])


def _gaps(stock, units):
    return {m["sku"]: m["shortage"] for m in per_medicine(stock, units, {}) if m["shortage"]}


def _reference(inputs, run, scenarios):
    """Return one verified empty outcome per assessed scenario plus daily base stock."""
    sid = inputs.terms.scenario_id
    catalog = inputs.risk_catalog()
    if (inputs.terms.basis != "scenario" or not inputs.cost_policy or not inputs.terms_match()
            or plain(inputs.terms) != run["evidence_basis"] or sid not in scenarios
            or not inputs.required_scenarios <= scenarios.keys() or not scenarios.keys() <= catalog.keys()
            or any(s["mode"] != "FIXED_BASKETS" or s["scenario_id"] != k for k, s in scenarios.items())):
        return None
    inputs.check_contract()
    empty = next((c for c in run["cards"] if not c["packs"]), None)
    if empty is not None:
        # A returned candidate has both a verified daily ledger and its own fixed risk rows.
        baseline = {k: matched(s, empty) for k, s in scenarios.items()}
        if (any(not _valid(s, baseline[k]) for k, s in scenarios.items())
                or empty["status"] != COMPLETE_BASKET or empty["commitment_fils"]
                or empty["contribution_fils"] != Fraction(baseline[sid]["contribution_fils"])):
            return None
        stock = empty["ledger"]["stock"]
        expiry = empty["profit_fils"]["expiry_loss"]
    else:
        # One public fixed assessment, including both independent verifiers. No optimizer,
        # purchase tool, forecast conversion, new order or modification of saved risk.
        results = assess(inputs.for_order(inputs.report), tuple(catalog[k] for k in scenarios),
                         {"no-purchase": {}}, cost_policy=inputs.cost_policy, draw_at=inputs.draw_at,
                         max_age=inputs.max_age, warn_above=inputs.warn_above,
                         largest_remainder_terms=inputs.remainder, reoptimize=False)
        baseline = {}
        stock = None
        for result in results:
            r = plain(result.to_dict())
            key = r["scenario_id"]
            saved = scenarios[key]
            if any(saved[field] != r[field] for field in (
                    "base_snapshot_id", "comparison_id", "mode", "source_ref", "confirmation_ref",
                    "cutoff", "business_timezone", "horizon_end", "basis", "demand", "assumptions")):
                return None
            b = matched(r, {"packs": {}})
            if not assessed(r, b) or b["commitment_fils"]:
                return None
            baseline[key] = b
            if key == sid:
                stock = plain(result.baskets[0].evaluation.result.stock)
                expiry = result.baskets[0].profit.expiry_loss
        if stock is None or baseline.keys() != scenarios.keys():
            return None
    gaps = _gaps(stock, run["cards"][0]["base_units"])
    if sum(gaps.values()) != baseline[sid]["shortage_units"]:
        return None
    return baseline, gaps, expiry


def budget_comparison(original, study, previous):
    """Reuse the verified original deficit set. Never rerun a basket to format a comparison."""
    first = original["card"]
    second = study["result"]["cards"][0]
    gap_rows = previous.get("coverage")
    gaps = {r["sku"]: r["missing"] for r in gap_rows["rows"]} if gap_rows else None

    def metrics(card, budget):
        stock = per_medicine(card["ledger"]["stock"], card["base_units"], {})
        cash = card["ledger"]["cash"]
        cover = coverage(gaps, stock, {}, {}) if gaps is not None else None
        return dict(ceiling=money(budget[1]), cost=money(card["commitment_fils"]),
                    contribution=money(card["contribution_fils"]), proven=card["rank_proven"],
                    expiry=money(card["profit_fils"]["expiry_loss"]),
                    reserve=money(max(r["reserve"] for r in cash)),
                    surplus=money(min(r["balance"] - r["reserve"] for r in cash)),
                    shortages=sum(m["shortage"] > 0 for m in stock),
                    expiring=sum(m["expired"] > 0 for m in stock),
                    coverage=[cover[k] for k in ("full", "partial", "uncovered")] if cover else None)

    before, after = first["contribution_fils"], second["contribution_fils"]
    return dict(original=metrics(first, original["order_budget"]), alternative=metrics(second, study["budget"]),
                cost_change=money(second["commitment_fils"] - first["commitment_fils"]),
                effect=money(after - before), direction=(after > before) - (after < before),
                loss=after < 0, lower_surplus=min(r["balance"] - r["reserve"] for r in second["ledger"]["cash"])
                < min(r["balance"] - r["reserve"] for r in first["ledger"]["cash"]),
                higher_expiry=second["profit_fils"]["expiry_loss"] > first["profit_fils"]["expiry_loss"],
                worse_shortage=any(a["shortage"] > b["shortage"] for a, b in zip(
                    second["ledger"]["stock"], first["ledger"]["stock"], strict=True)),
                scenarios=len(study["scenarios"]))


def coverage(gaps, medicines, arrivals, draws):
    """Count SKU types where the empty basket missed daily demand, never sum different units."""
    by_sku = {m["sku"]: m for m in medicines}
    counts = dict(full=0, partial=0, uncovered=0)
    rows = []
    for sku, missing in sorted(gaps.items()):
        m = by_sku[sku]
        left = m["shortage"]
        state = "full" if left == 0 else "partial" if left < missing else "uncovered"
        counts[state] += 1
        rows.append(dict(sku=sku, name=m["name"], unit=unit_forms(m["unit"])[0], missing=missing,
                         remaining=left, state=state))
    facts = []
    for m in medicines:
        if not m["shortage"]:
            continue
        sku, first = m["sku"], min(m["shortage_days"])
        if sku not in arrivals:
            reason = "no_offer"
        elif first in draws and arrivals[sku] > draws[first]:
            reason = "later"
        else:
            reason = "unknown"
        facts.append(dict(sku=sku, name=m["name"], day=first, reason=reason))
    return dict(required=len(gaps), **counts, rows=rows, facts=facts)


def _comparison(card, scenarios, sid, baseline):
    changes = []
    for key, scenario in scenarios.items():
        purchase = matched(scenario, card)
        if (not _valid(scenario, purchase) or baseline[key]["status"] != COMPLETE_BASKET
                or baseline[key]["violations"] or baseline[key]["first_liquidity_breach"]):
            return None
        value = Fraction(purchase["contribution_fils"])
        if key == sid and (card["status"] != COMPLETE_BASKET or value != card["contribution_fils"]
                           or card["commitment_fils"] != purchase["commitment_fils"]):
            return None
        before = Fraction(baseline[key]["contribution_fils"])
        changes.append(dict(scenario=key, basis=key == sid, reference=money(before),
                            effect=money(value - before), direction=(value > before) - (value < before)))
    return sorted(changes, key=lambda row: not row["basis"])


def interpret(inputs, evidence):
    """Optional view. Refuse an incomplete comparison, including unassessed mandatory risk."""
    order, record, risk = evidence["order"], evidence["run"], evidence["risk"]
    if (not risk or risk["run"] != order["run"] or record["snapshot"] != order["snapshot"]
            or record["revision"] != order["revision"]):
        return None
    run, scenarios = record["result"], risk["scenarios"]
    try:
        reference = _reference(inputs, run, scenarios)
        if not reference:
            return None
        baseline, gaps, expiry = reference
        arrivals = {}
        for row in inputs.report.accepted:
            offer = row.value
            if isinstance(offer, Offer) and offer.max_packs:
                arrivals[offer.sku_id] = min(arrivals.get(offer.sku_id, offer.arrival_at), offer.arrival_at)
        draws = {str(day): at for day, at in inputs.draw_at.items()}
        names = dict(inputs.sheet_source[4]) if inputs.sheet_source else {}
        result = []
        for card in run["cards"]:
            change = _comparison(card, scenarios, inputs.terms.scenario_id, baseline)
            meds = per_medicine(card["ledger"]["stock"], card["base_units"], names)
            sid = inputs.terms.scenario_id
            complete = _valid(scenarios[sid], matched(scenarios[sid], card))
            floor = any(code == "TARGET_FLOOR" for code, _ in baseline[sid]["violations"])
            if change:
                change[0].update(expiry=money(expiry), minimum_surplus=money(baseline[sid]["minimum_surplus_fils"]))
            result.append(dict(comparison=change, reference_floor=floor,
                               coverage=coverage(gaps, meds, arrivals, draws) if complete else None))
        return result
    except (ValueError, Rejection, ArithmeticError, KeyError):
        # Includes a failed independent check on the optional reference. Never present
        # its unverified numbers or silently replace them with zero.
        return None
