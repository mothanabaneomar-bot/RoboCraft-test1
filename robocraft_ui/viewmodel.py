"""Display model for the RoboCraft interface (Batch 4B).

Pure functions from application records to display text. The browser only inserts the returned strings, so
all money and duration arithmetic stays here, in exact integer or Decimal form, under test.
Nothing here computes a financial metric: it formats values that the application already verified.
"""
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from fractions import Fraction

CURRENCY = "د.أ"
MAX_ATTEMPTS = 3  # one request plus at most two bounded retries (owner decision, 7 December 2026)
RETRY_DELAYS_S = (2, 4)

TOOLS = {
    "import_file": "استيراد ملف عروض المورد",
    "read_snapshot": "قراءة لقطة البيانات",
    "clarify": "طلب توضيح من الصيدلي",
    "evaluate_basket": "تقييم السلال وترتيبها",
    "assess_scenarios": "تقييم السلة الثابتة في السيناريو",
    "reconcile_delivery": "مطابقة حالة الإرسال",
    "present_recommendation": "عرض التوصية الموثّقة",
    "stop": "إنهاء المهمة",
}
PLAN_STEPS = {
    **TOOLS,
    "approve": "اعتماد الصيدلي", "review_order": "مراجعة الطلبية", "dispatch": "الإرسال",
    "send_test_email": "رسالة اختبار", "inspect_offers": "فحص العروض", "inspect_inventory": "فحص المخزون",
    "resolve_conflict": "حل التعارض", "review_eligibility": "مراجعة الأهلية", "compare_alternatives": "مقارنة البدائل",
    "establish_demand": "تحديد الطلب", "review_risk": "مراجعة المخاطر", "check_receipt": "التحقق من الاستلام",
}
CODES = {
    "RETURNED": "استجابة صالحة",
    "PROVIDER_UNAVAILABLE": "خدمة النموذج غير متاحة",
    "PROVIDER_TIMEOUT": "انتهت مهلة خدمة النموذج",
    "PROVIDER_QUOTA": "تجاوز حصة خدمة النموذج",
    "PROVIDER_AUTH": "رفض اعتماد خدمة النموذج",
    "PROVIDER_CONFIG": "إعداد طلب غير مقبول",
    "PROVIDER_MISSING": "النموذج غير موجود",
    "PROVIDER_INVALID": "رد غير صالح من الخدمة",
    "INTERRUPTED": "انقطع الطلب",
    "SNAPSHOT_READ": "قُرئت اللقطة",
    "OPTIMAL": "ترتيب مُثبت رياضيًا",
    "FIXED_BASKET_ASSESSED": "قُيّمت السلة الثابتة",
    "VERIFIED_REFERENCE": "مرجع موثّق",
    "VALID": "البيانات صالحة",
    "INCONSISTENT_QUOTED_PRICE": "تعارض في سعر المورد المعروض",
    "FINANCIAL_INPUTS_STALE": "مدخلات مالية قديمة",
    "FIXED_BASKET_REQUIRED": "يلزم تقييم السلة الثابتة قبل العرض",
    "UNVERIFIED_ORDER_BLOCKED": "نسخة غير متحقق منها: الاعتماد محجوب",
    "MODEL_BUDGET_EXHAUSTED": "نفدت ميزانية طلبات النموذج",
    "HOST_STOP": "أوقفها المضيف",
    # Batch 4D (11 December 2026): failover transitions and the reliability corrections.
    "FAILOVER_AVAILABILITY": "انتقال إلى نموذج بديل: خدمة النموذج غير متاحة",
    "FAILOVER_RATE_LIMIT": "انتقال إلى نموذج بديل: تجاوز حد الطلبات",
    "FAILOVER_MODEL_UNAVAILABLE": "انتقال إلى نموذج بديل: النموذج غير موجود",
    "FAILOVER_CIRCUIT_OPEN": "انتقال إلى نموذج بديل: النموذج الأساسي مستبعد مؤقتًا بعد تعثره",
    "SOURCE_REFRESH_AVAILABLE": "تُحدَّث البيانات من المصدر المعتمد، ولا يلزم سؤال الصيدلي",
    "REPETITION_LIMIT": "توقفت المهمة لتكرار الخطوة نفسها",
    # Batch 4E.1 (11 December 2026): completion and objective.
    "OBJECTIVE_UNFINISHED": "رُفض إنهاء المهمة: توجد توصية موثّقة جاهزة للعرض",
    "OBJECTIVE_UNCLEAR": "لم يتضح طلب شراء في الرسالة",
}
STATUS = {
    "ready": ("جارية", "active"),
    "waiting_for_human": ("بانتظار الصيدلي", "warning"),
    "provider_unavailable": ("توقفت بأمان: خدمة النموذج غير متاحة", "failed"),
    "revalidation_required": ("تتطلب إعادة تحقق", "warning"),
    "stopped": ("متوقفة", "neutral"),
    "recommendation_presented": ("عُرضت توصية موثّقة", "verified"),
}
TRANSIENT_LABELS = {"http_500", "http_502", "http_503", "http_504", "TimeoutError", "ConnectionResetError",
                    "RemoteDisconnected", "ConnectionAbortedError", "ConnectionRefusedError", "OSError"}


def jod(fils) -> str:
    """Exact JOD text from fils (int, Decimal, Fraction or decimal string), at least three decimals, never rounded."""
    if isinstance(fils, bool) or not isinstance(fils, (int, str, Decimal, Fraction)):
        raise TypeError("fils must be int, Decimal, Fraction or decimal string")
    if isinstance(fils, Fraction):
        d = fils.denominator
        for prime in (2, 5):
            while d % prime == 0:
                d //= prime
        if d != 1:
            raise ValueError("non-terminating amount must be shown as an exact fraction")
        with localcontext() as ctx:
            ctx.prec = 100
            fils = Decimal(fils.numerator) / Decimal(fils.denominator)
    value = Decimal(fils).scaleb(-3)
    if not value.is_finite():
        raise ValueError("finite amount required")
    places = max(3, -value.as_tuple().exponent)
    return f"{value:,.{places}f}"


def money(fils) -> dict:
    return {"value": jod(fils), "unit": CURRENCY}


