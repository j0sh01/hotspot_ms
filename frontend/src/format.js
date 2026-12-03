export function formatBytes(bytes) {
  const value = Number(bytes) || 0;
  if (!value) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  const exponent = Math.min(Math.floor(Math.log(value) / Math.log(1024)), units.length - 1);
  const amount = value / 1024 ** exponent;
  return `${amount.toFixed(amount >= 10 ? 0 : 1)} ${units[exponent]}`;
}

export function formatMegabytes(mb) {
  return formatBytes((Number(mb) || 0) * 1024 * 1024);
}

export function formatMoney(value, currency = "TZS") {
  const amount = Number(value) || 0;
  try {
    return new Intl.NumberFormat("en-TZ", {
      style: "currency",
      currency: currency || "TZS",
      maximumFractionDigits: amount % 1 === 0 ? 0 : 2,
    }).format(amount);
  } catch (error) {
    return `${currency} ${amount.toLocaleString()}`;
  }
}

export function formatDateTime(value) {
  if (!value) return "—";
  const date = new Date(String(value).replace(" ", "T"));
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatTimeAgo(value) {
  if (!value) return "never";
  const date = new Date(String(value).replace(" ", "T"));
  const seconds = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

export function statusTheme(status) {
  const value = String(status || "").toLowerCase();
  if (["online", "active", "open", "successful"].includes(value)) return "green";
  if (["offline", "failed", "terminated", "cancelled"].includes(value)) return "red";
  if (["pending", "expired"].includes(value)) return "amber";
  return "gray";
}
