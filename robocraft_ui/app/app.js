import {wording, comparison, meaning, figure, breakdown} from "./finance-copy.js";
import {amman,localCopy} from "./amman.js";
const S = { st: null, meta: null, view: "home", rank: 0, prio: null, answer: {}, goal: "", note: null, busy: false,
  live: false, open: {}, dlg: null, mark: null, lat: [] };
const VIEWS = ["home", "order", "history", "audit"];
const OPEN = ["planning", "pending", "edited", "approved"];
let TASK, ACT, RES, TW;
{ const m = location.hash.match(/token=([\w-]+)/); if (m) { sessionStorage.setItem("rc", m[1]); window.history.replaceState(null, "", "#/home"); } }
const TOKEN = sessionStorage.getItem("rc") || "";
globalThis.rcLatency = S.lat;

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v === null || v === undefined) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const num = (t) => h("bdi", { class: "num" }, t);
const amt = (m, note) => m ? h("span", { class: m.value.startsWith("-") ? "amt negative" : "amt" }, num(m.value), h("span", { class: "cur" }, m.unit))
  : h("span", { class: "faint" }, note || "غير متاح");
const badge = (tone, text) => h("span", { class: `badge ${tone}` }, text);
const code = (t) => h("span", { class: "code" }, t);
const note = (...t) => h("p", { class: "note" }, t);
const sec = (title, aside, ...body) => h("section", { class: "sec" },
  h("div", { class: "sec-h" }, h("h2", {}, title), aside ? h("div", { class: "aside" }, aside) : null), body);
const box = (...x) => h("div", { class: "sheet" }, h("div", { class: "sec" }, x));
const kv = (...pairs) => h("dl", { class: "kv" }, pairs.map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));
const sums = (cls, pairs) => h("dl", { class: `kv ${cls}` }, pairs.map(([k, v], i) => {
  const s = i === pairs.length - 1 ? "sum" : null; return [h("dt", { class: s }, k), h("dd", { class: s }, amt(v))]; }));
const names = (items) => items.flatMap((x, i) => [i ? "، " : null, h("bdi", {}, x)]);
const period = (p) => [p.days_text, ": من ", num(p.start), " إلى ", num(p.end)];
// "~" numeric column, "!" hidden on narrow screens
const th = (t) => h("th", { class: [t.includes("~") && "n", t.includes("!") && "hide-s"].filter(Boolean).join(" ") || null }, t.replace(/[~!]/g, ""));
const table = (cols, rows, wrap, cls) => h("div", { class: wrap || "tw" }, h("table", { class: cls }, h("thead", {}, h("tr", {}, cols.map(th))), h("tbody", {}, rows)));
const td = (v, c) => h("td", { class: c }, v);
const btn = (text, onclick, cls, off, k) => h("button", { type: "button", class: `btn ${cls || ""}`, disabled: off || S.busy || null, onclick, "data-k": k }, text);
const banner = (tone, ...t) => h("div", { class: `banner ${tone}`, role: tone === "bad" ? "alert" : "status" }, h("p", {}, t));
const det = (k, dflt, cls, summary, ...body) => h("details", { class: cls, "data-k": k, "data-d": dflt ? 1 : null, open: (S.open[k] ?? dflt) || null },
  h("summary", {}, summary), h("div", { class: cls === "wd" ? "wd-b" : "fold-b" }, body));

/* Token header on every request, including the fetch-based stream */
async function api(path, body) {
  const r = await fetch(path, { method: body ? "POST" : "GET", cache: "no-store", body: body && JSON.stringify(body),
    headers: { "X-RoboCraft-Token": TOKEN, ...(body ? { "Content-Type": "application/json" } : {}) } });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(d, { status: r.status });
  return d;
}
async function act(path, body) {
  if (S.busy) return;
  S.busy = true; S.note = path === "/api/confirm" ? ["info", "جارٍ التحقق من صلاحية الطلبية المعتمدة قبل إرسالها…"] : null; S.studying = body.study === "analyze"; paint();
  try { const d = await api(path, { task: S.st.task?.id, ...body }); S.note = d.text ? ["info", d.text] : null; apply(await api("/api/state")); }
  catch (e) {
    const b = S.st.budget;
    S.note = e.error === "BUDGET_EXCEEDED" && b?.period && body.snapshot === b.snapshot
      ? ["bad", e.text, " المتبقي من ميزانية الشراء ", amt(b.period), " وفق الملف المالي المستورد."]
      : ["bad", e.text || "تعذر الاتصال بالخادم المحلي. لم يُسجَّل أي إجراء جديد."];
  }
  S.busy = false; S.studying = false; paint();
}
async function stream() {
  for (;;) {
    try {
      const r = await fetch("/api/stream", { cache: "no-store", headers: { "X-RoboCraft-Token": TOKEN, "Last-Event-ID": String(S.st ? S.st.seq : -1) } });
      if (!r.ok) throw r.status;
      S.live = true; paint();
      const rd = r.body.pipeThrough(new TextDecoderStream()).getReader();
      let buf = "", i;
      for (;;) {
        const { value, done } = await rd.read();
        if (done) break;
        buf += value;
        while ((i = buf.indexOf("\n\n")) >= 0) {
          const data = buf.slice(0, i).split("\n").filter((l) => l.startsWith("data: ")).map((l) => l.slice(6)).join("\n");
          buf = buf.slice(i + 2);
          if (data) { const st = JSON.parse(data); if (apply(st) && st.event_at) S.mark = st.event_at; }
        }
      }
    } catch (e) { if (e === 403) return fail(); }
    S.live = false; paint();
    await new Promise((r) => setTimeout(r, 1500));
  }
}
// Whole states keyed by event sequence: older ones are ignored, so a reconnect cannot duplicate anything.
const ver = (s) => s?.task?.decision?.orders.find((o) => o.version)?.version.id;
function apply(st) {
  if (S.st && st.seq < S.st.seq) return false;
  if (st.meta) S.meta = st.meta;
  if (st.task && st.task.id !== S.st?.task?.id) S.goal = "";
  if (S.prio && ver(S.st) !== ver(st)) S.prio = null;
  const dlg = document.getElementById("confirm");
  if (dlg.open && S.dlg && S.dlg !== ver(st)) { dlg.close(); S.note = ["warn", "تغيّرت الطلبية أثناء المراجعة، فأُغلقت نافذة التأكيد. راجع النسخة الحالية."]; }
  S.st = st;
  paint();
  return true;
}
let raf = 0;
const paint = () => { if (!raf && S.st) raf = requestAnimationFrame(() => { raf = 0; render(); }); };
const fail = () => document.getElementById("main").replaceChildren(banner("bad", "رُفض الاتصال: افتح التطبيق من الرابط الذي طبعه الخادم على هذا الجهاز."));