def duration(ns) -> str:
    """Measured duration text: seconds with two decimals from one second, milliseconds below."""
    if isinstance(ns, bool) or not isinstance(ns, int) or ns < 0:
        raise ValueError("non-negative integer nanoseconds required")
    if ns >= 1_000_000_000:
        return f"{Decimal(ns).scaleb(-9).quantize(Decimal('0.01'), ROUND_HALF_UP)} ث"
    return f"{Decimal(ns).scaleb(-6).quantize(Decimal('0.1'), ROUND_HALF_UP)} مللي ث"


def percent(part, whole) -> str:
    if not whole:
        return "غير متاح"
    return f"{(Decimal(part) * 100 / Decimal(whole)).quantize(Decimal('0.1'), ROUND_HALF_UP)}%"


def diagnostic_text(label) -> str:
    """Readable text for a sanitized provider diagnostic (an allowlisted label, never provider message text)."""
    if not label:
        return ""
    if label.startswith("http_"):
        return "HTTP " + label[5:]
    return {"TimeoutError": "انتهت مهلة الاتصال", "turn_timeout": "انتهت مهلة الدور",
            "in_flight": "طلب سابق ما زال قائمًا", **BUDGET_TEXT,
            "ProviderError": "خطأ أبلغت عنه الخدمة داخل الرد", **BOUND_TEXT}.get(label, label)


# Sanitized labels of the application's own spending ledger (OpenRouter mode): the request was refused locally.
BUDGET_TEXT = {"SpendCapReached": "بلغ حد الإنفاق المعتمد في التطبيق؛ لم يُرسل الطلب",
               "RequestCapReached": "بلغ حد عدد الطلبات المعتمد في التطبيق؛ لم يُرسل الطلب",
               "LedgerStopped": "سجل الإنفاق متوقف بانتظار مراجعة المالك؛ لم يُرسل الطلب"}
# A reply whose reported cost or tokens exceeded the bound reserved for it (OpenRouter mode): it was received and its
# charge recorded, but the application refused it, so its proposal never reached Guard C or a tool.
BOUND_TEXT = {"CostAboveBound": "تجاوزت التكلفة المُبلّغة للرد الحد المحجوز له",
              "TokenBoundExceeded": "تجاوزت التوكنز المُبلّغة للرد الحد المحجوز له"}
# Labels of a stop for spending or credit: the ledger's own refusals and the provider's insufficient-credit refusal.
BUDGET_LABELS = set(BUDGET_TEXT) | {"http_402"}


NETWORK_LABELS = {"TimeoutError", "ConnectionResetError", "RemoteDisconnected", "ConnectionAbortedError",
                  "ConnectionRefusedError", "OSError"}
API_FAILED = "فشل محاولة الاتصال بالـ API"
API_RETRY = "إعادة محاولة الاتصال بالـ API"


def failure_source(code, label, provider="Gemini") -> dict:
    """Where a failed planner request failed. Only an HTTP status returned by the provider is an external API error.

    Connection errors are attempts to reach the API whose cause is not established; application limits and
    local guards are local errors. Nothing here infers the provider's internal cause (overload, quota tier).
    """
    if code == "RETURNED":
        return {"source": "none", "text": ""}
    if label and label.startswith("http_") and label[5:].isdigit():
        return {"source": "api", "text": f"{API_FAILED} — HTTP {label[5:]}",
                "detail": f"خطأ أعادته خدمة {provider} الخارجية"}
    if label in NETWORK_LABELS:
        return {"source": "network", "text": f"{API_FAILED} — {diagnostic_text(label)}",
                "detail": "خطأ اتصال بالشبكة؛ مصدره غير محدد"}
    if label == "turn_timeout":
        return {"source": "local", "text": "انتهت المهلة المحددة في التطبيق قبل وصول رد الـ API",
                "detail": "حد زمني محلي في التطبيق، وليس خطأ من الـ API"}
    if label == "in_flight":
        return {"source": "local", "text": "خطأ محلي في التطبيق: طلب سابق ما زال قائمًا",
                "detail": "خطأ محلي، لم يُرسل طلب إلى الـ API"}
    if label in BUDGET_TEXT:
        return {"source": "local", "text": BUDGET_TEXT[label],
                "detail": "حد محلي في التطبيق؛ لم يُرسل طلب إلى الـ API"}
    if label in BOUND_TEXT:
        return {"source": "response", "text": f"رفض التطبيق رد الـ API: {BOUND_TEXT[label]}",
                "detail": "وصل رد من الـ API واحتُسبت تكلفته المُبلّغة، ولم يُستخدم اقتراحه"}
    if code == "PROVIDER_INVALID":
        return {"source": "response", "text": "رفض التطبيق رد الـ API لأنه غير صالح",
                "detail": "وصل رد من الـ API ورفضه التحقق المحلي"}
    return {"source": "unclassified", "text": code_label(code) or "خطأ غير مصنف", "detail": "غير مصنف؛ لا يُنسب إلى الـ API"}


def code_label(code) -> str:
    """Arabic text from the reviewed mapping. Unknown codes are shown as the code itself, never paraphrased."""
    return CODES.get(code, code or "")


def status(value) -> dict:
    text, tone = STATUS.get(value, (value, "neutral"))
    return {"code": value, "text": text, "tone": tone}


def _pos(ns, whole):
    """Position or width on the time strip, in percent of the task duration, three decimals."""
    return str((Decimal(ns) * 100 / Decimal(whole)).quantize(Decimal("0.001"), ROUND_HALF_UP)) if whole else "0"


def _tokens(usage):
    return usage.get("total_tokens") if isinstance(usage, dict) else None


def substituted(entry):
    """A recorded response that named a model other than the one requested."""
    version, model = entry.get("model_version"), entry.get("model_id")
    return (entry.get("code") == "PROVIDER_MODEL_UNAVAILABLE" and isinstance(version, str) and isinstance(model, str)
            and not version.startswith(model))


def _cost(usage):
    value = usage.get("cost") if isinstance(usage, dict) else None
    try:
        return Decimal(value) if isinstance(value, str) else None
    except ArithmeticError:
        return None


