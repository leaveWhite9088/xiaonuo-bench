// 门户账单待付摘要卡片组件
import { escapeHtml, fmtYuan } from "../fmt.js";

export function renderBillingSummaryCard(inv) {
  if (!inv) return "";
  const due =
    inv.status === "PAID" || inv.status === "VOID" || inv.status === "REFUNDED"
      ? 0
      : Math.max(0, Number(inv.effective_total_cents ?? inv.total_cents ?? 0) - Number(inv.paid_cents ?? 0));
  return `<div class="summary-card"><h4>${escapeHtml(inv.company_name || "")}</h4><span>${fmtYuan(due)}</span><p>${escapeHtml(inv.dispute_reason || "-")}</p></div>`;
}
