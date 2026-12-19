// 大额数电专票超限额（单张 10 万元上限）拆票预览组件
import { escapeHtml, formatCentsToYuan } from "../fmt.js";

const SINGLE_SHEET_LIMIT_CENTS = 10000000;

export function previewFapiaoSplitsClientSide(grossCents, promoPaidCents = 0, vatRateBps = 600) {
  // 仅按剔除赠送金后的现金实付金额拆票，采用整数四舍五入与差额法保证分角守恒
  const total = Math.max(0, Math.floor(Number(grossCents) || 0) - Math.max(0, Math.floor(Number(promoPaidCents) || 0)));
  if (total === 0) return [];
  const rateBps = Math.max(0, Math.round(Number(vatRateBps) || 0));
  const totalNet = rateBps > 0 ? Math.round((total * 10000) / (10000 + rateBps)) : total;
  const totalTax = total - totalNet;
  const count = Math.ceil(total / SINGLE_SHEET_LIMIT_CENTS);
  const sheets = [];
  let rem = total;
  let allocNet = 0;
  let allocTax = 0;
  for (let i = 1; i <= count; i++) {
    let shGross;
    let netCents;
    let taxCents;
    if (i < count) {
      shGross = Math.min(SINGLE_SHEET_LIMIT_CENTS, rem);
      rem -= shGross;
      netCents = rateBps > 0 ? Math.round((shGross * 10000) / (10000 + rateBps)) : shGross;
      taxCents = shGross - netCents;
      allocNet += netCents;
      allocTax += taxCents;
    } else {
      shGross = rem;
      rem = 0;
      netCents = totalNet - allocNet;
      taxCents = totalTax - allocTax;
    }
    sheets.push({ seq: i, grossCents: shGross, netCents, taxCents });
  }
  return sheets;
}

export function renderFapiaoSplitNotice(containerEl, grossCents, promoPaidCents = 0, vatRateBps = 600) {
  if (!containerEl) return;
  const sheets = previewFapiaoSplitsClientSide(grossCents, promoPaidCents, vatRateBps);
  if (sheets.length <= 1) {
    containerEl.innerHTML = '<span class="muted">单张限额内，无需拆票</span>';
    return;
  }
  const pills = sheets.map((s) => `<span class="badge">第 ${escapeHtml(String(s.seq))} 张：${formatCentsToYuan(s.grossCents)}</span>`).join(" ");
  containerEl.innerHTML = `<div class="split-preview">超单张限额自动拆分为 ${sheets.length} 张：${pills}</div>`;
}
