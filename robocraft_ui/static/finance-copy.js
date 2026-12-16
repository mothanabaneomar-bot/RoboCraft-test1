// View only. Keep the original model, archived previews and user-entered text intact.
export const contribution = "المساهمة المالية المتوقعة للسيناريو";
export const meaning = "تعكس المساهمة المبيعات المتوقعة من المخزون الحالي والطلبية الجديدة بعد احتساب التكاليف والرسوم وخسائر انتهاء الصلاحية. وهي لا تمثّل صافي الربح المحاسبي للصيدلية.";
const negative = "المساهمة المتوقعة سالبة للسيناريو كاملًا. هذا لا يعني أن الطلبية وحدها سبّبت الخسارة.";

export function wording(text) {
  return text.replaceAll("فترة الدراسة", "فترة التحليل والتوقع")
    .replaceAll("ربح متوقع أعلى من الطلبية التالية", "مساهمة مالية متوقعة أعلى من السيناريو التالي")
    .replaceAll("الربح المتوقع نفسه", "المساهمة المالية المتوقعة نفسها")
    .replaceAll("زيادة الأرباح", "زيادة المساهمة المالية للسيناريو");
}

// Keep the sign on the left of each amount in RTL comparisons.
export function comparison(h, text) {
  return wording(text).split(/(-?[\d,]+\.\d{3,})/).map((part, i) =>
    i % 2 ? h("bdi", {class: part.startsWith("-") ? "num amt negative" : "num"}, part) : part);
}

export function figure(h, amt, m) {
  return h("div", {}, h("div", { class: "k" }, contribution), h("div", { class: "v" }, amt(m)),
    m?.value.startsWith("-") && h("p", { class: "note" }, negative));
}

// Subtract the two exact displayed JOD amounts on a common decimal scale.
// Skip this optional line when either input is missing or not canonical.
export function gross(revenue, sold) {
  const parse = m => m?.unit === "د.أ" && /^-?\d{1,3}(,\d{3})*\.\d{3,}$/.test(m.value)
    ? m.value.replaceAll(",", "").split(".") : null;
  const a = parse(revenue), b = parse(sold);
  if (!a || !b) return null;
  const places = Math.max(a[1].length, b[1].length);
  const exact = ([n, f]) => BigInt(n + f.padEnd(places, "0"));
  const diff = exact(a) - exact(b);
  const digits = (diff < 0n ? -diff : diff).toString().padStart(places + 1, "0");
  const whole = digits.slice(0, -places).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return { value: (diff < 0n ? "-" : "") + whole + "." + digits.slice(-places), unit: revenue.unit };
}

function arithmetic(h, o) {
  const before = o.before_expiry;
  if (!before) return null;
  const negativeResult = o.profit.value.startsWith("-");
  const zero = m => /^0\.0+$/.test(m.value);
  const amount = m => h("bdi", {class:"num"}, m.value + " " + m.unit);
  const expiry = o.profit_breakdown.expiry_loss;
  const text = negativeResult
    ? before.value.startsWith("-")
      ? (zero(expiry) ? "كان العجز قائمًا دون خسائر انتهاء صلاحية." : "كان العجز قائمًا قبل خسائر انتهاء الصلاحية وزاد بمقدارها.")
      : "تجاوزت خسائر انتهاء الصلاحية المبلغ المتبقي، فأصبحت المساهمة سالبة."
    : zero(o.profit) ? "تعادلت الإيرادات والتكاليف المحتسبة في السيناريو." : "بقيت المساهمة موجبة بعد احتساب خسائر انتهاء الصلاحية.";
  return h("p", {class:"note", "data-kind":"arithmetic"},
    "بعد تكلفة المبيعات ومصاريف البيع والرسوم، وقبل خسائر انتهاء الصلاحية، كانت الحصيلة ",
    amount(before), ". ", text, negativeResult ? " لا يثبت هذا الحساب أن السبب هو حدّ الميزانية." : "");
}

export function breakdown(h, amt, o) {
  const p = o.profit_breakdown, subtotal = gross(p.revenue, p.sold_cost);
  const row = (label, m, cls) => [h("dt", {class:cls}, label), h("dd", {class:cls}, amt(m))];
  const note = (...kids) => h("p", {class:"note"}, kids);
  return [
    o.lines?.length === 0 ? note("لا توجد مشتريات جديدة في هذه الحالة.") : note("إجمالي تكلفة الطلبية المقترحة ", amt(o.cost), ". لا تُخصم هذه التكلفة مرة أخرى من المساهمة."),
    h("dl", {class:"kv calc"},
      row("إيرادات المبيعات المتوقعة", p.revenue),
      row("ناقص تكلفة الأدوية المتوقع بيعها", p.sold_cost),
      subtotal && row("إجمالي ربح المبيعات", subtotal, "sum"),
      row("ناقص تكاليف البيع المتغيرة", p.variable),
      row("ناقص رسوم الطلبية", p.order_fees),
      row("ناقص خسائر انتهاء الصلاحية", p.expiry_loss),
      row(contribution, p.profit, "sum")),
    arithmetic(h, o),
    p.profit?.value.startsWith("-") && note(negative),
    o.lines?.length === 0 ? note("تشمل المساهمة حركة المخزون القائم والوارد المؤكد وفق بيانات السيناريو.") : note("تشمل تكلفة الأدوية المتوقع بيعها ما يُتوقع بيعه من المخزون الحالي ومن الطلبية الجديدة بحسب السيناريو. لا تشمل المساهمة الإيجار والرواتب والمصاريف الثابتة.")
  ];
}
