// 数电专票超限额分联试算工具组件
export function calculateSplitSheetsPreview(invoiceTotalCents, rateBps = 600, maxSheetCents = 10000000) {
  const gross = Math.max(0, Math.floor(Number(invoiceTotalCents || 0)));
  const r = Math.max(0, Math.floor(Number(rateBps || 0)));
  const denom = 10000 + r;
  const net = r > 0 ? Math.floor((gross * 10000 + Math.floor(denom / 2)) / denom) : gross;
  const tax = gross - net;
  const count = gross > 0 ? Math.ceil(gross / maxSheetCents) : 0;
  return { totalGrossCents: gross, netCents: net, taxCents: tax, sheetCount: count };
}