def timeline(events, *, status_code, elapsed_ns, retry_delays=RETRY_DELAYS_S, provider="Gemini", billing=False,
             providers=None, free_models=()):
    """Derive the pharmacist and engineering timelines from one list of recorded agent events.

    Every entry carries the sequence numbers of the events it was derived from. Attempt numbers come from
    consecutive provider failures within a turn. Retry waits are not events: the configured value is the
    agent setting and the measured value is the recorded gap between a failed call and the next request.
    Failover modes (11 December 2026): `providers` names the API of each model and `free_models` are not billed. A
    failed call followed by a model transition is not retried after a wait: the next model is asked at once, and its
    attempts are counted from one.
    """
    events = sorted(events, key=lambda e: e["seq"])
    entries, pending, streak = [], {}, 0
    provider_ns = wait_ns = configured_ns = 0
    tokens, missing_usage, calls, failed, retries, missing_returned, api_failed = 0, 0, 0, 0, 0, 0, 0
    cost, cost_missing, routes, refused = Decimal(0), 0, [], 0
    free_calls, transitions, transition_ns = 0, 0, 0
    for i, e in enumerate(events):
        kind = e["kind"]
        if kind == "model_requested":
            pending[e.get("request_id")] = e
            continue
        if kind == "model_call":
            # The spending ledger refused the request before sending it (OpenRouter mode): it stays in the timeline
            # with its reason, but it is not an API request, API time or a request without a reported cost.
            sent = e.get("field") not in BUDGET_TEXT
            calls += sent
            refused += not sent
            start = pending.pop(e.get("request_id"), None)
            attempt = streak + 1
            ok = e.get("code") == "RETURNED"
            provider_ns += (e.get("duration_ns") or 0) if sent else 0
            used = _tokens(e.get("usage"))
            if used is None:
                missing_usage += sent
                missing_returned += e.get("code") == "RETURNED"
            else:
                tokens += used
            charged = _cost(e.get("usage"))
            if e.get("model_id") in free_models:
                free_calls += sent
            elif charged is None:
                cost_missing += sent
            else:
                cost += charged
            route = (e.get("usage") or {}).get("route") if isinstance(e.get("usage"), dict) else None
            if route and route not in routes:
                routes.append(route)
            j = next((k for k in range(i + 1, len(events)) if events[k]["kind"] == "model_requested"), len(events))
            nxt = events[j] if j < len(events) else None
            moved = any(x["kind"] == "model_transition" for x in events[i + 1:j])
            entry = {
                "type": "provider", "seq": [s for s in (start and start["seq"], e["seq"]) if s],
                "attempt": attempt, "max_attempts": MAX_ATTEMPTS, "code": e.get("code"),
                "label": e.get("field") or "", "label_text": diagnostic_text(e.get("field")),
                "text": code_label(e.get("code")),
                "duration": duration(e.get("duration_ns") or 0), "duration_ns": e.get("duration_ns") or 0,
                "offset_ns": (start or e)["offset_ns"], "model_id": e.get("model_id"),
                "model_version": e.get("model_version"), "usage": e.get("usage"), "outcome": "returned",
                "failure": failure_source(e.get("code"), e.get("field"),
                                          (providers or {}).get(e.get("model_id"), provider))
            }
            if attempt > 1:
                retries += 1
            api_failed += entry["failure"]["source"] in ("api", "network")
            if ok:
                entry["outcome"] = "recovered" if attempt > 1 else "returned"
                streak = 0
            elif moved:
                failed += sent
                streak = 0  # the next model's attempts count from one
                entry["outcome"] = "failed_over"
                entry["outcome_text"] = "، انتقلت المهمة إلى نموذج بديل دون انتظار"
                entries.append(entry)
                continue
            else:
                failed += sent
                streak += 1
                retried = nxt is not None and attempt < MAX_ATTEMPTS
                entry["outcome"] = ("retrying" if retried else
                                    "exhausted" if attempt == MAX_ATTEMPTS and e.get("field") in TRANSIENT_LABELS
                                    else "not_retried")
                if retried:
                    gap = nxt["offset_ns"] - e["offset_ns"]
                    configured = retry_delays[attempt - 1]
                    wait_ns += gap
                    configured_ns += configured * 1_000_000_000
                    entries.append(entry)
                    entries.append({"type": "wait", "seq": [e["seq"], nxt["seq"]], "after_attempt": attempt,
                                    "configured": f"{configured} ث", "configured_ns": configured * 1_000_000_000,
                                    "measured": duration(gap), "measured_ns": gap, "offset_ns": e["offset_ns"]})
                    continue
            entries.append(entry)
            continue
        if kind == "model_transition":
            before = events[i - 1] if i and events[i - 1]["kind"] == "model_call" else None
            after = next((x for x in events[i + 1:] if x["kind"] == "model_requested"), None)
            gap = after["offset_ns"] - before["offset_ns"] if before and after else None
            transitions += 1
            transition_ns += gap or 0
            source, target = (e.get("evidence_refs") or [None])[0], e.get("model_id")
            # The application page renders an entry that has a title as given: title, text, and chips in engineering view.
            entries.append({"type": "transition", "seq": [e["seq"]], "title": "انتقلت المهمة إلى نموذج بديل",
                            "code": e.get("code"), "label": e.get("field") or "", "from": source, "to": target,
                            "text": code_label(e.get("code")) + (f"، الانتقال المحلي {duration(gap)}" if gap is not None else ""),
                            "chips": [f"{e.get('code')}" + (f" / {e.get('field')}" if e.get("field") else ""),
                                      f"{source} ← {target}", "بلا انتظار؛ يشمل إعادة التحقق المحلية",
                                      "أحداث " + "، ".join(map(str, [e["seq"]]))],
                            "measured": duration(gap) if gap is not None else None, "measured_ns": gap,
                            "offset_ns": e["offset_ns"]})
            continue
        if kind in ("plan", "replanned"):
            plan = e.get("plan") or {}
            entries.append({"type": "plan", "seq": [e["seq"]], "replanned": kind == "replanned",
                            "steps": [{"code": s, "text": PLAN_STEPS.get(s, s)} for s in plan.get("steps", [])],
                            "reason": plan.get("reason"), "offset_ns": e["offset_ns"]})
        elif kind == "guard_rejected":
            entries.append({"type": "guard", "seq": [e["seq"]], "action": e.get("action"),
                            "action_text": TOOLS.get(e.get("action"), e.get("action")), "code": e.get("code"),
                            "text": code_label(e.get("code")), "duration": duration(e.get("duration_ns") or 0),
                            "offset_ns": e["offset_ns"]})
        elif kind == "guard_allowed":
            entries.append({"type": "guard_allowed", "seq": [e["seq"]], "action": e.get("action"),
                            "duration": duration(e.get("duration_ns") or 0), "offset_ns": e["offset_ns"],
                            "engineering_only": True})
        elif kind in ("tool_result", "action_result"):
            entries.append({"type": "local", "seq": [e["seq"]], "action": e.get("action"),
                            "action_text": TOOLS.get(e.get("action"), e.get("action")), "code": e.get("code"),
                            "text": code_label(e.get("code")), "duration": duration(e.get("duration_ns") or 0),
                            "duration_ns": e.get("duration_ns") or 0, "offset_ns": e["offset_ns"],
                            "warning": e.get("code") in ("INCONSISTENT_QUOTED_PRICE",)})
        elif kind == "revalidated":
            entries.append({"type": "revalidated", "seq": [e["seq"]], "code": e.get("code"),
                            "duration": duration(e.get("duration_ns") or 0), "offset_ns": e["offset_ns"],
                            "engineering_only": True})
        elif kind == "finished":
            entries.append({"type": "finished", "seq": [e["seq"]], "code": e.get("code"),
                            "text": code_label(e.get("code")), "offset_ns": e["offset_ns"], "engineering_only": True})
    final = status(status_code)
    last = entries[-1] if entries else None
    if status_code == "provider_unavailable" and last and last.get("type") == "provider":
        final["text"] = ("توقفت المهمة بأمان بعد استنفاد المحاولات" if last["outcome"] == "exhausted"
                         else "توقفت المهمة بأمان: بلغ حد الإنفاق أو الرصيد المعتمد" if last["label"] in BUDGET_LABELS
                         else "توقفت المهمة بأمان: تجاوز رد الـ API الحد المحجوز له، فلم يُستخدم وتوقف سجل الإنفاق"
                         if last["label"] in BOUND_TEXT
                         else "توقفت المهمة بأمان: ردّ نموذج غير المطلوب" if substituted(last)
                         else "توقفت المهمة بأمان بعد خطأ لا يُعاد")
    entries.append({"type": "terminal", "seq": [], "status": final, "offset_ns": elapsed_ns,
                    "elapsed": duration(elapsed_ns)})
    for entry in entries:
        entry["at"] = duration(entry["offset_ns"])
    local_ns = max(0, elapsed_ns - provider_ns - wait_ns)
    segments = []
    for entry in entries:
        if entry["type"] == "provider" and entry["label"] not in BUDGET_TEXT:  # a refused request has no API time
            segments.append({"kind": "provider-ok" if entry["code"] == "RETURNED" else "provider-error",
                             "start": _pos(entry["offset_ns"], elapsed_ns), "width": _pos(entry["duration_ns"], elapsed_ns)})
        elif entry["type"] == "wait":
            segments.append({"kind": "wait", "start": _pos(entry["offset_ns"], elapsed_ns),
                             "width": _pos(entry["measured_ns"], elapsed_ns)})
    ledger = {
        "elapsed": duration(elapsed_ns), "elapsed_ns": elapsed_ns,
        "provider": duration(provider_ns), "provider_ns": provider_ns, "provider_share": percent(provider_ns, elapsed_ns),
        "wait": duration(wait_ns), "wait_ns": wait_ns, "wait_share": percent(wait_ns, elapsed_ns),
        "local": duration(local_ns), "local_ns": local_ns, "local_share": percent(local_ns, elapsed_ns),
        "configured_wait": f"{configured_ns // 1_000_000_000} ث",
        "provider_and_configured_share": percent(provider_ns + configured_ns, elapsed_ns),
        "requests": calls, "failed_requests": failed, "returned_requests": calls - failed,
        "tokens": f"{tokens:,}", "tokens_partial": missing_usage > 0, "segments": segments,
        "retries": retries, "usage_missing_returned": missing_returned, "api_failures": api_failed,
        "api": duration(provider_ns + wait_ns), "api_share": percent(provider_ns + wait_ns, elapsed_ns),
    }
    if transitions:  # failover modes only; other ledgers keep their reviewed fields
        ledger.update(transitions=transitions, transition=duration(transition_ns), transition_ns=transition_ns)
    if billing:  # paid planner only (OpenRouter); other modes keep the reviewed ledger unchanged
        ledger.update(cost=format(cost.normalize(), "f") if calls > cost_missing or not calls else None,
                      cost_missing=cost_missing, routes=routes, refused_locally=refused)
        if free_models:
            ledger["free_calls"] = free_calls
    return {"entries": entries, "ledger": ledger, "status": final}


