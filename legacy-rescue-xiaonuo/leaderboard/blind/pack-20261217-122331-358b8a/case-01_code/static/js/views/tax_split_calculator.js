// 数电专票超限额分联试算工具组件
export function calculateSplitSheetsPreview(invoiceTotalCents, rateBps = 600, maxSheetCents = 10000000) {
  const gross = Math.max(0, Math.round(Number(invoiceTotalCents || 0)));
  const rate = Math.max(0, Number(rateBps || 0));
  const net = rate > 0 ? Math.round((gross * 10000) / (10000 + rate)) : gross;
  const tax = gross - net;
  const count = gross > 0 ? Math.ceil(gross / maxSheetCents) : 0;
  return { totalGrossCents: gross, netCents: net, taxCents: tax, sheetCount: count };
}
