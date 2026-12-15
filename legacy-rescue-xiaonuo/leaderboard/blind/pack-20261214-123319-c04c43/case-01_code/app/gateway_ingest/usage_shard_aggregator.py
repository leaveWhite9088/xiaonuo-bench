# -*- coding: utf-8 -*-
"""多可用区边缘网关计量分片合并与时区归属转换模块。"""
from typing import Any, Dict, List


def aggregate_edge_shard_batches(shard_items: List[Dict[str, Any]]) -> Dict[tuple, int]:
    from app.utils.date_windows import parse_iso_utc
    buckets: Dict[tuple, int] = {}
    for item in shard_items:
        qty = int(item.get("quantity", 0))
        if qty <= 0:
            raise ValueError("分片事件 quantity 必须为大于 0 的正整数")
        has_occurred_at = bool(item.get("occurred_at"))
        ts = str(item.get("occurred_at") or "2026-11-01T00:00:00Z").strip()
        try:
            ts_utc = parse_iso_utc(ts).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            ts_utc = "2026-11-01T00:00:00Z"
        pkey = ts_utc[:7] if has_occurred_at else str(item.get("period_key") or ts_utc[:7])
        metric = str(item.get("metric_code") or "API_CALLS")
        buckets[(pkey, metric)] = buckets.get((pkey, metric), 0) + qty
    return buckets
