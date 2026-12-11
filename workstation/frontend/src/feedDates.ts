const dateFormat = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "numeric",
});
const timeFormat = new Intl.DateTimeFormat("en-US", {
  timeZone: "Asia/Kolkata", hour: "numeric", minute: "2-digit", hour12: true,
});

export function formatFeedDate(value?: string | null, dateOnly = false): string {
  if (!value) return "—";
  const text = value.trim();
  const bareDate = /^\d{4}-\d{2}-\d{2}$/.test(text);
  // Period labels stay calendar dates. Only instants with a known offset can be converted to IST.
  if (!bareDate && !/(Z|[+-]\d{2}:?\d{2})$/i.test(text)) return text + " (timezone unspecified)";
  const date = new Date(bareDate ? text + "T00:00:00+05:30" : text.replace(" ", "T"));
  if (!Number.isFinite(date.getTime())) return "—";
  const day = dateFormat.format(date);
  return bareDate || dateOnly ? day : day + ", " + timeFormat.format(date) + " IST";
}