# ---------- Pharmacist-facing wording (owner usability feedback, 8 December 2026) ----------
# Backend identifiers stay unchanged; only their Arabic display text is defined here.
PRIORITIES = {"PROFIT": "زيادة الأرباح", "AVAILABILITY": "تقليل نقص الأدوية",
              "SAFETY": "المحافظة على السيولة والسلامة المالية"}
_EQUAL = {"PROFIT": "الربح المتوقع نفسه", "AVAILABILITY": "النقص نفسه في الأدوية", "SAFETY": "الهامش المالي نفسه"}
# Known inventory base units; anything else is shown with the neutral word "وحدة", never assumed to be tablets.
UNITS = {"UNIT": ("وحدة", "وحدات"), "TABLET": ("حبة", "حبات"), "CAPSULE": ("كبسولة", "كبسولات"),
         "AMPOULE": ("أمبولة", "أمبولات"), "VIAL": ("قارورة", "قوارير"), "BOX": ("علبة", "علب"),
         "BOTTLE": ("زجاجة", "زجاجات")}
PACK = ("عبوة", "عبوات")
COMPLETE_BASKET = "FEASIBLE"


def counted(n, forms) -> str:
    """Western digits with the Arabic counted noun: plural for 3–10 (mod 100), singular otherwise."""
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ValueError("count must be a non-negative integer")
    one, many = forms
    return f"{n} {many if 3 <= n % 100 <= 10 else one}"


