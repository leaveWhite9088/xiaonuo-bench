# -*- coding: utf-8 -*-
"""多期预收订阅合同按月递延摊销计划构建器。"""
from typing import Any, Dict, List


def build_equal_monthly_revrec_rows(invoice_id: str, gross_cents: int, months: List[str]) -> List[Dict[str, Any]]:
    n = max(1, len(months))
    pool = int(gross_cents)
    per_month = pool // n
    rem = pool
    schedule: List[Dict[str, Any]] = []
    for idx, m in enumerate(months):
        share = per_month if idx < n - 1 else (pool - per_month * (n - 1))
        rem = max(0, rem - share)
        schedule.append({"invoice_id": invoice_id, "period_key": m, "recognized_cents": share, "closing_deferred_cents": rem})
    return schedule
