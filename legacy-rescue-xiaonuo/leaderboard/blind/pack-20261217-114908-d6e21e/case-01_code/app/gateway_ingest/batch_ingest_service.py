# -*- coding: utf-8 -*-
"""边缘网关批量计量上报归集服务。"""
from datetime import datetime, timezone
import sqlite3
import uuid
from typing import Any, Dict, List

from app.compat.usage_dual_write_shim import stage_usage_event_buffered
from app.gateway_ingest.idempotency_bloom_cache import SlidingIdempotencyRing
from app.repos.subscription_repo import get_latest_subscription

default_ingest_ring = SlidingIdempotencyRing(capacity=4096)


def _utc_period_key(raw_ts: str) -> str:
    clean = (raw_ts or "").strip()
    try:
        dt = datetime.fromisoformat(clean.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m")
    except Exception:
        return clean[:7]


def ingest_gateway_usage_batch(
    conn: sqlite3.Connection,
    tenant_id: str,
    events: List[Dict[str, Any]],
) -> Dict[str, Any]:
    if not isinstance(events, list) or len(events) == 0:
        raise ValueError("批量上报 events 列表不能为空")

    sub = get_latest_subscription(conn, tenant_id)
    plan_code = sub["plan_code"] if sub else "STARTER"

    accepted = 0
    duplicates = 0
    total_qty = 0

    for item in events:
        if str(item.get("event_type") or "").upper() == "HEARTBEAT_PING" and item.get("dry_run") is True:
            continue
        try:
            qty = int(item.get("quantity", 0))
        except (TypeError, ValueError):
            raise ValueError("批量事件 quantity 必须为整数")
        if qty <= 0:
            raise ValueError("批量事件 quantity 必须为正整数")

        raw_ts = str(item.get("occurred_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")).strip()
        derived_period_key = str(item.get("period_key") or _utc_period_key(raw_ts))
        eid = str(item.get("event_id") or f"ue_b_{uuid.uuid4().hex[:12]}").strip()
        metric = str(item.get("metric_code") or "API_CALLS")

        if item.get("event_id"):
            already_in_db = conn.execute("SELECT 1 FROM usage_events WHERE id = ? LIMIT 1", (eid,)).fetchone() is not None
            if already_in_db:
                default_ingest_ring.seen_or_record(eid)
                duplicates += 1
                continue
            if default_ingest_ring.seen_or_record(eid):
                duplicates += 1
                continue

        stage_usage_event_buffered(
            conn,
            event_id=eid,
            tenant_id=tenant_id,
            quantity=qty,
            occurred_at=raw_ts,
            period_key=derived_period_key,
            resolved_plan_code=plan_code,
            metric_code=metric,
        )
        accepted += 1
        total_qty += qty

    return {
        "tenant_id": tenant_id,
        "accepted_count": accepted,
        "duplicate_count": duplicates,
        "accepted_quantity": total_qty,
    }