def quantity_text(packs, units_per_pack, base_unit) -> str:
    return f"{counted(packs, PACK)} × {counted(units_per_pack, UNITS.get(base_unit, UNITS['UNIT']))}"


def unit_forms(base_unit):
    return UNITS.get(base_unit, UNITS["UNIT"])


def pack_note(base_units) -> str:
    """Explains the pack columns. A neutral «وحدة» is never presented as a box, tablet or bottle."""
    text = "محتوى العبوة: عدد وحدات المخزون في كل عبوة من المورد؛ والكمية الإجمالية = عدد العبوات × محتوى العبوة."
    if any(u not in UNITS or u == "UNIT" for u in base_units):
        text += " «وحدة» هي وحدة المخزون المسجلة للدواء، ولا تحدد شكلها الفعلي (علبة أو حبة أو زجاجة)."
    return text


def days_text(n, genitive=False) -> str:
    """Day count. The genitive dual (يومين) follows a preposition such as «خلال»."""
    if n == 1:
        return "يوم واحد"
    if n == 2:
        return "يومين" if genitive else "يومان"
    return f"{n} {'أيام' if 3 <= n % 100 <= 10 else 'يومًا'}"


def orders_heading(n, proven) -> dict:
    """Claim "best" only when every returned rank is mathematically proven."""
    if not proven or n == 0:
        return {"proven": False, "title": "الطلبيات المقترحة",
                "note": "لم يثبت رياضيًا أن هذا الترتيب هو الأفضل؛ راجع كل طلبية قبل الاختيار."}
    title = {1: "أفضل طلبية مقترحة", 2: "أفضل طلبيتين مقترحتين"}.get(
        n, f"أفضل {n} {'طلبيات' if 3 <= n % 100 <= 10 else 'طلبية'} مقترحة")
    return {"proven": True, "title": title,
            "note": "مرتبة حسب أولوياتك. الترتيب مُثبت رياضيًا بين كل الطلبيات الممكنة من العروض الحالية."}


def reason_text(diff, priority_order) -> str:
    """Short reason a ranked order precedes the next one, from the engine's first differing ranking key."""
    if diff is None:
        return "آخر الطلبيات المقترحة في الترتيب"
    label, better, worse = diff
    deciding = "AVAILABILITY" if label.startswith("G[") else label
    earlier = []
    if deciding in priority_order:
        earlier = [_EQUAL[p] for p in priority_order[:priority_order.index(deciding)]]
    else:
        earlier = [_EQUAL[p] for p in priority_order]
    prefix = ("، ".join(earlier) + "، و") if earlier else ""
    if label == "PROFIT":
        return f"ربح متوقع أعلى من الطلبية التالية ({jod(better)} مقابل {jod(worse)} د.أ)"
    if label.startswith("G["):
        return f"{prefix}نقص أقل في الأدوية من الطلبية التالية"
    if label == "SAFETY":
        return f"{prefix}هامش مالي أكبر من الطلبية التالية"
    if label == "commitment_fils":
        return f"{prefix}تكلفة أقل ({jod(better)} مقابل {jod(worse)} د.أ)"
    if label == "supplier_count":
        return f"{prefix}عدد موردين أقل"
    if label == "pack_count":
        return f"{prefix}عدد عبوات أقل"
    return f"{prefix}نتائج متساوية؛ رُتبت بقاعدة ثابتة لكسر التعادل"


def liquidity_state(*, evaluated, complete, breach_at) -> dict:
    """Distinguish not evaluated, unknown (incomplete assessment), breach and no observed breach.

    A missing breach time proves nothing by itself: it means "no breach observed" only when the
    assessment of that order completed without errors. A recorded breach is always shown: with a
    complete assessment it is a confirmed breach, otherwise a known breach in an incomplete assessment.
    """
    if breach_at and not (evaluated and complete):
        return {"state": "breach_incomplete", "tone": "failed",
                "text": f"ينخفض النقد دون الاحتياطي المطلوب بدءًا من {breach_at}؛ ولم يكتمل فحص السيولة"}
    if not evaluated:
        return {"state": "not_evaluated", "tone": "neutral", "text": "لم يُفحص الوضع المالي لهذه الطلبية"}
    if not complete:
        return {"state": "unknown", "tone": "warning", "text": "غير معروف: لم يكتمل فحص السيولة"}
    if breach_at:
        return {"state": "breach", "tone": "failed", "text": f"ينخفض النقد دون الاحتياطي المطلوب بدءًا من {breach_at}"}
    return {"state": "none_observed", "tone": "verified",
            "text": "لم يُرصد انخفاض للنقد دون الاحتياطي المطلوب خلال فترة الدراسة"}


