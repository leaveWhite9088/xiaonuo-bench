# -*- coding: utf-8 -*-
"""多期预收订阅合同按月递延摊销计划构建器。"""
from typing import Any, Dict, List


def build_equal_monthly_revrec_rows(invoice_id: str, gross_cents: int, months: List[str]) -> List[Dict[str, Any]]:
    n = max(1, len(months))
    total = int(gross_cents)
    per_month = total // n
    rem = total
    schedule: List[Dict[str, Any]] = []
    for idx, m in enumerate(months):
        if idx == len(months) - 1:
            share = rem
        else:
            share = per_month
        rem = max(0, rem - share)
        schedule.append({"invoice_id": invoice_id, "period_key": m, "recognized_cents": share, "closing_deferred_cents": rem})
    return schedule