function route() {
  const [path, query] = location.hash.replace(/^#\/?/, "").split("?");
  S.view = VIEWS.includes(path) ? path : "home";
  S.rank = Number(new URLSearchParams(query || "").get("rank")) || 0;
  paint();
}

function render() {
  const st = S.st, c = st.task, main = document.getElementById("main");
  const focus = document.activeElement?.dataset?.k;
  document.querySelectorAll(".tabs a").forEach((a) => {
    if (a.dataset.view === S.view) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  const bar = document.getElementById("mode");
  bar.hidden = false;
  bar.replaceChildren(h("span", { class: "demo-tag" }, st.session.label), h("span", { class: "demo-t" }, st.session.text, " · توقيت عمّان"));
  const [word, tone, text] = !c ? ["لا مهمة", "neutral", "ابدأ مهمة شراء من الرئيسية"]
    : c.decided || TASK[c.status.code] || [c.status.text, c.status.tone, ""];
  document.getElementById("task").replaceChildren(badge(tone, word), h("span", { class: "t" }, text),
    c ? h("span", { class: "faint" }, "المدة ", num(c.elapsed)) : "",
    S.live ? "" : badge("warning", "انقطع الاتصال المباشر؛ تجري إعادة الاتصال"));
  main.replaceChildren(S.note ? banner(...S.note) : "", ({ home, order, history, audit })[S.view](c));
  document.title = `روبوكرافت · ${document.querySelector(`.tabs a[data-view="${S.view}"]`).textContent}`;
  for (const t of main.querySelectorAll("table")) {
    const cols = [...t.querySelectorAll("thead th")].map((x) => x.textContent);
    for (const row of t.querySelectorAll("tbody tr")) [...row.cells].forEach((x, i) => x.setAttribute("data-label", cols[i] || ""));
  }
  if (focus) main.querySelector(`[data-k="${focus}"]`)?.focus();
  if (!main.dataset.ready) performance.mark("rc-ready");
  main.dataset.ready = "1";
  if (S.mark) { S.lat.push(Date.now() - S.mark * 1000); S.mark = null; }
}

const pageHead = (title, sub, extra) => h("div", { class: "head" },
  h("div", {}, h("h1", {}, title), sub ? h("p", { class: "lead" }, sub) : null), extra || null);
const active = (c) => c && !["cancelled", "stopped"].includes(c.phase);

/* Time split and timeline (one event source, two levels) */
function strip(L) {
  const track = h("div", { class: "track", role: "img",
    "aria-label": `توزيع الزمن: ${TW.response_legend} ${L.provider_share}، ${TW.retry_legend} ${L.wait_share}، ${TW.local_legend} ${L.local_share}` });
  for (const s of L.segments) {
    const seg = h("span", { class: `seg ${s.kind}` });
    seg.style.insetInlineStart = `${s.start}%`;
    seg.style.width = `${s.width}%`;
    track.append(seg);
  }
  const part = (cls, t, v, sh) => h("span", { class: cls }, t, v ? [" ", h("b", {}, num(v)), " · ", num(sh)] : null);
  return [track,
    h("div", { class: "legend" }, part("l-provider", TW.response_legend, L.provider, L.provider_share), part("l-error", TW.failed_legend),
      part("l-wait", TW.retry_legend, L.wait, L.wait_share), part("l-local", TW.local_legend, L.local, L.local_share)),
    note(TW.dashed_note)];
}

function apiEntry(e) {
  if (e.type === "wait") return [TW.retry, [`انتظار قبل المحاولة ${e.after_attempt + 1}: مضبوط `, num(e.configured), "، مقاس ", num(e.measured)]];
  const sub = [`المحاولة ${e.attempt} من ${e.max_attempts}، `, num(e.duration)];
  if (e.code === "RETURNED") return [e.outcome === "recovered" ? TW.recovered : TW.ok, sub];
  return [e.failure.text, [...sub, e.outcome === "retrying" ? "، ستُعاد المحاولة تلقائيًا" : e.outcome === "exhausted" ? "، استُنفدت المحاولات" : e.outcome_text || ""]];
}
const planned = (e) => e.replanned ? "عدّل الوكيل خطته" : "وضع الوكيل خطة";

function simpleEntry(e) {
  const r = (x) => RES[x.code] || x.text;
  if (e.type === "provider" || e.type === "wait") return apiEntry(e);
  if (e.type === "plan") return [planned(e),
    [e.steps.map((s) => ACT[s.code] || (s.code === "private-step" ? "خطوة صاغها الوكيل (محجوبة)" : s.text)).join(" ← ")]];
  if (e.type === "guard") return [`أوقف فحص الأمان خطوة «${ACT[e.action] || e.action_text}»`, [`السبب: ${r(e)}، فأعاد الوكيل التخطيط`]];
  if (e.type === "local") return [`معالجة محلية: ${ACT[e.action] || e.action_text}`, [r(e), "، ", num(e.duration)]];
  // provider_unavailable: the server's wording names the actual cause (exhausted retries, a spending limit, another
  // model, or an error that is not retried).
  if (e.type === "terminal") return [e.status.code === "recommendation_presented" ? "عُرضت الطلبيات المقترحة"
    : e.status.text, ["إجمالي مدة التنفيذ ", num(e.elapsed)]];
  return null;
}

function engEntry(e) {
  const t = e.type;
  if (t === "provider") return [...apiEntry(e), [`${e.code}${e.label ? " / " + e.label : ""}`, e.failure.detail,
    e.model_version ? `الإصدار ${e.model_version}` : (e.model_id || ""),
    e.usage ? `التوكنز ${e.usage.input_tokens}/${e.usage.output_tokens}/${e.usage.thought_tokens}/${e.usage.total_tokens}` : "بلا استخدام مُبلّغ",
    `أحداث ${e.seq.join("، ")}`]];
  if (t === "wait") return [...apiEntry(e), ["انتظار مقصود، ليس طلبًا نشطًا", "المقاس يشمل إعادة التحقق المحلية"]];
  if (t === "plan") return [planned(e), [], [...e.steps.map((s, i) => `${i + 1}. ${s.text}`), e.reason && `السبب: ${e.reason}`]];
  if (t === "guard") return [`منع الحارس خطوة «${e.action_text}»`, [e.text, "، أعاد الوكيل التخطيط"], [e.code, num(e.duration)]];
  if (t === "local") return [`معالجة محلية: ${e.action_text}`, [e.text, "، ", num(e.duration)], [e.code]];
  if (t === "guard_allowed") return [`سمح الحارس بخطوة «${S.meta.tools[e.action] || e.action}»`, [num(e.duration)]];
  if (t === "revalidated") return ["إعادة تحقق من صلاحية البيانات", [e.code, "، ", num(e.duration)]];
  if (t === "finished") return ["حدث الإنهاء", [e.text], [e.code]];
  if (t === "terminal") return [e.status.text, ["إجمالي مدة التنفيذ ", num(e.elapsed)]];
  return ["", []];
}

function timelineList(c, eng) {
  const items = [];
  for (const e of c.timeline.entries) {
    if (e.engineering_only && !eng) continue;
    const got = e.title ? [e.title, [e.text], eng && e.chips] : eng ? engEntry(e) : simpleEntry(e);
    if (!got) continue;
    const [title, sub, chips] = got;
    let cls = e.type;
    if (e.type === "provider") cls = `provider ${e.code !== "RETURNED" ? "error" : ""} ${e.outcome === "recovered" ? "recovered" : ""}`;
    else if (e.type === "local" && e.warning) cls = "local warnline";
    else if (e.type === "terminal") cls = `final ${e.status.tone}`;
    else if (e.engineering_only) cls = "eng";
    items.push(h("li", { class: cls },
      h("span", { class: "dot", "aria-hidden": "true" }),
      h("div", { class: "t" }, h("span", { class: "title" }, title), h("span", { class: "when" }, "عند ", num(e.at))),
      sub && sub.length ? h("div", { class: "sub2" }, sub) : null,
      chips && chips.length ? h("div", { class: "chips" }, chips.filter(Boolean).map((x) => h("span", { class: "chip" }, x))) : null));
  }
  return h("ol", { class: "tl", "aria-label": "الخط الزمني لعمل الوكيل" }, items);
}

function agentWork(c, open) {
  if (!c.timeline) return box(note("لم يُسجَّل أي حدث للوكيل بعد."));
  const L = c.timeline.ledger;
  const last = c.timeline.entries.filter((e) => e.type === "provider").pop();
  const n = L.api_failures;
  const summary = last && last.outcome === "exhausted" ? `توقف بعد ${n} حالات فشل في الاتصال بالـ API`
    : n ? `تعافى من ${n} حالات فشل في الاتصال بالـ API` : "دون فشل في الاتصال بالـ API";
  return det("work", open, "sheet fold work",
    [h("span", { class: "s-t" }, "كيف عمل الوكيل على تجهيز الطلبية"), h("span", { class: "s-n" }, num(L.elapsed), ` · ${summary}`)],
    note("أحداث هذه المهمة كما سُجّلت لحظة حدوثها. التفاصيل التقنية في «سجل عمل الوكيل»."),
    h("div", { class: "strip" }, strip(L)), h("div", { class: "tl-wrap" }, timelineList(c, false)));
}

/* A. Home */
function priorities(dec, c) {
  const recorded = dec.priorities.map((p) => p.code);
  if (!S.prio) S.prio = recorded.slice();
  const text = Object.fromEntries(dec.priorities.map((p) => [p.code, wording(p.text)]));
  const move = (i, d) => { const p = S.prio; [p[i], p[i + d]] = [p[i + d], p[i]]; paint(); };
  const locked = !OPEN.includes(c.phase) || c.busy;
  const arrow = (p, i, d, label, off) => h("button", { type: "button", class: "icon", "data-k": `${p}:${d}`, "aria-label": `نقل «${text[p]}» ${label}`,
    disabled: off || locked || null, onclick: () => move(i, d) }, d < 0 ? "↑" : "↓");
  return h("section", { class: "sec prios", "aria-labelledby": "prio-h" },
    h("div", { class: "sec-h" }, h("h2", { id: "prio-h" }, "أولويات الشراء"), h("div", { class: "aside" }, "رتّب ما يهمك أكثر أولًا")),
    h("ol", { class: "prio-list" }, S.prio.map((p, i) => h("li", { "data-code": p },
      h("span", { class: "i" }, num(String(i + 1))), h("span", { class: "p" }, text[p]),
      h("span", { class: "mv" }, arrow(p, i, -1, "للأعلى", i === 0), arrow(p, i, 1, "للأسفل", i === S.prio.length - 1))))),
    S.prio.join() !== recorded.join() ? h("div", { class: "banner info", role: "status" }, h("div", {},
      h("p", {}, "غيّرت ترتيب الأولويات. الطلبيات أدناه ما زالت مرتبة حسب ترتيبك المؤكد: ", recorded.map((p) => text[p]).join(" ← "), "."),
      h("p", { class: "muted" }, "عند طلب تقييم جديد يعيد الوكيل الحساب المالي بهذا الترتيب، وتُلغى الطلبيات المعروضة وأي تأكيد لم يُرسل."),
      h("div", { class: "actions" },
        btn("طلب تقييم جديد بهذا الترتيب", () => act("/api/priorities", { order: S.prio }), "primary", locked, "apply"),
        btn("استعادة الترتيب المؤكد", () => { S.prio = recorded.slice(); paint(); }, "quiet")))) : null,
    note("قيود السلامة المالية الإلزامية، مثل الاحتياطي النقدي المطلوب، مطبقة دائمًا مهما كان الترتيب."));
}

/* Shared risk details for the cards, the order review and the confirmation. */
const kvs = (rows) => kv(...rows.map(([k, v]) => [k, typeof v === "string" ? num(v) : amt(v)]));
const med = (i, ...rows) => kv(["اسم الدواء", h("bdi", {}, i.medicine)], ...rows);
function riskBody(o, kind) {
  const R = o.risk, E = R.expiry;
  if (kind === "payment") return kvs(R.payment.rows.map(([k,v])=>[k,localCopy(v)]));
  if (kind === "shortage") return R.shortage.items.length ? [R.shortage.items.map((i) => med(i,
    ["الطلب في السيناريو المستورد", i.demand], ["الكمية المتوفرة بعد الشراء", i.available], ["الكمية المتوقع نقصها", i.shortage],
    ["الفترة التي يغطيها التوقع في السيناريو المستورد", period(S.st.task.decision.study_period)], ["الأيام المتوقع حدوث نقص فيها", names(i.days)])), note(R.shortage.note)] : null;
  return [E.items.map((i) => med(i, ["الكمية المتوقع انتهاء صلاحيتها قبل بيعها", i.units],
      ["تاريخ انتهاء الصلاحية", names(i.days)], ["الخسارة المالية المتوقعة بسبب انتهاء الصلاحية", amt(i.loss, "غير متاحة لكل دواء")])),
    kv(["إجمالي خسارة انتهاء الصلاحية", amt(E.loss)]),
    E.remaining.map((i) => med(i, ["الكمية المتبقية", i.units], ["آخر تاريخ استخدام", num(i.last_usable)], ["المدة المتبقية", i.left])),
    E.remaining_text ? note(wording(E.remaining_text)) : null];
}
const KINDS = ["payment", "shortage", "expiry"];
function category(o, kind, scope) {
  const data = o.risk[kind], shortage = kind === "shortage";
  const key = `risk-${scope}-${o.rank}-${kind}`;
  const brief = data.items.length
    ? [shortage ? "نقص متوقع" : "انتهاء صلاحية متوقع", " · ", num(String(data.items.length)), " صنف · ", data.quantities.join("، ")]
    : wording(data.text);
  function populate(el) {
    const body = el.lastElementChild;
    if (!el.open || body.childElementCount) return;
    body.append(h("div", {}, note("الترتيب حسب الكمية من الأكبر إلى الأصغر، ثم رمز الصنف."), riskBody(o, kind)));
  }
  const panel = det(key, false, "wd", [h("span", {class:"on"}, "عرض المزيد"), h("span", {class:"off"}, "عرض أقل")]);
  panel.addEventListener("toggle", () => populate(panel));
  populate(panel);
  return [badge(data.state === "none" ? "verified" : "warning", brief),
    data.incomplete && data.items.length ? note("التقييم غير مكتمل. الأعداد تخص النتائج المتاحة فقط.") : null,
    !shortage && data.state === "listed" ? note("خسارة الانتهاء المتوقعة ", amt(data.loss)) : null,
    data.items.length || !shortage ? panel : null];
}
const warns = (o, all) => {
  const items = all ? [...o.warnings, ...KINDS.filter((k) => !o.warnings.some((w) => w.kind === k))
    .map((k) => ({ kind: k, tone: o.risk[k].tone || "verified", text: o.risk[k].text }))] : o.warnings;
  return items.length ? h("ul", { class: "warns" }, items.map((w) => {
    if (w.kind !== "payment") return h("li", {"data-kind":w.kind}, category(o, w.kind, all ? "consent" : S.view));
    const body = riskBody(o, w.kind);
    return h("li", { "data-kind": w.kind }, badge(w.tone, wording(w.text)), body ? det(`w${o.rank}${w.kind}${all ? "c" : ""}`, false, "wd",
      [h("span", { class: "on" }, "عرض التفاصيل"), h("span", { class: "off" }, "إخفاء التفاصيل")], body) : null);
  })) : null;
};
const pair = (o, cls) => h("div", { class: `pair ${cls || ""}` },
  h("div", {}, h("div", { class: "k" }, "إجمالي تكلفة الطلبية"), h("div", { class: "v" }, amt(o.cost))),
  figure(h, amt, o.profit));

function purchaseEffect(o, brief = false) {
  if (!o.lines.length) return note("هذه نتيجة عدم الشراء في الفترة المحددة. لا توجد بنود للإرسال، ولا تحدد النتيجة وحدها مدة تأجيل آمنة.");
  const base = o.comparison?.[0];
  if (!base) return brief ? null : note(o.reference_floor
    ? "عدم الشراء يخالف الحد الأدنى الإلزامي لأحد الأهداف. لا يُعرض فرق مالي مع خيار غير مستوفٍ للشروط."
    : "لا تتوفر مقارنة مالية متحقّق منها مع عدم الشراء لجميع الحالات المطلوبة.");
  if (brief) return note("الأثر المتوقع مقارنة بعدم الشراء ", amt(base.effect));
  const result = base.direction === 0 ? "تتساوى المساهمتان في هذا السيناريو."
    : base.direction < 0 ? "المساهمة المالية المتوقعة أعلى عند عدم الشراء."
    : o.profit.value.startsWith("-") ? "تبقى المساهمة سالبة، لكن الشراء يقلّل العجز المتوقع."
    : "المساهمة المالية المتوقعة أعلى مع الشراء.";
  return h("div", { class:"risk", "data-kind":"reference" },
    h("h3", {}, "حالة الطلب الأساسية"),
    kv(["مساهمة السيناريو مع الشراء", amt(o.profit)],
       ["مساهمة السيناريو دون شراء", amt(base.reference)],
       ["الأثر المالي المتوقع للشراء مقارنة بعدم الشراء", amt(base.effect)]),
    note(result, " الفرق هو مساهمة الشراء ناقص مساهمة عدم الشراء، في الفترة نفسها وبالطلب والمخزون الابتدائي نفسيهما."),
    kv(["خسائر انتهاء الصلاحية دون شراء", amt(base.expiry)],
       ["خسائر انتهاء الصلاحية مع الشراء", amt(o.profit_breakdown.expiry_loss)],
       ["أدنى فائض فوق الاحتياطي دون شراء", amt(base.minimum_surplus)],
       ["أدنى فائض فوق الاحتياطي مع الشراء", amt(o.cash.minimum_surplus)]),
    note("الفرق تقديري ولا يضمن ربحًا فعليًا. لا يحسم وحده قرار الشراء أو مدة التأجيل. راجع التوفر والسيولة وأولوياتك."),
    o.comparison.slice(1).map(s => note("الأثر في حالة ", h("bdi", {}, s.scenario), " مقارنةً بعدم الشراء فيها ", amt(s.effect))));
}

function coverage(o, study) {
  const c = o.coverage;
  if (!c) return note("لا يتوفر حصر متحقق منه للأصناف التي تحتاج إلى شراء لتغطية الطلب.");
  const id = r => h("bdi", {}, r.name ? r.name + " · " + r.sku : r.sku);
  const state = {full:"كاملة", partial:"جزئية", uncovered:"لم ينخفض النقص"};
  const facts = c.facts.filter(r => r.reason !== "unknown");
  return h("div", {class:"risk", "data-kind":"coverage"},
    h("h3", {}, "تغطية النقص في فترة التحليل"), note(period(study)),
    note("نعدّ الأصناف التي يظهر لها نقص في الطلب اليومي المستورد عند عدم الشراء. الأعداد تخص أنواع الأدوية، ولا تقيس كميات المخزون المستهدف أو توقع المبيعات التاريخي."),
    c.required ? [
      kv(["أصناف تحتاج إلى تعويض النقص", num(String(c.required))],
         ["تغطية كاملة", num(String(c.full))], ["تغطية جزئية", num(String(c.partial))],
         ["دون تحسّن في النقص", num(String(c.uncovered))]),
      table(["الدواء", "وحدة القياس", "~النقص دون شراء", "~النقص مع الطلبية", "التغطية"],
        c.rows.map(r => h("tr", {}, td(id(r)), td(r.unit === "UNIT" ? "وحدة" : r.unit || "—"), td(num(String(r.missing)), "n"),
          td(num(String(r.remaining)), "n"), td(state[r.state]))))
    ] : note("لا يظهر نقص في الطلب اليومي دون شراء خلال الفترة. لا يكفي ذلك لتحديد مدة تأجيل آمنة."),
    facts.map(r => note(id(r), " · ", num(r.day), " · ", r.reason === "later"
      ? "أقرب وصول متاح في العروض بعد موعد أول نقص متوقع." : "لا يوجد عرض مقبول بكمية متاحة لهذا الصنف.")),
    c.facts.length ? note("ترتيب الأولويات يوجّه المفاضلة بين الطلبيات المستوفية للقيود. لا تحدد النتائج السبب الدقيق لكل نقص، ولا تثبت أن رفع الميزانية سيغطيه.") : null);
}

const demandBasis = "يعتمد حساب الطلبية والمخاطر على سيناريو الطلب المستورد. التوقع الإحصائي من المبيعات التاريخية استشاري فقط.";

function overview(dec) {
  const count = dec.orders.length;
  return h("section", {class:"sheet rank-view", "aria-label":"مقارنة الطلبيات"},
    h("div", {class:"sec-h"}, h("h2", {}, "مقارنة الطلبيات"), badge("neutral", [num(String(count)), " من ", num(String(dec.technical.requested_ranks))])),
    note("بحسب أولوياتك · ", dec.priorities.map(p => p.text).join("، ")),
    dec.fewer ? note(dec.fewer) : null,
    dec.orders.map((o,i) => {
      const c = o.coverage, r = o.risk;
      return h("div", {class:"rank-row"},
        h("div", {}, h("a", {class:"btn quiet", href:`#/order?rank=${o.rank}`}, i ? ["البديل ",num(String(i))] : "التوصية الأولى",
            o.lines.length ? null : " · عدم الشراء"),
          o.version ? badge("rec","الحالية") : null),
        h("div", {}, h("span", {}, "التكلفة"), amt(o.cost)),
        h("div", {}, h("span", {}, "مساهمة السيناريو"), amt(o.profit)),
        h("div", {}, h("span", {}, "أدنى فائض نقدي"), amt(o.cash.minimum_surplus)),
        h("div", {class:"rank-status"}, badge(o.rank_proven && !dec.technical.fallback ? "verified" : "neutral",
          o.rank_proven && !dec.technical.fallback ? "رتبة مثبتة" : "رتبة غير مثبتة"),
          o.blocking || r.payment.tone === "warning" ? badge(r.payment.tone, localCopy(wording(r.payment.text))) : null,
          c ? ["تغطية كاملة ",num(String(c.full)), " · جزئية ",num(String(c.partial)), " · دون تحسّن ",num(String(c.uncovered))] : "التغطية غير متاحة",
          " · أصناف النقص ", num(String(r.shortage.items.length)), " · الانتهاء ",num(String(r.expiry.items.length)),
          r.shortage.incomplete || r.expiry.incomplete ? badge("warning","التقييم غير مكتمل") : null));
    }));
}

function orderCard(o) {
  return h("article", { class: `card ${o.recommended ? "rec" : ""}`, "aria-labelledby": `o${o.rank}` },
    h("div", { class: "card-h" }, h("h3", { id: `o${o.rank}` }, o.lines.length ? ["الطلبية رقم ", num(String(o.rank))] : "عدم الشراء"),
      o.recommended ? badge("rec", o.version && o.version.label.startsWith("اختيارك") ? "اختيارك" : "المقترحة") : null),
    o.lines.length ? h("p", { class: "sup" }, "الموردون: ", names(o.suppliers)) : null, pair(o),
    purchaseEffect(o, true),
    h("p", { class: "reason" }, comparison(h, o.reason)), warns(o),
    h("a", { class: "btn" + (o.recommended ? " primary" : ""), href: `#/order?rank=${o.rank}` }, o.lines.length ? "عرض تفاصيل الطلبية" : "عرض تفاصيل عدم الشراء"));
}

function ask(title, text, ok, fn) {
  const dlg = document.getElementById("confirm");
  S.dlg = null;
  dlg.replaceChildren(h("div", { class: "dl" }, h("h2", { id: "confirm-title" }, title), h("p", {}, text)),
    h("div", { class: "dl actions" }, btn(ok, () => { dlg.close(); fn(); }, "primary"), btn("رجوع", () => dlg.close(), "quiet")));
  dlg.showModal();
}

let draft;
function budgetBody() {
  return { mode: draft.mode, amount: draft.mode === "manual" ? draft.amount : "", snapshot: draft.snapshot };
}
function budgetChanged() {
  const b = S.st.budget;
  return b && draft && draft.snapshot === b.snapshot &&
    (draft.mode !== b.mode || (draft.mode === "manual" && draft.amount !== b.limit.value.replaceAll(",", "")));
}
const ceiling = "الحد الأقصى للطلبية الحالية";
const source = "المصدر: الملف المالي المستورد";
function remaining(b, before) {
  return [before ? "المتبقي من ميزانية الشراء قبل الطلبية" : "المتبقي من ميزانية الشراء",
    [amt(b.period), note(source)]];
}
function applied() {
  const b = S.st.budget;
  return b ? kv(...(b.confirmed_at ? [["مصدر التحليل", ["سجلات أقدم أكّد الصيدلي صحتها في ", num(amman(b.confirmed_at))]]] : []),
    ["الوضع المطبّق", b.mode === "manual" ? "يدوي" : "متقدم"],
    [ceiling, [amt(b.limit), note(b.mode === "manual" ? "حسب إدخالك اليدوي" : source)]], remaining(b, true)) : null;
}
function budgetBox(c) {
  const b = S.st.budget, on = active(c);
  if (!b) return banner("warn", "بيانات ميزانية الشراء غير مكتملة. راجع السياسة والالتزامات.");
  const id = on ? c.id : "";
  if (!draft || draft.snapshot !== b.snapshot || draft.id !== id) {
    draft = { snapshot:b.snapshot, id, mode:on ? b.mode : "manual",
      amount:on && b.mode === "manual" ? b.limit.value.replaceAll(",", "") : "" };
  }
  const disabled = on && (c.busy || !OPEN.includes(c.phase));
  const radio = (mode, label) => h("label", {class:"choice"},
    h("input", {type:"radio", name:"budget", value:mode, checked:draft.mode === mode, disabled,
      onchange:() => { draft.mode = mode; paint(); }}), label);
  const kinds = {EXISTING_PAYABLE:"دفعة مستحقة", CONFIRMED_RECEIPT:"قبض مؤكد", RESERVE_SET:"تحديث الاحتياطي"};
  return h("section", {class:"sheet"}, sec("ميزانية الشراء", "بالدينار الأردني",
    h("div", {class:"actions"}, radio("manual","يدوي"), radio("advanced","متقدم")),
    on ? applied() : kv(remaining(b, false)),
    !on && b.confirmed_at ? note("يعتمد التحليل على سجلات أقدم أكّد الصيدلي صحتها في ", num(amman(b.confirmed_at))) : null,
    note("المبلغ المتبقي المسموح بإنفاقه على المشتريات خلال الفترة المالية الحالية."),
    draft.mode === "manual" ? [
      h("label", {class:"composer"}, ceiling, h("input", {type:"text", dir:"ltr", inputmode:"decimal",
        value:draft.amount, disabled, "aria-describedby":"ceiling-help", "data-k":"ceiling", placeholder:"أدخل المبلغ بالدينار الأردني",
        oninput:e => { draft.amount = e.target.value; }})),
      h("div", {id:"ceiling-help"},
        det("budget-help", false, "wd", "لماذا لا يمكنني تجاوز ميزانية الشراء؟",
          "لا يمكنك تجاوز ميزانية الشراء المعتمدة في الملف المالي المستورد. لزيادة الحد، يجب تحديث الميزانية في ملف Excel المعتمد وإعادة استيراده، مع مراعاة السيولة والالتزامات المالية."),
        note("تحدّد هذا المبلغ يدويًا لطلبية واحدة ضمن الميزانية المتبقية. تظل قيود السيولة والاحتياطي والالتزامات سارية."),
        note("أدخل ", num("30"), " لثلاثين دينارًا (", num("30.000"), " د.أ) أو ", num("30000"),
          " لثلاثين ألف دينار (", num("30,000.000"), " د.أ). كل دينار يساوي ألف فلس."))
    ] : [
      note("يُفحص ما يمكن دفعه في كل موعد ضمن الميزانية المتبقية. لا يحدّد الرصيد الافتتاحي وحده قدرة الشراء."),
      h("h3", {}, "الأرصدة والحركات المالية"), note(source),
      kv(["الرصيد الافتتاحي", amt(b.opening)], ["الاحتياطي المالي", amt(b.reserve)]),
      b.movements.map(m => h("p", {}, kinds[m.kind], " · ", amt(m.amount), " · ", num(amman(m.at)),
        m.included === true ? " · محسوبة في الرصيد الافتتاحي" :
          m.included === false ? " · غير محسوبة في الرصيد الافتتاحي" : "")),
      det("finance-help", false, "wd", "ماذا تعني الأرصدة والحركات المالية؟",
        kv(["الرصيد الافتتاحي", "السيولة المتوفرة عند بداية الفترة المالية المحددة في البيان المالي المستورد."],
          ["الاحتياطي المالي", "مبلغ يجب الحفاظ عليه وفق السياسة المالية للصيدلية."],
          ["قبض مؤكد", "مبلغ مؤكد دخوله إلى الصيدلية في الموعد المحدد وفق البيانات المالية."],
          ["دفعة مستحقة", "التزام مالي على الصيدلية يجب دفعه في الموعد المحدد وفق البيانات المالية."]))],
    !b.complete ? banner("warn", "يلزم تأكيد اكتمال الالتزامات قبل الحساب.") : null,
    on && !disabled ? [btn("تطبيق الميزانية وإعادة التقييم", () => act("/api/task", budgetBody()), "", false, "apply-budget"),
      note("التعديل يحتاج إلى تطبيق. يسقط الاعتماد السابق عند تغيير الوضع أو السقف.")] : null));
}

function conversation(c) {
  const st = S.st, on = active(c);
  return h("section", { class: "sheet" }, sec("خانة تجهيز الطلبية", null,
    c ? h("div", { class: "brief" },
      h("div", { class: "msg" }, h("div", { class: "who" }, "أنت"), h("p", {}, c.goal)),
      h("div", { class: "msg" }, h("div", { class: "who" }, "روبوكرافت"), h("p", {}, c.reply))) : null,
    on ? h("div", { class: "actions" },
      c.can_resume ? btn("متابعة المهمة", () => act("/api/resume", {}), "primary", false, "resume") : null,
      c.can_reconcile ? btn("مطابقة حالة الإرسال", () => act("/api/reconcile", {}), "", false, "rec") : null,
      c.can_cancel ? btn("إلغاء المهمة", () => ask("إلغاء المهمة", "تُلغى المهمة وأي تأكيد لم يُرسل. لا يمكن التراجع عن الإلغاء.", "إلغاء المهمة", () => act("/api/cancel", {})), "quiet", false, "cancel") : null)
      : h("form", { class: "composer", onsubmit: (e) => { e.preventDefault(); if (S.goal.trim()) { if (S.st.budget) act("/api/task", { goal: S.goal, ...budgetBody(), task: undefined }); } } },
        h("input", { type: "text", "data-k": "goal", value: S.goal, maxlength: 2048, "aria-label": "هدف مهمة الشراء", placeholder: "اكتب هدف مهمة الشراء", oninput: (e) => { S.goal = e.target.value; } }),
        h("button", { type: "submit", class: "btn primary", disabled: S.busy || null }, "بدء المهمة")),
    note(on ? "مهمة شراء واحدة نشطة في كل مرة. لا تُعد الرسائل موافقة؛ التأكيد من «مراجعة الطلبية» فقط." : st.session.privacy)));
}

function objectiveAnswer(c) {
  const q = c.objective_question;
  return h("section", { class: "sheet clarify" }, h("div", { class: "sec" },
    h("h2", { id: "scope-question" }, q.text),
    h("form", { class: "composer", onsubmit: (e) => {
      e.preventDefault();
      const answer = S.answer[q.id]?.trim();
      if (answer) act("/api/clarify", { task: c.id, question: q.id, answer });
    } },
    h("input", { type: "text", dir: "auto", "aria-labelledby": "scope-question", "data-k": q.id,
      value: S.answer[q.id] || "", maxlength: 512, required: true, oninput: (e) => { S.answer[q.id] = e.target.value; } }),
    h("button", { type: "submit", class: "btn primary", disabled: S.busy || c.busy || null }, "متابعة المهمة")),
    note("إجابتك توضح الهدف فقط. لا تغيّر الشروط المالية ولا تعتمد طلبية.")));
}

function clarification(c) {
  const O = c.opening_cash;
  return h("section", { class: "sheet clarify", "aria-labelledby": "cl-h" }, h("div", { class: "sec" },
    h("div", { class: "sec-h" }, h("h2", { id: "cl-h" }, "سؤال قبل حساب الوضع المالي"), badge("warning", "مطلوب منك")),
    note(source),
    O.movements.filter((m) => m.state === "unknown").map((m) => {
      const pick = S.answer[m.event];
      return [h("fieldset", {}, h("legend", {}, localCopy(m.question)),
      h("div", { class: "choice" }, m.options.map(([key, text]) => h("label", {},
        h("input", { type: "radio", name: `o-${m.event}`, value: key, "data-k": `${m.event}:${key}`, checked: pick === key || null,
          onchange: () => { S.answer[m.event] = key; paint(); } }), h("span", {}, text))))),
      !pick || pick === "unsure" ? banner("warn result", O[pick || "blocked"])
          : h("div", { class: "actions" }, btn("إرسال الإجابة إلى الوكيل", () => act("/api/clarify", { event: m.event, choice: pick }), "primary", false, "answer"))];
    }),
    note(O.note)));
}

function budgetStudy(c) {
  const s = c.budget_study;
  if (!s || c.phase !== "pending" || ["declined", "kept"].includes(s.state)) return null;
  const panel = (...kids) => h("section", {class:"sheet", "data-k":"study"}, sec("تحليل ميزانية بديلة", "اختياري", kids));
  const choose = (study) => {
    if (budgetChanged()) { S.note = ["warn", "طبّق تعديل الميزانية أولًا أو أعد القيمة الحالية."]; paint(); return; }
    act("/api/task", {order:ver(S.st), study, ref:s.ref});
  };
  if (S.studying || c.busy) return panel(banner("info", "جارٍ التحقق. تبقى الطلبية الأصلية دون تغيير."));
  if (["failed", "consented"].includes(s.state))
    return panel(note("لم تكتمل المقارنة. تبقى النتيجة الأصلية متاحة للمراجعة، ولن يتكرر الحساب تلقائيًا."));
  if (s.state === "offer") return panel(
    h("p", {}, "هل ترغب في فحص فرصة لتحسين النتيجة المالية ضمن حدود السيولة والميزانية المعتمدة؟"),
    note("سنختبر مرة واحدة سقف الملف المالي ", amt(S.st.budget.period),
      ". لا يعني ذلك إمكان إنفاقه بالكامل. لن تتغيّر ميزانيتك ولن تُعتمد أو تُرسل أي طلبية بهذا التحليل."),
    h("div", {class:"actions"},
      btn("نعم، حلّل ميزانية بديلة", () => choose("analyze"), "primary", false, "study-yes"),
      btn("لا، استمر بميزانيتي الحالية", () => choose("decline"), "", false, "study-no")));
  const a = s.original, b = s.alternative;
  const row = (label, field, show = amt) => h("tr", {}, td(label), td(show(a[field]), "n"), td(show(b[field]), "n"));
  const signed = m => amt({...m, value:/^[1-9]|^0\.[0-9]*[1-9]/.test(m.value) ? "+" + m.value : m.value});
  const finding = s.direction > 0 ? (s.loss ? "تقلّصت الخسارة المتوقعة وبقيت المساهمة سالبة."
    : "تحسّنت المساهمة المالية المتوقعة.") : s.direction < 0 ? "انخفضت المساهمة المالية المتوقعة مع البديل."
    : "لم تتحسن المساهمة المالية المتوقعة. القيمتان متساويتان.";
  return panel(h("p", {"data-k":"finding"}, finding),
    kv(["فرق المساهمة المتوقعة", signed(s.effect)], ["فرق تكلفة الطلبية", signed(s.cost_change)]),
    note("الفرق هو قيمة البديل ناقص الأصل. نقارن أول طلبية في كل تحليل لنفس الفترة والمخزون والعروض والطلب وترتيب الأولويات."),
    table(["المؤشر", "~الأصل", "~البديل"], [
      row("السقف المحلّل", "ceiling"), row("تكلفة الطلبية", "cost"),
      row("المساهمة المالية المتوقعة للسيناريو", "contribution"),
      a.coverage && b.coverage ? row("تغطية الأصناف كاملة / جزئية / دون انخفاض النقص", "coverage", v => num(v.join(" / "))) : null,
      row("أصناف بها نقص", "shortages", num), row("أصناف تنتهي منها وحدات", "expiring", num),
      row("خسائر انتهاء الصلاحية", "expiry"), row("أعلى احتياطي مطلوب", "reserve"),
      row("أدنى فائض فوق الاحتياطي", "surplus"),
      row("ثبوت المرتبة الأولى ضمن السقف", "proven", v => v ? "مثبتة" : "غير مثبتة")]),
    note("حالات المخاطر المفحوصة لكل طلبية ", num(s.scenarios), ". السقف حدّ للبحث، والتكلفة التزام مقترح. لا ضمان لربح فعلي أو لأفضل ميزانية."),
    s.lower_surplus ? note("يقلّ أدنى فائض فوق الاحتياطي مع البديل.") : null,
    s.higher_expiry ? note("تزداد خسائر انتهاء الصلاحية مع البديل.") : null,
    s.worse_shortage ? note("يزداد نقص صنف واحد على الأقل في أحد الأيام مع البديل.") : null,
    note("ما زالت النتيجة الأصلية مطبّقة. راجع التوفر والسيولة وفق أولوياتك. اختيار البديل يغيّر السقف ويُنشئ نسخة للمراجعة دون اعتماد أو إرسال."),
    h("div", {class:"actions"},
      btn("الاحتفاظ بالنتيجة الأصلية", () => choose("keep"), "", false, "study-keep"),
      btn("تطبيق السقف البديل ومراجعة النتيجة", () => choose("apply"), "", false, "study-apply")));
}

function home(c) {
  const dec = active(c) ? c.decision : null;
  if (!dec) {
    const body = !active(c) ? null : c.objective_question ? objectiveAnswer(c)
      : c.opening_cash.needs_clarification && c.status.code === "waiting_for_human" ? clarification(c)
      : c.busy || c.status.code === "ready" ? box(banner("info", "الوكيل يعمل الآن على طلبك. تظهر الخطوات أدناه لحظة تسجيلها."))
        : c.waiting ? box(banner("warn", c.waiting.text))
          : box(h("div", { class: "outcome", role: "status" }, h("h2", {}, "توقفت المهمة بأمان دون طلبية مقترحة"),
            h("ul", {}, c.stop_facts.map((f) => h("li", {}, f))), note(c.can_resume ? "بياناتك وسجل العمل محفوظة. يمكنك متابعة المهمة من حيث توقفت أو إلغاؤها." : "بياناتك وسجل العمل محفوظة.")));
    return h("div", {}, pageHead("الرئيسية"),
      h("div", { class: "ws" }, h("div", { class: "stack" }, budgetBox(c), body, c ? agentWork(c, true) : null), h("div", { class: "side" }, conversation(c))));
  }
  return h("div", {}, pageHead("الرئيسية", ["فترة التحليل والتوقع: ", period(dec.study_period)]),
    h("div", { class: "ws" },
      h("div", { class: "stack" },
        overview(dec), budgetBox(c), h("div", { class: "sheet" }, priorities(dec, c)),
        h("section", { class: "orders", "aria-labelledby": "orders-h" },
          h("div", { class: "sec-h" }, h("h2", { id: "orders-h" }, dec.heading.title), h("div", { class: "aside" }, dec.heading.note)),
          note(demandBasis),
          h("div", { class: "cards" }, dec.orders.map(orderCard)),
          note(meaning)), budgetStudy(c)),
      h("div", { class: "side" }, conversation(c), agentWork(c, false))));
}

/* B. Order review */
const fold = (title, id, ...body) => det(id, false, "fold", h("span", { class: "s-t" }, title), body);

function order(c) {
  const dec = active(c) ? c.decision : null;
  const back = h("a", { class: "btn quiet", href: "#/home" }, "العودة إلى الرئيسية");
  if (!dec) return h("div", {}, pageHead("مراجعة الطلبية", null, back), box(h("p", {}, "لا توجد طلبية جاهزة للمراجعة الآن."), active(c) ? note(c.reply) : null));
  const o = dec.orders.find((x) => x.rank === S.rank) || dec.orders.find((x) => x.version) || dec.orders[0];
  const C = o.cash, R = o.risk;
  const summary = box(
    h("div", { class: "sec-h" }, h("h2", {}, o.lines.length ? ["الطلبية رقم ", num(String(o.rank))] : "عدم الشراء"), o.recommended ? badge("rec", "المقترحة") : badge("neutral", "بديل")),
    pair(o, "big"),
    note(demandBasis),
    kv(...(o.lines.length ? [["الموردون", names(o.suppliers)]] : []), ["سبب الاختيار", comparison(h, o.reason)],
      ["حالة التحقق", o.version ? badge("verified", o.version.label) : badge("neutral", "بديل لم تُعدّ له نسخة متحقق منها بعد")], ["فترة التحليل والتوقع", period(dec.study_period)]),
    note(o.rank_proven && !dec.technical.fallback ? "ثبت هذا الترتيب وفق الأولويات المعتمدة." : "لم يُثبت أن هذا الترتيب هو الأفضل حسابيًا.",
      " يظل فحص الميزانية والسيولة والاحتياطي والالتزامات إلزاميًا مهما كان ترتيب الأولويات."),
    o.warnings.length ? h("div", { class: "result" }, h("h3", {}, "تنبيهات مهمة"), warns(o)) : null);
  const medicines = !o.lines.length ? null : h("section", { class: "sheet" }, sec("الأدوية المطلوبة", null,
    table(["اسم الدواء", "المورد", "عدد العبوات المطلوبة", "محتوى العبوة", "~سعر العبوة", "~إجمالي التكلفة"], o.lines.map((l) => h("tr", {},
      td([l.medicine ? h("bdi", {}, l.medicine) : h("span", { class: "faint" }, "الاسم غير متاح"),
        h("div", { class: "muted" }, "الصنف ", h("bdi", {}, l.sku), " · العرض ", h("bdi", {}, l.offer))]), td(l.supplier), td(l.packs_text),
      td([l.pack_content, h("div", { class: "faint" }, "الكمية الإجمالية ", l.total_units)]),
      td(amt(l.pack_price), "n"), td(amt(l.line_total, "غير متاح لكل سطر"), "n")))),
    note(o.pack_note),
    sums("totals", [["قيمة الأدوية", o.totals.goods], ["الضريبة", o.totals.tax], ["رسوم الموردين", o.totals.fees], ["إجمالي تكلفة الطلبية", o.totals.total]])));
  const liquidity = [kv(["الرصيد في بداية فترة التحليل والتوقع", amt(C.start_balance)], ["دفعات هذه الطلبية", amt(C.order_payments)],
      ["الاحتياطي النقدي المطلوب", C.reserve_constant ? amt(C.reserve) : ["حتى ", amt(C.reserve), " حسب التاريخ"]],
      ["الرصيد المتوقع في نهاية الفترة", amt(C.ending_balance)], ["أدنى رصيد متوقع", amt(C.minimum_balance)],
      ["أدنى فائض فوق الاحتياطي", amt(C.minimum_surplus)], ["قدرة الصيدلية على الدفع", badge(R.payment.tone, localCopy(wording(R.payment.text)))]),
    table(["التاريخ", "~دفعات هذه الطلبية", "~دفعات أخرى مستحقة", "~مقبوضات", "~الرصيد المتوقع", "~الفائض فوق الاحتياطي"],
      C.rows.map((r) => h("tr", {}, td(num(amman(r.at))), [r.order_payments, r.existing_payables, r.receipts, r.balance, r.surplus].map((v) => td(amt(v), "n")))), "tw result"),
    note(dec.opening_cash.text)];
  const details = h("section", { class: "sheet folds" },
    fold("كيف حُسبت المساهمة المالية للسيناريو؟", "f-profit", breakdown(h, amt, o)),
    o.lines.length ? fold("ماذا لو لم نشترِ؟", "f-reference", purchaseEffect(o)) : null,
    !o.lines.length ? null : fold("المبالغ المطلوبة ومواعيد الدفع", "f-pay",
      table(["المورد", "موعد الدفع", "~المبلغ"], o.payments.map((p) => h("tr", {}, td(p.supplier), td(num(amman(p.due))), td(amt(p.amount), "n")))),
      kv(["إجمالي تكلفة الطلبية", amt(o.cost)], ["المطلوب دفعه فورًا عند بداية الفترة", amt(o.due_now)]),
      note("تكلفة الطلبية تُدفع حسب المواعيد أعلاه، وقد يختلف المطلوب فورًا عن الإجمالي.")),
    fold(o.lines.length ? "الوضع المالي بعد الشراء" : "الوضع المالي دون شراء", "f-cash", liquidity),
    fold("المخاطر المحتملة", "f-risk", coverage(o, dec.study_period),
      [["shortage", "النقص المتوقع في الأدوية"], ["expiry", "مخاطر انتهاء الصلاحية"], ["payment", "قدرة الصيدلية على الدفع"]].map(([k, t]) =>
        h("div", { class: "risk", "data-kind": k }, h("h3", {}, t), k === "payment"
          ? [badge(R[k].tone, localCopy(wording(R[k].text))), riskBody(o, k)] : category(o, k, "detail"))),
      h("ul", { class: "note" }, dec.risk_notes.map((x) => h("li", {}, wording(x))))));
  return h("div", {}, pageHead("مراجعة الطلبية", null, back),
    h("div", { class: "or" }, h("div", { class: "stack" }, summary, medicines, details,
      o.index === 0 && o.version ? budgetStudy(c) : null), h("div", { class: "side" }, decisionPanel(c, dec, o))));
}

function decisionPanel(c, dec, o) {
  const pending = c.phase === "pending" && !c.busy;
  const why = budgetChanged() ? "طبّق تعديل الميزانية أولًا من الرئيسية." : c.opening_cash.needs_clarification ? "لا يمكن التأكيد قبل الإجابة عن سؤال الرصيد."
    : o.blocking ? `لا يمكن التأكيد: ${localCopy(wording(o.risk.payment.text))}` : null;
  const home = h("a", { class: "btn", href: "#/home" }, "العودة إلى الطلبيات المقترحة");
  const body = !o.lines.length ? [applied(), purchaseEffect(o), home] : o.version ? [applied(),
    kv(["النسخة", code(o.version.ref)], ["الحالة", c.approval.state === "none" ? "لم تُؤكَّد بعد" : c.approval.text], ["حالة إرسال الطلبية", c.dispatch.text]),
    why ? banner("warn result", why) : null,
    h("div", { class: "actions col" },
      pending ? btn("تأكيد الطلبية وإرسالها", () => openConfirm(o), "primary", !!why, "confirm") : null,
      c.can_reconcile ? btn("مطابقة حالة الإرسال", () => act("/api/reconcile", {}), "", false, "rec2") : null, home)]
    : [h("p", {}, "هذه طلبية بديلة من التقييم نفسه. عند اختيارها يتحقق التطبيق منها من جديد ويعدّ نسخة جديدة، ثم يمكنك تأكيدها."),
      h("div", { class: "actions col" },
        btn("اختيار هذه الطلبية", () => act("/api/select", { order: ver(S.st), index: o.index }), "primary", !pending, "select"), home)];
  return h("section", { class: "sheet decide" }, sec("قرارك", null, body,
    note("لا يؤكد الوكيل أي طلبية نيابة عنك، ولا تُعد الرسائل موافقة.", S.st.session.send_note)));
}

function openConfirm(o) {
  const dlg = document.getElementById("confirm"), st = S.st;
  const send = btn("تأكيد الطلبية وإرسالها", () => { dlg.close(); act("/api/confirm", { order: o.version.id, recipient: st.session.recipient, intent: true }); }, "primary", true, "send");
  S.dlg = o.version.id;
  dlg.replaceChildren(
    h("div", { class: "dl" }, h("div", { class: "sec-h" }, h("h2", { id: "confirm-title" }, "تأكيد الطلبية وإرسالها"),
      badge("neutral", st.session.send_note ? "إرسال محاكاة" : "إرسال فعلي"))),
    h("div", { class: "dl confirm-details", tabindex: "0", autofocus: true, role: "region", "aria-label": "تفاصيل الطلبية والتنبيهات" },
      applied(), kv(["النسخة", code(o.version.ref)], ["التحقق", badge("verified", o.version.label)],
        ["الموردون", names(o.suppliers)], ["المستلم المعتمد", h("bdi", {}, st.session.recipient)], ["إجمالي تكلفة الطلبية", amt(o.cost)]),
      h("h3", { class: "result" }, "الدفعات المطلوبة"),
      h("ul", { class: "plain" }, o.payments.map((p) => h("li", {}, `المورد ${p.supplier}: `, amt(p.amount), " في ", num(amman(p.due))))),
      h("h3", { class: "result" }, "التنبيهات والمخاطر"), warns(o, true),
      h("div", { class: "choice result" }, h("label", {}, h("input", { type: "checkbox", "data-k": "consent", onchange: (e) => { send.disabled = !e.target.checked; } }),
        h("span", {}, "راجعتُ هذه النسخة وأوافق على إرسالها إلى المستلم المعتمد."))),
      note("موافقتك تخص هذه النسخة وهذا المستلم. يتحقق التطبيق من بقاء العروض والميزانية صالحة قبل الإرسال التلقائي ويمنع التكرار.", st.session.send_note)),
    h("div", { class: "dl actions" }, send, btn("رجوع", () => dlg.close(), "quiet")));
  dlg.showModal();
}

/* C. Previous orders: this application's saved records only */
function history() {
  const st = S.st;
  return h("div", {}, pageHead("الطلبيات السابقة", "سجلات هذا التطبيق المحفوظة. التجارب السابقة المسجلة محفوظة منفصلة في أدلة المراجعة."),
    st.history.length ? h("div", { class: "sheet" }, table(["التاريخ", "المهمة", "~القيمة", "التأكيد", "الإرسال", "!المصدر"], st.history.map((r) => h("tr", {},
      td(num(localCopy(r.date))),
      td([h("div", {}, r.goal), h("div", { class: "faint" }, r.version ? ["النسخة ", code(r.version)] : "لا توجد نسخة"), badge(r.status.tone, r.status.text)]),
      td(amt(r.cost, "لم تُنشأ طلبية"), "n"),
      td(badge(r.approved ? "verified" : "neutral", r.approved ? "أكّدها الصيدلي" : "لم تُؤكَّد")),
      td(badge(r.dispatch.state === "none" ? "neutral" : "warning", r.dispatch.short)), td(st.session.label, "hide-s")))))
      : box(h("p", {}, "لا توجد مهام محفوظة بعد.")));
}

/* D. Agent work log (engineering) */
function audit(c) {
  if (!c || !c.timeline) return h("div", {}, pageHead("سجل عمل الوكيل"), box(h("p", {}, "لا توجد أحداث مسجلة بعد.")));
  const L = c.timeline.ledger, T = active(c) && c.decision ? c.decision.technical : null;
  const metric = (m) => h("div", { class: "fig" }, h("div", { class: "k" }, m.k), h("div", { class: "v" }, num(m.v), m.share ? [" · ", num(m.share)] : null), m.q ? h("div", { class: "q" }, m.q) : null);
  const opt = (v, f) => v ? f(v) : "";
  const rows = c.events.map((e) => h("tr", { class: `k-${e.kind} ${e.kind === "model_call" && e.code !== "RETURNED" ? "err" : ""}` },
    td(num(String(e.seq)), "n"), td(num(localCopy(e.offset)), "n"), td(h("span", { class: "kind" }, e.kind)), td(opt(e.action, code)),
    td(opt(e.code, code)), td(opt(e.label, code)), td(opt(e.duration, num), "n"), td(opt(e.model_version, code), "hide-s"),
    td(e.usage ? num(`${e.usage.total_tokens}`) : "", "n hide-s"), td(e.plan.map((s, i) => `${i + 1}. ${s}`).join("، "), "plan hide-s")));
  return h("div", {}, pageHead("سجل عمل الوكيل", ["المستوى الهندسي للمهمة ", code(c.id.slice(0, 12)), " · النموذج ", code(c.model)]),
    h("div", { class: "metrics" }, c.audit.map(metric)),
    h("div", { class: "stack" },
      h("section", { class: "sheet" }, sec("توزيع الزمن", "قيم مقاسة من أحداث السجل", h("div", { class: "strip" }, strip(L)))),
      h("section", { class: "sheet" }, sec("إعدادات الاتصال المضبوطة", "ليست قيمًا مقاسة", kv(...c.config))),
      T ? h("section", { class: "sheet" }, sec("التفاصيل التقنية للقرار", null, kv(
        ["طريقة البحث", `${T.method}${T.fallback ? "، مع بديل احتياطي" : "، بلا بديل احتياطي"}`],
        ["مراتب مُثبتة", num(`${T.proven_ranks}/${T.requested_ranks}`)], ["سلال مُقيّمة", num(String(T.evaluated))],
        ["الأولويات (معرّفات)", code(T.priority_codes.join(" > "))], ["السياسة", code(T.policy)],
        ["سيناريو الطلب", code(T.scenario)], ["نوع التقييم", code(`${T.assessment} / ${T.assessment_status}`)],
        ["مراجعة اللقطة", num(String(T.revision))], ["صفوف أدلة", num(String(T.evidence_rows))],
        ["مرجع النسخة", code(T.order_ref)], ["مرجع التقييم", code(T.run_ref)], ["مرجع المخاطر", code(T.risk_ref)]))) : null,
      h("section", { class: "sheet" }, sec("سجل الأحداث الكامل", `${c.events.length} حدثًا`,
        table(["~#", "~الإزاحة", "الحدث", "الأداة", "الرمز", "التشخيص", "~المدة", "!إصدار النموذج", "~!التوكنز", "!الخطة"], rows, "tw", "ev"))),
      h("section", { class: "sheet" }, sec("الخط الزمني الهندسي", "المصدر نفسه للعرض المبسط", h("div", { class: "tl-wrap" }, timelineList(c, true))))));
}

/* Boot */
// Only a toggle away from the default is a choice to keep (creating an open element also fires "toggle").
document.getElementById("main").addEventListener("toggle", ({ target: d }) => { const k = d.dataset.k; if (k) d.open === !!d.dataset.d ? delete S.open[k] : S.open[k] = d.open; }, true);
addEventListener("hashchange", route);
api("/api/state")
  .then((d) => { ({ task: TASK, actions: ACT, results: RES, timeline: TW } = d.meta.wording); route(); apply(d); stream(); })
  .catch((e) => e.status === 403 ? fail() : document.getElementById("main").replaceChildren(banner("bad", "تعذر الاتصال بالتطبيق المحلي. شغّل الخادم ثم أعد تحميل الصفحة.")));