# Top-bar task states and pharmacist wording for recorded tool and result codes.
# The engineering view keeps the technical labels (TOOLS, CODES) from the same events.
TASK_STATES = {
    "ready": ["قيد المعالجة", "active", "الوكيل يعمل على طلبك"],
    "waiting_for_human": ["بانتظارك", "warning", "الوكيل ينتظر ردك"],
    "revalidation_required": ["بانتظار إعادة تحقق", "warning", "تغيّرت البيانات وتلزم إعادة التحقق"],
    "recommendation_presented": ["اكتملت", "verified", "الطلبيات المقترحة جاهزة لمراجعتك"],
    "provider_unavailable": ["توقفت", "failed", "توقفت بأمان: خدمة الذكاء الاصطناعي غير متاحة"],
    "stopped": ["توقفت", "neutral", "أُنهيت المهمة"],
}
SIMPLE_ACTIONS = {
    "import_file": "استيراد ملف عروض الموردين", "read_snapshot": "قراءة بيانات الصيدلية",
    "evaluate_basket": "حساب الطلبيات الممكنة وترتيبها", "assess_scenarios": "فحص الطلبية المختارة مقابل الطلب المتوقع",
    "present_recommendation": "عرض الطلبيات المقترحة", "reconcile_delivery": "مطابقة حالة الإرسال",
    "clarify": "طلب توضيح منك", "stop": "إنهاء المهمة",
}
SIMPLE_RESULTS = {
    "SNAPSHOT_READ": "قُرئت البيانات", "OPTIMAL": "رُتبت الطلبيات وثبت الترتيب رياضيًا",
    "FIXED_BASKET_ASSESSED": "اكتمل فحص الطلبية المختارة", "VERIFIED_REFERENCE": "عُرضت مع مرجع موثّق",
    "INCONSISTENT_QUOTED_PRICE": "يوجد تعارض في سعر أحد الموردين", "FINANCIAL_INPUTS_STALE": "بيانات مالية قديمة",
    # Batch 4B.2: agent outcomes first seen in the integrated timeline (robocraft_agent/session.py)
    "HUMAN_INPUT_REQUIRED": "بانتظار إجابتك", "READ_FAILED": "تعذرت قراءة البيانات",
    "READ_ATTEMPTS_EXHAUSTED": "تعذرت قراءة البيانات بعد عدة محاولات", "PLANNER_STOP": "قرر الوكيل إنهاء المهمة",
    "OBJECTIVE_UNFINISHED": "توجد توصية موثّقة جاهزة لم تُعرض عليك بعد", "OBJECTIVE_UNCLEAR": "لم يتضح طلب شراء في رسالتك",
}


# ---------- Medicine-level risks (owner final UI corrections, 9 December 2026) ----------
# Every quantity comes from the financial engine's daily stock ledger (robocraft/basket.py StockDay): demand,
# issued (units actually dispensed after each delivery's arrival), shortage and expired_physical. Values are only
# grouped by medicine; an order-level amount is never divided between medicines.
MEDICINES = ("دواء", "أدوية")
AVAILABLE_NOTE = ("الكمية المتوفرة بعد الشراء: ما توفّر فعلًا في أيام الطلب من المخزون والطلبية بعد وصول كل شحنة "
                  "في موعدها، كما يحسبه المحرك المالي.")


def medicine_phrase(name) -> str:
    return name if name.startswith("دواء") else f"دواء {name}"


def per_medicine(stock, base_units, names) -> list:
    """Group the engine's daily stock rows by medicine, in ledger order. Raises if a day does not reconcile."""
    out = {}
    for d in stock:
        issued = sum(n for _, _, n in d["issued"])
        if min(d["demand"], d["shortage"], d["expired_physical"], issued) < 0 or d["demand"] - d["shortage"] != issued:
            raise ValueError(f"stock ledger day does not reconcile: {d['sku']} {d['day']}")
        m = out.setdefault(d["sku"], {"sku": d["sku"], "name": names.get(d["sku"]), "unit": base_units.get(d["sku"]),
                                      "demand": 0, "available": 0, "shortage": 0, "expired": 0,
                                      "shortage_days": [], "expiry_days": []})
        m["demand"] += d["demand"]
        m["available"] += issued
        m["shortage"] += d["shortage"]
        m["expired"] += d["expired_physical"]
        if d["shortage"]:
            m["shortage_days"].append(str(d["day"]))
        if d["expired_physical"]:
            m["expiry_days"].append(str(d["day"]))
    return list(out.values())


def _label(m):
    return m["name"] or f"{m['sku']} (الاسم غير متاح)"


def _names(items):
    return "، ".join(_label(m) for m in items)


def shortage_view(meds, *, days, complete) -> dict:
    """Expected shortage per medicine. Absence of shortage is stated only for a completed assessment."""
    hit = [m for m in meds if m["shortage"]]
    within = days_text(days, genitive=True)
    items = [{"medicine": _label(m), "demand": counted(m["demand"], unit_forms(m["unit"])),
              "available": counted(m["available"], unit_forms(m["unit"])),
              "shortage": counted(m["shortage"], unit_forms(m["unit"])), "days": m["shortage_days"]} for m in hit]
    if len(hit) == 1:
        m = hit[0]
        text = f"نقص متوقع في {medicine_phrase(_label(m))} بمقدار {counted(m['shortage'], unit_forms(m['unit']))} خلال {within}."
    elif hit:
        text = f"نقص متوقع في {counted(len(hit), MEDICINES)} خلال {within}: {_names(hit)}."
    elif complete:
        text = "لا يُتوقع نقص في أي دواء خلال فترة الدراسة."
    else:
        text = "غير معروف: لم يكتمل التقييم، فلا يُعد غياب النقص دليلًا على توفر الأدوية."
    state = "listed" if hit else "none" if complete else "unknown"
    return {"state": state, "text": text, "items": items, "note": AVAILABLE_NOTE, "incomplete": not complete}


def expiry_view(meds, *, days, complete, expiry_loss_fils, exposures, horizon_end, names, base_units) -> dict:
    """Projected expiry before sale per medicine, separated from stock that remains after the study period.

    The engine reports the expiry loss for the whole order only. It is attributed to a medicine only when the
    order's ledger covers that single medicine; otherwise the per-medicine loss is shown as unavailable.
    """
    hit = [m for m in meds if m["expired"]]
    single = len(meds) == 1
    loss = Fraction(expiry_loss_fils)  # the engine's exact value; jod() refuses non-terminating amounts
    within = days_text(days, genitive=True)
    items = [{"medicine": _label(m), "units": counted(m["expired"], unit_forms(m["unit"])), "days": m["expiry_days"],
              "loss": money(loss) if single else None} for m in hit]
    if len(hit) == 1:
        m = hit[0]
        text = (f"يُتوقع انتهاء صلاحية {counted(m['expired'], unit_forms(m['unit']))} من {medicine_phrase(_label(m))} "
                f"قبل بيعها خلال {within}.")
    elif hit:
        text = f"يُتوقع انتهاء صلاحية كميات من {counted(len(hit), MEDICINES)} قبل بيعها خلال {within}: {_names(hit)}."
    elif loss:
        text = f"خسارة متوقعة بسبب انتهاء الصلاحية بقيمة {jod(loss)} {CURRENCY}."
    elif complete:
        text = "لا يُتوقع انتهاء صلاحية أي كمية قبل بيعها خلال فترة الدراسة."
    else:
        text = "غير معروف: لم يكتمل التقييم، فلا يُعد غياب الخسارة دليلًا على عدم وجودها."
    end = horizon_end if isinstance(horizon_end, date) else date.fromisoformat(str(horizon_end))
    remaining = []
    for x in exposures:
        last = x["last_usable"] if isinstance(x["last_usable"], date) else date.fromisoformat(str(x["last_usable"]))
        units = sum(int(x[k]) for k in ("usable", "reserved", "damaged", "quarantined"))
        remaining.append({"medicine": names.get(x["sku"]) or f"{x['sku']} (الاسم غير متاح)",
                          "units": counted(units, unit_forms(base_units.get(x["sku"]))), "last_usable": str(last),
                          "left": f"{days_text((last - end).days)} بعد نهاية الفترة"})
    return {"state": "listed" if hit or loss else "none" if complete else "unknown", "text": text, "items": items,
            "loss": money(loss), "loss_per_medicine": single, "remaining": remaining, "incomplete": not complete,
            "remaining_text": ("مخزون يبقى بعد نهاية الفترة ولا يُحسب خسارة متوقعة. لا تحدد السياسة عتبة لـ«قرب انتهاء "
                               "الصلاحية»، لذا تظهر المدة المتبقية فقط.") if remaining else
                              ("لا يتبقى مخزون بعد نهاية فترة الدراسة." if complete else "")}


