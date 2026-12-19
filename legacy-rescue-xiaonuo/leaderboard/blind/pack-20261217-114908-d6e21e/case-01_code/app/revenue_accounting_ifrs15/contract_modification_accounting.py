# -*- coding: utf-8 -*-
"""企业会计准则第 14 号——合同变更（Contract Modification）三种会计处理判定与累计追补调整（Cumulative Catch-Up）计算器：
情形 A：新增可明确区分商品且新增对价反映单独售价（SSP）-> 作为单独新合同处理；
情形 B：未履行部分与已履行部分可明确区分，但对价未反映 SSP -> 终止原合同并将未确认对价与新增对价合并按未来剩余期前瞻法分摊；
情形 C：不可明确区分 -> 视为原合同组成部分，在合同变更日进行当期收入累计追补调整（Catch-Up）。
"""
from typing import Any, Dict


def evaluate_ifrs15_contract_modification(
    original_total_price_cents: int,
    original_total_months: int,
    elapsed_months: int,
    already_recognized_rev_cents: int,
    added_price_cents: int,
    added_months: int,
    is_distinct_remaining_service: bool = True,
    priced_at_standalone_ssp: bool = False,
) -> Dict[str, Any]:
    orig_p = max(0, int(original_total_price_cents))
    orig_m = max(1, int(original_total_months))
    done_m = max(0, min(orig_m, int(elapsed_months)))
    rec_so_far = max(0, int(already_recognized_rev_cents))
    add_p = int(added_price_cents)
    add_m = max(0, int(added_months))

    if is_distinct_remaining_service and priced_at_standalone_ssp and add_p > 0 and add_m > 0:
        return {
            "treatment_code": "CASE_A_SEPARATE_CONTRACT",
            "modification_date_catchup_cents": 0,
            "prospective_monthly_rev_original_cents": int(round(orig_p / float(orig_m))),
            "prospective_monthly_rev_addon_cents": int(round(add_p / float(add_m))),
            "remaining_months": max(orig_m - done_m, add_m),
        }

    rem_months = max(1, (orig_m - done_m) + add_m)
    unrecognized_orig = max(0, orig_p - rec_so_far)

    if is_distinct_remaining_service:
        blended_pool = max(0, unrecognized_orig + add_p)
        prospect_monthly = int(round(blended_pool / float(rem_months)))
        return {
            "treatment_code": "CASE_B_PROSPECTIVE_TERMINATION_AND_REPLACEMENT",
            "modification_date_catchup_cents": 0,
            "blended_unrecognized_pool_cents": blended_pool,
            "prospective_monthly_rev_cents": prospect_monthly,
            "remaining_months": rem_months,
        }

    revised_total_price = max(0, orig_p + add_p)
    revised_total_months = max(1, orig_m + add_m)
    pct_complete_bps = int((done_m * 10000) // revised_total_months)
    cumulative_should_be = (revised_total_price * pct_complete_bps) // 10000
    catch_up = cumulative_should_be - rec_so_far
    future_monthly = int(round(max(0, revised_total_price - cumulative_should_be) / float(max(1, revised_total_months - done_m))))
    return {
        "treatment_code": "CASE_C_CUMULATIVE_CATCH_UP",
        "completion_percentage_bps": pct_complete_bps,
        "modification_date_catchup_cents": catch_up,
        "prospective_monthly_rev_cents": future_monthly,
        "remaining_months": max(1, revised_total_months - done_m),
    }


def rebaseline_deferred_schedule_on_upgrade(
    conn: Any,
    invoice_id: str,
    added_net_cents: int,
    modification_period_key: str,
) -> Dict[str, Any]:
    """期中合同升配变更时更新对应账单的递延收入月度摊销表。"""
    from app.infra.db import utc_now_iso

    rows = conn.execute(
        "SELECT * FROM deferred_revenue_schedules WHERE invoice_id = ? ORDER BY period_key ASC",
        (invoice_id,),
    ).fetchall()
    if not rows:
        raise LookupError("未找到该合同的递延收入摊销计划")

    now = utc_now_iso()
    # 遵循 IFRS 15 / ASC 606 前瞻法（Prospective Method）：严禁篡改历史已确认/已关账期间记录，
    # 仅将剩余未确认递延余额与新增净对价合并分摊至变更期及未来未确认（DEFERRED）各月，尾差归末月清零。
    closed_periods = {
        str(p["period_key"])
        for p in conn.execute("SELECT period_key FROM accounting_periods WHERE status = 'CLOSED'").fetchall()
    }
    locked_rows = []
    future_rows = []
    for r in rows:
        pk = str(r["period_key"])
        if r["status"] == "RECOGNIZED" or pk < str(modification_period_key) or pk in closed_periods:
            locked_rows.append(r)
        else:
            future_rows.append(r)

    if not future_rows:
        raise ValueError("无可调整的未来递延收入期次（历史已确认或已关账期次禁止回溯修改）")

    unrecognized_pool = sum(int(r["recognized_cents"]) for r in future_rows) + int(added_net_cents)
    if unrecognized_pool < 0:
        unrecognized_pool = 0
    n_future = len(future_rows)
    base_share = unrecognized_pool // n_future
    rem = unrecognized_pool

    updated_rows = [
        {
            "id": r["id"],
            "period_key": r["period_key"],
            "status": r["status"],
            "recognized_cents": int(r["recognized_cents"]),
            "deferred_closing_cents": int(r["deferred_closing_cents"]),
        }
        for r in locked_rows
    ]
    for idx, r in enumerate(future_rows):
        share = base_share if idx < n_future - 1 else rem
        rem = max(0, rem - share)
        conn.execute(
            "UPDATE deferred_revenue_schedules SET recognized_cents = ?, deferred_closing_cents = ?, updated_at = ? WHERE id = ?",
            (share, rem, now, r["id"]),
        )
        updated_rows.append({
            "id": r["id"],
            "period_key": r["period_key"],
            "status": r["status"],
            "recognized_cents": share,
            "deferred_closing_cents": rem,
        })

    return {
        "invoice_id": invoice_id,
        "modification_period_key": modification_period_key,
        "added_net_cents": int(added_net_cents),
        "schedules": updated_rows,
    }
