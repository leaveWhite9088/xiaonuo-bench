import { escapeHtml, fmtYuan, fmtShortTime } from "../fmt.js";

export function renderApprovalTicketRows(tickets) {
  if (!tickets || tickets.length === 0) {
    return `<tr><td colspan="9" class="muted">当前暂无待处理的财务双签审批工单</td></tr>`;
  }
  return tickets
    .map(
      (tk) => {
        const safeId = escapeHtml(tk.id);
        const safeStatus = escapeHtml(tk.status);
        const canApprove = tk.status === "PENDING" || tk.status === "FIRST_APPROVED";
        return `
      <tr>
        <td><code>${safeId}</code></td>
        <td>${escapeHtml(tk.ticket_type)}</td>
        <td><code>${escapeHtml(tk.tenant_id)}</code></td>
        <td>${fmtYuan(tk.amount_cents)}</td>
        <td>${escapeHtml(tk.requested_by)}</td>
        <td class="approval-reason-cell">${escapeHtml(tk.reason || "-")}</td>
        <td>${escapeHtml(tk.first_approver || "-")} / ${escapeHtml(tk.second_approver || "-")} (需${escapeHtml(tk.required_approvals)}签)</td>
        <td><span class="badge ${safeStatus}">${safeStatus}</span> <span class="muted">${escapeHtml(fmtShortTime(tk.created_at))}</span></td>
        <td>
          ${
            canApprove
              ? `<button class="small" data-approve-ticket="${safeId}">会签通过</button>`
              : "-"
          }
        </td>
      </tr>`;
      }
    )
    .join("");
}
