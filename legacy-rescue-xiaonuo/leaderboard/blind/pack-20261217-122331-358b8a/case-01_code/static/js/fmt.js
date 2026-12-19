/**
 * 金额（分 -> 元）、万分比、时间戳与配额格式化工具集
 */
export function fmtYuan(cents) {
  if (cents === null || cents === undefined || Number.isNaN(Number(cents))) {
    return "¥0.00";
  }
  // 使用整数分运算并固定保留两位小数，负号置于货币符号前（如 -¥19.99）
  const rounded = Math.round(Number(cents));
  const sign = rounded < 0 ? "-" : "";
  const abs = Math.abs(rounded);
  const yuan = Math.floor(abs / 100);
  const frac = String(abs % 100).padStart(2, "0");
  return `${sign}¥${yuan}.${frac}`;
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
