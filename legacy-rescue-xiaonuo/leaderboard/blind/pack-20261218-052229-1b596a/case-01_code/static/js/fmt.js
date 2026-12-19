/**
 * 金额（分 -> 元）、万分比、时间戳与配额格式化工具集
 */
export function fmtYuan(cents) {
  if (cents === null || cents === undefined || Number.isNaN(Number(cents))) {
    return "¥0.00";
  }
  // 以整数分做定点两位换算，避免浮点尾差（如 19.990000000000002）与负号错位
  const n = Math.round(Number(cents));
  const sign = n < 0 ? "-" : "";
  const abs = Math.abs(n);
  const yuan = Math.floor(abs / 100);
  const fen = String(abs % 100).padStart(2, "0");
  return `${sign}¥${yuan.toLocaleString("zh-CN")}.${fen}`;
}

export function fmtBps(bps) {
  const pct = (Number(bps || 0) / 100).toFixed(2);
  return `${pct}%`;
}

export function fmtNumber(val) {
  return Number(val || 0).toLocaleString("zh-CN");
}

export function fmtShortTime(isoStr) {
  if (!isoStr) return "-";
  return String(isoStr).replace("T", " ").replace("Z", " UTC");
}

export const formatCentsToYuan = fmtYuan;

export function escapeHtml(raw) {
  if (raw === null || raw === undefined) return "";
  return String(raw)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}