def payment_ability(liquidity, *, minimum_surplus_fils, low_at, minimum_balance_fils, reserve, breach_at=None,
                    scenario_breaches=(), unassessed=()) -> dict:
    """«قدرة الصيدلية على الدفع»: whether projected cash stays above the required reserve for the whole period.

    Zero surplus (only the reserve remains) is a warning, distinct from a breach. Incomplete or missing
    assessments are never presented as safe, and they block confirmation like a breach.
    A breach is dated by the engine's first breach (first cash point below the reserve); the lowest point
    (maximum deficit, low_at) is a different instant and is labelled separately.
    scenario_breaches: (scenario, first breach, lowest surplus) recorded for this order in other assessed
    scenarios; their lowest-point date is not recorded, so none is shown. Any known breach blocks confirmation.
    unassessed: other scenarios whose assessment of this order did not complete.
    """
    state = liquidity["state"]
    rows = [["أدنى رصيد متوقع", money(minimum_balance_fils)], ["الاحتياطي المالي المطلوب", reserve],
            ["أدنى فائض فوق الاحتياطي", money(minimum_surplus_fils)]]
    if state in ("breach", "breach_incomplete"):
        if not breach_at:
            raise ValueError("a breach needs the engine's first breach instant")
        rows += [["أول انخفاض دون الاحتياطي", breach_at], ["موعد أكبر عجز", low_at]]
    else:
        rows.append(["موعد أدنى نقطة", low_at])
    for name, first, lowest in scenario_breaches:
        rows += [[f"اختبار المخاطر «{name}»: أول انخفاض دون الاحتياطي", first], [f"اختبار المخاطر «{name}»: أدنى فائض فوق الاحتياطي", lowest]]
    rows += [[f"اختبار المخاطر «{name}»", "لم يكتمل تقييمه لهذه الطلبية"] for name in unassessed]
    if state == "breach_incomplete":
        return {"state": "breach_incomplete", "tone": "failed", "blocking": True, "rows": rows,
                "text": f"لا يكفي النقد: ينخفض النقد المتوقع دون الاحتياطي المالي المطلوب بدءًا من {breach_at}، "
                        "ولم يكتمل فحص القدرة على الدفع."}
    if scenario_breaches and state in ("none_observed", "unknown", "not_evaluated"):
        name, first, _ = min(scenario_breaches, key=lambda x: x[1])
        return {"state": "scenario_breach", "tone": "failed", "blocking": True, "rows": rows,
                "text": f"لا يكفي النقد في اختبار المخاطر «{name}»: ينخفض النقد المتوقع دون الاحتياطي المالي المطلوب بدءًا من {first}."}
    if state == "none_observed":
        if minimum_surplus_fils < 0:
            raise ValueError("a negative surplus cannot be reported as no breach")
        if minimum_surplus_fils == 0:
            return {"state": "reserve_only", "tone": "warning", "blocking": False, "rows": rows,
                    "text": "قد يتبقى الاحتياطي المالي فقط، دون أموال إضافية متاحة."}
        return {"state": "above_reserve", "tone": "verified", "blocking": False, "rows": rows,
                "text": "يبقى النقد المتوقع فوق الاحتياطي المالي المطلوب طوال فترة الدراسة."}
    if state == "breach":
        return {"state": "breach", "tone": "failed", "blocking": True, "rows": rows,
                "text": f"لا يكفي النقد: ينخفض النقد المتوقع دون الاحتياطي المالي المطلوب بدءًا من {breach_at}."}
    if state == "unknown":
        return {"state": "unknown", "tone": "warning", "blocking": True, "rows": rows,
                "text": "غير معروف: لم يكتمل فحص القدرة على الدفع، ولا يُعد ذلك دليلًا على الأمان."}
    return {"state": "not_evaluated", "tone": "neutral", "blocking": True, "rows": rows,
            "text": "لم تُفحص قدرة الصيدلية على الدفع لهذه الطلبية، ولا يُعد ذلك دليلًا على الأمان."}


# ---------- Dispatch state and engineering-audit statistics ----------
def dispatch_state(*, actual, simulated, confirmed, uncertain) -> dict:
    """Recorded dispatch evidence only: actual, simulated, none, uncertain or confirmed delivery."""
    if actual and confirmed:
        return {"state": "confirmed", "short": "تأكد الاستلام", "text": "أُرسلت الطلبية وتأكد استلامها"}
    if actual and uncertain:
        return {"state": "uncertain", "short": "غير محسوم", "text": "أُرسلت والاستلام غير محسوم؛ لا إعادة إرسال تلقائية"}
    if actual:
        return {"state": "actual", "short": "أُرسلت", "text": "أُرسلت الطلبية فعليًا ولم يُسجَّل تأكيد الاستلام"}
    if simulated:
        return {"state": "simulated", "short": "محاكاة فقط", "text": f"إرسال محاكاة فقط ({simulated})، دون إرسال فعلي"}
    return {"state": "none", "short": "لم تُرسل", "text": "لم تُرسل الطلبية: لا إرسال فعلي ولا محاكاة"}


