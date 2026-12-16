// Presentation only. The server's UTC minute strings are a fixed wire format.
let clock;
try {
  clock = new Intl.DateTimeFormat("ar-JO-u-ca-gregory-nu-latn", {
    timeZone: "Asia/Amman", day: "2-digit", month: "2-digit", year: "numeric",
    hour: "numeric", minute: "2-digit", hourCycle: "h12"
  });
} catch { /* Show the UTC label if timezone data is unavailable. */ }

export function amman(value) {
  if (typeof value !== "string") return "—";
  const iso = value.replace(/^(\d{4}-\d\d-\d\d) (\d\d:\d\d) UTC$/, "$1T$2Z");
  const match = /^(\d{4}-\d\d-\d\d)T(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)$/.exec(iso);
  const date = new Date(iso);
  if (!match || !Number.isFinite(date.valueOf()) ||
      new Date(match[1]+"T00:00Z").toISOString().slice(0,10) !== match[1]) return "—";
  if (!clock) return date.toISOString() + " UTC (تعذّر عرض توقيت عمّان)";
  const p = Object.fromEntries(clock.formatToParts(date).map(({type,value}) => [type,value]));
  return p.day+"/"+p.month+"/"+p.year+"، "+p.hour+":"+p.minute+" "+p.dayPeriod;
}

// Only for application-owned payment and clarification copy, never the goal.
export function localCopy(text) {
  return typeof text === "string"
    ? text.replace(/\d{4}-\d\d-\d\d \d\d:\d\d UTC/g, t => "\u2068"+amman(t)+"\u2069") : text;
}
