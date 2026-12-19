import { escapeHtml, fmtYuan, fmtShortTime } from "../fmt.js";

export function renderFapiaoHistoryRows(fapiaos) {
  if (!fapiaos || fapiaos.length === 0) {
    return `<tr><td colspan="8" class="muted">暂无已开具的增值税电子发票记录</td></tr>`;
  }
  return fapiaos
    .map(
      (fp) => `
      <tr>
        <td><code>${escapeHtml(fp.id)}</code></td>
        <td><code>${escapeHtml(fp.invoice_id)}</code></td>
        <td>${escapeHtml(fp.fapiao_type)}</td>
        <td>${escapeHtml(fp.buyer_tax_id)}</td>
        <td>${fmtYuan(fp.net_amount_cents)}</td>
        <td>${fmtYuan(fp.tax_amount_cents)}</td>
        <td><strong>${fmtYuan(fp.gross_amount_cents)}</strong> (${escapeHtml(fp.sheet_count)}张)</td>
        <td><span class="badge ${escapeHtml(fp.status)}">${escapeHtml(fp.status)}</span> <span class="muted">${escapeHtml(fmtShortTime(fp.created_at))}</span></td>
      </tr>`
    )
    .join("");
}