def audit_metrics(L, *, tool_calls, dispatch, model, versions, config) -> list:
    """Labelled statistics for «سجل عمل الوكيل». Measured values come from the timeline ledger of recorded events."""
    tokens_note = "وحدات معالجة للنص والبيانات كما أبلغت عنها خدمة الذكاء الاصطناعي، وليست رصيدًا ماليًا أو حصة طلبات متبقية."
    if L["tokens_partial"] and not L["usage_missing_returned"]:
        tokens_note += " التوكنز المسجلة للاستجابات الناجحة فقط."
    elif L["tokens_partial"]:
        tokens_note += " بعض الاستجابات بلا استخدام مُبلّغ، فالمجموع جزئي."
    refused = L.get("refused_locally") or 0  # OpenRouter mode only: requests the spending ledger never sent
    return [
        {"k": "إجمالي مدة التنفيذ", "v": L["elapsed"], "q": "من بدء المهمة حتى اكتمالها أو إيقافها."},
        {"k": "عدد طلبات الـ API", "v": str(L["requests"]),
         "q": f"{L['returned_requests']} ناجحة و{L['failed_requests']} فاشلة؛ منها {counted(L['retries'], ('إعادة محاولة', 'إعادات محاولة'))}. يُعد كل طلب مرة واحدة."
              + (" ورفض التطبيق " + ("طلبًا واحدًا" if refused == 1 else counted(refused, ("طلبًا", "طلبات")))
                 + " قبل إرساله بسبب حد الإنفاق أو توقف سجل الإنفاق." if refused else "")},
        {"k": "مهلة استجابة الـ API", "v": L["provider"], "share": L["provider_share"],
         "q": "الوقت الفعلي المستغرق من إرسال الطلب حتى وصول الرد أو الخطأ. "
              f"ليست المهلة القصوى المضبوطة للطلب ({config['http_timeout']})."},
        {"k": "وقت الانتظار قبل إعادة الاتصال بالـ API", "v": L["wait"], "share": L["wait_share"],
         "q": f"وقت مقاس من السجل. الانتظار المضبوط: {config['retry_delays']} (المجموع المضبوط {L['configured_wait']})."},
        {"k": "إجمالي الوقت المرتبط بالـ API", "v": L["api"], "share": L["api_share"],
         "q": "زمن استجابة الـ API الخارجي مع فترات الانتظار المقصودة التي يضيفها التطبيق قبل إعادة المحاولة."},
        {"k": "وقت المعالجة المحلية وعمليات أخرى", "v": L["local"], "share": L["local_share"],
         "q": "باقي المدة بعد طرح زمن الـ API والانتظار؛ ليس قياسًا مباشرًا للمعالجة المحلية."},
        {"k": "التوكنز المستهلكة (Tokens)", "v": L["tokens"], "q": tokens_note},
        {"k": "عدد عمليات تنفيذ الأدوات", "v": str(tool_calls), "q": "عدد مرات تنفيذ الأدوات، وليس عدد الأدوات المختلفة."},
        {"k": "حالة إرسال الطلبية", "v": dispatch["short"], "q": dispatch["text"] + "، حسب الأدلة المسجلة في التجربة."},
        {"k": "نموذج الذكاء الاصطناعي المستخدم", "v": model,
         "q": "الإصدار المسجل في الردود: " + ("، ".join(versions) if versions else "غير مسجل")},
    ] + (billing_rows(L, config) if config.get("billing") else [])


def billing_rows(L, config) -> list:
    """Reported cost and routing for a paid planner (OpenRouter). Reported values only; nothing is estimated here."""
    unit = f"بوحدة {config['cost_unit']}."  # in the note: the tile holds only the number, so it never overflows
    if not L["requests"]:
        value, note = "0", f"{unit} لم يُرسل أي طلب إلى {config['api']} في هذه المهمة."
    elif L["cost"] is None:
        value, note = "غير مُبلّغ", "لم تُبلّغ الخدمة عن تكلفة أي طلب في هذه المهمة."
    else:
        value = L["cost"]
        note = f"{unit} مجموع التكلفة التي أبلغت عنها الخدمة لكل طلب في هذه المهمة."
        if L["cost_missing"]:
            note += f" {counted(L['cost_missing'], ('طلب', 'طلبات'))} بلا تكلفة مُبلّغة، فالمجموع جزئي؛ سجل الإنفاق يحتسبها بتكلفتها المُبلّغة إن وُجدت، وإلا بحدها الأعلى."
    if L.get("free_calls"):
        note += f" {counted(L['free_calls'], ('طلب', 'طلبات'))} إلى Gemini المجاني بلا تكلفة."
    routing = ("قد تنتقل المهمة مرة واحدة إلى نموذج بديل، ويظهر الانتقال وسببه في الخط الزمني." if config.get("failover")
               else "النموذج نفسه دائمًا، ولا تبديل تلقائي بين النماذج.")
    return [{"k": "التكلفة المُبلّغة لهذه المهمة", "v": value, "q": note},
            {"k": "المزوّد الذي نفّذ الطلبات", "v": "، ".join(L["routes"]) if L["routes"] else "غير مُبلّغ",
             "q": f"كما أبلغت عنه {config['api']} في كل رد؛ {routing}"}]


# Timeline wording for the browser; kept here so the page stays within its size budget.
TIMELINE_WORDS = {
    "failed_legend": "فشل الاتصال بالـ API", "retry_legend": API_RETRY, "retry": API_RETRY,
    "response_legend": "مهلة استجابة الـ API", "local_legend": "المعالجة المحلية وعمليات أخرى",
    "dashed_note": "الفاصل المتقطع انتظار مقصود قبل محاولة الاتصال التالية، وليس طلبًا نشطًا إلى الـ API.",
    "ok": "رد من الـ API", "recovered": "نجحت إعادة محاولة الاتصال بالـ API",
}
