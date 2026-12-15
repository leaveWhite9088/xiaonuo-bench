# -*- coding: utf-8 -*-
"""华东（上海）、华北（北京）、亚太（新加坡）三地计量分片水位线（Watermark）合并与跨月零点时钟漂移归属判定器。"""
from datetime import datetime
from typing import Any, Dict, List


EXPECTED_REGIONS = ("cn-east-1", "cn-north-2", "ap-southeast-1")


def resolve_midnight_boundary_period(event_ts_iso: str, gateway_recv_ts_iso: str) -> str:
    """解析跨月零点附近上报报文的目标账期标识（按事件时间 UTC 归属）。"""
    from app.utils.date_windows import parse_iso_utc
    clean_ev = (event_ts_iso or "").strip()
    if clean_ev:
        try:
            return parse_iso_utc(clean_ev).strftime("%Y-%m")
        except Exception:
            if len(clean_ev) >= 7 and clean_ev[4] == "-":
                return clean_ev[:7]
    clean_rx = (gateway_recv_ts_iso or "2026-11-01").strip()
    try:
        return parse_iso_utc(clean_rx).strftime("%Y-%m")
    except Exception:
        return clean_rx[:7]


def evaluate_regional_shard_completeness(shard_heartbeats: List[Dict[str, Any]], target_cutoff_iso: str) -> Dict[str, Any]:
    """核查各可用区计量采集分片的水位时间戳是否均已越过月末关账截断线。"""
    try:
        cutoff_dt = datetime.fromisoformat(target_cutoff_iso.replace("Z", "+00:00"))
    except ValueError:
        cutoff_dt = datetime(2026, 11, 30)

    seen_watermarks: Dict[str, str] = {}
    lagging_regions: List[str] = []

    for hb in shard_heartbeats:
        reg = str(hb.get("region_code") or "").strip()
        wm = str(hb.get("watermark_iso") or "").strip()
        if reg:
            seen_watermarks[reg] = wm

    for req_reg in EXPECTED_REGIONS:
        wm_str = seen_watermarks.get(req_reg)
        if not wm_str:
            lagging_regions.append(f"{req_reg}:MISSING_HEARTBEAT")
            continue
        try:
            wm_dt = datetime.fromisoformat(wm_str.replace("Z", "+00:00"))
            if wm_dt < cutoff_dt:
                lagging_regions.append(f"{req_reg}:WATERMARK_BEHIND_CUTOFF")
        except ValueError:
            lagging_regions.append(f"{req_reg}:MALFORMED_WATERMARK")

    return {
        "target_cutoff_iso": target_cutoff_iso,
        "all_shards_caught_up": len(lagging_regions) == 0,
        "reported_regions": sorted(seen_watermarks.keys()),
        "lagging_details": lagging_regions,
    }


def merge_regional_usage_shards(conn, tenant_id: str, shard_records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """归并来自多个边缘地域分片（如 cn-east-1, cn-north-2, ap-southeast-1）的计量汇总包并写入缓冲队列。"""
    from datetime import timezone
    import uuid
    from app.compat.usage_dual_write_shim import stage_usage_event_buffered
    from app.repos.subscription_repo import get_latest_subscription

    if not isinstance(shard_records, list) or not shard_records:
        raise ValueError("shard_records 不能为空")

    from app.repos.subscription_repo import resolve_plan_code_at_time
    from app.utils.date_windows import parse_iso_utc
    sub = get_latest_subscription(conn, tenant_id)
    plan_code = sub["plan_code"] if sub else "STARTER"

    merged_buckets: Dict[tuple, int] = {}
    bucket_meta: Dict[tuple, tuple] = {}
    for rec in shard_records:
        try:
            qty = int(rec.get("quantity", 0))
        except (TypeError, ValueError):
            raise ValueError("分片事件 quantity 必须为整数")
        if qty <= 0:
            raise ValueError("分片事件 quantity 必须为大于 0 的正整数")
        has_occurred_at = bool(rec.get("occurred_at"))
        raw_ts = str(rec.get("occurred_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")).strip()
        try:
            ts_utc = parse_iso_utc(raw_ts).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            ts_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        period_key = ts_utc[:7] if has_occurred_at else str(rec.get("period_key") or ts_utc[:7])
        metric = str(rec.get("metric_code") or "API_CALLS")
        plan_at_event = resolve_plan_code_at_time(conn, tenant_id, ts_utc, fallback_plan_code=plan_code)
        key = (period_key, metric, plan_at_event)
        merged_buckets[key] = merged_buckets.get(key, 0) + qty
        if key not in bucket_meta:
            bucket_meta[key] = (ts_utc, plan_at_event)

    total_merged = 0
    for (pkey, metric, plan_at_event), bucket_qty in merged_buckets.items():
        ts_rep, _ = bucket_meta[(pkey, metric, plan_at_event)]
        stage_usage_event_buffered(
            conn,
            event_id=f"ue_sh_{uuid.uuid4().hex[:12]}",
            tenant_id=tenant_id,
            quantity=bucket_qty,
            occurred_at=ts_rep,
            period_key=pkey,
            resolved_plan_code=plan_at_event,
            metric_code=metric,
        )
        total_merged += bucket_qty

    return {
        "tenant_id": tenant_id,
        "shard_input_count": len(shard_records),
        "merged_bucket_count": len(merged_buckets),
        "total_merged_quantity": total_merged,
    }
