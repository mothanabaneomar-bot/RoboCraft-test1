const m = location.hash.match(/token=([\w-]+)/);
if (m) {
  sessionStorage.setItem("rc", m[1]);
  history.replaceState(null, "", "/");
}
const input = document.querySelector("input[type=file]");
const period = document.querySelector("#period");
const covered = document.querySelector("#covered");
const days = () => Number(period.querySelector(":checked").value);
const status = document.querySelector("[role=status]");
const submit = document.querySelector("[type=submit]");
const next = document.querySelector("#continue");
const headers = {"X-RoboCraft-Token": sessionStorage.getItem("rc") || ""};
const mode = await fetch("/api/intake", {headers});
const config = mode.ok ? await mode.json() : {};
document.querySelector("#mode").textContent = config.label || "افتح رابط التشغيل من جديد.";
const review = document.querySelector("#review");
const confirmAge = document.querySelector("#confirm-age");
const replaceFile = document.querySelector("#replace");
let challenge;
function line(parent, text, dir="auto") {
  const p = document.createElement("p");
  p.dir = dir;
  p.textContent = text;
  parent.append(p);
}
for (const [name, columns] of Object.entries(config.schema || {}))
  line(document.querySelector("#schema"), name + " · " + columns.join(", "));
function resetReview() {
  status.className = "";
  challenge = undefined;
  review.hidden = true;
  review.querySelector("details").open = false;
  document.querySelector("#records").replaceChildren();
  status.textContent = "";
}
replaceFile.onclick = () => {
  resetReview();
  covered.checked = false;
  input.value = "";
  input.click();
};
covered.onchange = resetReview;
const start = document.querySelector("#start");
const range = document.querySelector("#range");
const when = document.querySelector("#when");
const currentOnly = when.textContent;
function display() {
  resetReview();
  covered.checked = false;
  submit.disabled = true;
  if (!config.boundaries) return;
  const workbook = config.localWorkbook && (!input.files.length || /\.xlsx$/i.test(input.files[0].name));
  range.hidden = !!workbook;
  when.textContent = workbook
    ? "يبدأ التحليل من تاريخ البيان في المصنف، حتى لو كان سابقًا. تظهر التواريخ بعد التحقق. تقصير المدة لا يغيّر الميزانية أو مواعيد الدفع."
    : currentOnly;
  const dates = config.boundaries.slice(0, days() + 1);
  const local = new Intl.DateTimeFormat("sv-SE", {timeZone:"Asia/Amman", dateStyle:"short"});
  const iso = value => value.slice(0, 10);
  // Each server midnight must coincide with the browser's Jordan day transition.
  if (dates.some(t => local.format(new Date(t)) !== iso(t) || local.format(Date.parse(t)-1) === iso(t))) {
    status.textContent = "تعذّر التحقق من توقيت عمّان. راجع إعدادات المنطقة الزمنية.";
    return;
  }
  start.textContent = iso(dates[0]);
  document.querySelector("#end").textContent = iso(dates[days()-1]);
  status.textContent = "";
  submit.disabled = false;
}
period.onchange = display;
input.onchange = display;
display();
next.onclick = () => location.replace("/");
function encode(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve([file.name, reader.result.split(",")[1]]);
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });
}
document.querySelector("form").onsubmit = async e => {
  e.preventDefault();
  const files = [...input.files];
  if (![1,13].includes(files.length) || files.reduce((sum,f)=>sum+f.size,0)>12*1024*1024) {
    status.textContent = "اختر مصنفًا واحدًا أو 13 ملفًا بمجموع لا يتجاوز 12 ميغابايت.";
    return;
  }
  const confirmation = e.submitter === confirmAge ? challenge : undefined;
  resetReview();
  period.disabled = covered.disabled = submit.disabled = input.disabled = true;
  status.textContent = "جارٍ فحص الجداول والسياسة المالية…";
  try {
    const res = await fetch("/api/intake", {method:"POST",headers:{...headers,"Content-Type":"application/json"},
      body:JSON.stringify({files:await Promise.all(files.map(encode)), days:days(),
                           start:start.textContent, covered:covered.checked, scope:"independent-synthetic", confirmation})});
    const data = await res.json();
    status.textContent = data.text;
    next.hidden = !res.ok || !!data.review;
    if (res.ok && data.review) {
      status.className = "banner warn";
      challenge = data.challenge;
      const box = document.querySelector("#records");
      for (const r of data.review) {
        line(box, "الجدول " + r.table + " · صف " + r.row + " · العمر بالأيام " + r.age, "rtl");
        const values = document.createElement("dl");
        values.className = "kv";
        values.dir = "ltr";
        for (const [key, value] of Object.entries({"وقت السريان في عمّان": r.date, ...r.values})) {
          const field = document.createElement("dt");
          const cell = document.createElement("dd");
          field.textContent = key;
          cell.textContent = value || "—";
          values.append(field, cell);
        }
        box.append(values);
      }
      review.hidden = false;
      review.querySelector("summary").focus();
    } else if (res.ok) {
      start.textContent = data.start;
      document.querySelector("#end").textContent = data.end;
      range.hidden = false;
      when.textContent = "الفترة المعتمدة لحساب الطلب والمخاطر حسب بيانك.";
      next.className = "btn primary";
      const box = document.querySelector("#forecast");
      const list = box.querySelector("ul");
      function showForecast(rows) {
        list.replaceChildren();
        for (const [sku, units] of rows) {
          const item = document.createElement("li");
          item.textContent = sku + " · " + (units === null ? "سجل المبيعات المؤهل غير كافٍ" : units + " وحدة متوقعة");
          list.append(item);
        }
        if (!rows.length) list.textContent = "لا يتوفر سجل مبيعات سابق مؤهل للتوقع.";
      }
      if (data.forecast !== null) showForecast(data.forecast);
      else {
        let loading = false;
        list.setAttribute("aria-live", "polite");
        box.ontoggle = async () => {
          if (!box.open || loading) return;
          loading = true;
          list.textContent = "جارٍ حساب التوقع الاستشاري من المبيعات المؤهلة…";
          try {
            const reply = await fetch("/api/import-forecast", {headers, cache:"no-store"});
            if (!reply.ok) throw new Error();
            showForecast((await reply.json()).forecast);
            box.ontoggle = null;
          } catch {
            list.textContent = "تعذّر حساب التوقع لهذه النسخة. أغلق التفاصيل وافتحها للمحاولة مجددًا.";
          } finally { loading = false; }
        };
      }
      box.hidden = false;
    }
  } catch {
    status.textContent = "تعذّر إكمال الاستيراد. حدّث الصفحة للتحقق من حالة المساحة.";
  }
  if (next.hidden) period.disabled = covered.disabled = submit.disabled = input.disabled = false;
};
