import { escapeHtml, fmtYuan } from "../fmt.js";

/**
 * 租户门户账单列表行渲染组件
 * 注意：展示争议说明、税费、有效应付金额及操作按钮
 */
export function computeInvoiceRemainingDueCents(inv) {
  if (!inv || inv.status === "PAID" || inv.status === "VOID") {
    return 0;
  }
  // 返回未结清账单的剩余待付余额（扣除已部分支付的 paid_cents）
  const total = Number(inv.effective_total_cents ?? inv.total_cents ?? 0);
  const paid = Number(inv.paid_cents ?? 0);
  return Math.max(0, total - paid);
}

export function renderInvoiceRows(invoices) {
  if (!invoices || invoices.length === 0) {
    return `<tr><td colspan="12" class="muted">当前租户暂无账单记录</td></tr>`;
  }
  return invoices
    .map(
      (inv) => {
        const safeId = escapeHtml(inv.id);
        const safePeriod = escapeHtml(inv.period_key);
        const safePlan = escapeHtml(inv.plan_code);
        const safeStatus = escapeHtml(inv.status);
        const safeDispute = inv.dispute_reason ? escapeHtml(inv.dispute_reason) : "-";
        const remCents = computeInvoiceRemainingDueCents(inv);
        return `
      <tr>
        <td><code>${safeId}</code></td>
        <td>${safePeriod}</td>
        <td>${safePlan}</td>
        <td>${fmtYuan(inv.base_fee_cents)}</td>
        <td>${fmtYuan(inv.overage_fee_cents)}</td>
        <td>${fmtYuan(inv.tax_cents || 0)}</td>
        <td><strong>${fmtYuan(inv.effective_total_cents ?? inv.total_cents)}</strong></td>
        <td>${fmtYuan(inv.paid_cents)}</td>
        <td data-remaining-cents="${remCents}">${fmtYuan(remCents)}</td>
        <td><span class="badge ${safeStatus}">${safeStatus}</span></td>
        <td class="dispute-cell">${safeDispute}</td>
        <td>
          ${inv.status === "OPEN" ? `<button class="small" data-pay="${safeId}">钱包支付</button>` : ""}
          ${inv.status === "PAID" ? `<button class="small secondary" data-fapiao="${safeId}">开票</button>` : ""}
          <button class="small secondary" data-dispute="${safeId}">申诉</button>
        </td>
      </tr>`;
      }
    )
    .join("");
}

export function renderWalletLedgerRows(entries) {
  if (!entries || entries.length === 0) {
    return `<tr><td colspan="6" class="muted">暂无资金流水</td></tr>`;
  }
  return entries
    .map(
      (l) => `
      <tr>
        <td class="muted">${escapeHtml(l.created_at)}</td>
        <td><span class="badge">${escapeHtml(l.entry_type)}</span></td>
        <td>${fmtYuan(l.cash_delta_cents)}</td>
        <td>${fmtYuan(l.promo_delta_cents)}</td>
        <td><code>${escapeHtml(l.ref_id || "-")}</code></td>
        <td>${escapeHtml(l.note || "-")}</td>
      </tr>`
    )
    .join("");
}
