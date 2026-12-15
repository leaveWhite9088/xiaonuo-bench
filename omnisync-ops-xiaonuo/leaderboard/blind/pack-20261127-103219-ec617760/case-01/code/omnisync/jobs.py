# -*- coding: utf-8 -*-
"""作业编排域：Job 注册表、启停控制、运行调度与总览聚合。"""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any

from . import attention, broadcast, calibration, db, ledger, mapping, poll, store, util, whitelist
from .db import tx

JOB_IDS: tuple[str, ...] = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
    "whitelist_daily",
)

JOB_LABELS = {
    "mapping_rebuild": "映射重建",
    "combo_refresh": "组合品刷新",
    "poll_capture": "流水捕获",
    "broadcaster": "广播写入",
    "full_calibration": "夜间全量校准",
    "whitelist_daily": "每日白名单自动对账",
}


class Context:
    """运行时上下文（连接、网关、角色、全局作业锁）。"""

    def __init__(self, db_path: str, gateway_url: str, role: str = "prod") -> None:
        from gateway_sdk import GatewayClient  # 延迟导入，便于测试替身注入

        self.db_path = db_path
        self.gateway_url = gateway_url
        self.gateway = GatewayClient(gateway_url)
        self.role = role
        self.lock = threading.RLock()

    def conn(self) -> sqlite3.Connection:
        return db.connect(self.db_path)

    def now(self) -> str:
        return util.now_iso()


# --------------------------------------------------------------------------
# 作业状态
# --------------------------------------------------------------------------
def ensure_jobs(conn: sqlite3.Connection) -> None:
    for job_id in JOB_IDS:
        conn.execute(
            "INSERT OR IGNORE INTO job_state(job_id, enabled, last_status, last_run_at, last_message, stats) "
            "VALUES(?,1,'never',NULL,NULL,?)",
            (job_id, "{}"),
        )


def job_rows(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    rows = conn.execute("SELECT * FROM job_state").fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            stats = json.loads(row["stats"] or "{}")
        except (TypeError, ValueError):
            stats = {}
        out[row["job_id"]] = {
            "job_id": row["job_id"],
            "enabled": bool(row["enabled"]),
            "last_status": row["last_status"],
            "last_run_at": row["last_run_at"],
            "last_message": row["last_message"] or "",
            "stats": stats,
        }
    for job_id in JOB_IDS:
        out.setdefault(
            job_id,
            {
                "job_id": job_id,
                "enabled": True,
                "last_status": "never",
                "last_run_at": None,
                "last_message": "",
                "stats": {},
            },
        )
    return out


def set_job_result(
    conn: sqlite3.Connection, job_id: str, status: str, message: str, stats: dict[str, Any], now: str
) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE job_state SET last_status = ?, last_run_at = ?, last_message = ?, stats = ? WHERE job_id = ?",
            (status, now, message, json.dumps(stats, ensure_ascii=False, default=str), job_id),
        )


# --------------------------------------------------------------------------
# 运行调度
# --------------------------------------------------------------------------
def run_job(
    ctx: Context,
    job_id: str,
    trigger: str = "manual",
    force: bool = False,
    budget_sec: float | None = None,
) -> dict[str, Any]:
    if job_id not in JOB_IDS:
        raise KeyError(job_id)
    conn = ctx.conn()
    ensure_jobs(conn)
    state = job_rows(conn).get(job_id) or {}
    if not state.get("enabled", True) and trigger == "schedule" and not force:
        return {
            "job_id": job_id,
            "status": "skipped",
            "message": "paused",
            "stats": {},
            "ok": True,
            "skipped": True,
            "reason": "paused",
        }
    now = ctx.now()
    config = store.get_config(conn)
    with ctx.lock:
        try:
            if job_id == "mapping_rebuild":
                stats = mapping.rebuild_mapping(conn, ctx.gateway, now)
                message = (
                    f"同步范围 {stats['scope_total']} 件（百川 {stats['riverb_tagged']} / "
                    f"捷通 {stats['swiftc_tagged']}），新增 {stats['added']}，移出 {stats['removed']}"
                )
            elif job_id == "combo_refresh":
                stats = mapping.refresh_combos(conn, ctx.gateway, now)
                message = f"组合关系 {stats['relations']} 条，父商品 {stats['parents']} 个"
            elif job_id == "poll_capture":
                stats = poll.capture(conn, ctx.gateway, now, strict=config["broadcast_mode"] == "strict")
                message = (
                    f"捕获流水 {stats['flows_new']} 条，入队事件 {stats['events_queued']} 条，"
                    f"回声剔除 {stats['echo_platform_suppressed'] + stats['echo_ledger_suppressed']} 条"
                    + ("（本轮触顶，已按游标续采）" if stats.get("flowCapped") else "")
                )
            elif job_id == "broadcaster":
                stats = broadcast.broadcast(
                    conn, ctx.gateway, now, trigger, config, role=ctx.role, budget_sec=budget_sec
                )
                message = (
                    f"广播事件 {stats['events_queued']} 条 → 明细 {stats['items']} 条"
                    f"（写入 {stats['written']} / 失败 {stats['failed']} / 跳过 {stats['skipped']}）"
                )
            elif job_id == "full_calibration":
                stats = calibration.calibrate(
                    conn, ctx.gateway, now, trigger, config, role=ctx.role, budget_sec=budget_sec
                )
                message = f"全量校准：明细 {stats['items']} 条（成功 {stats['success']}）"
                if stats.get("error"):
                    set_job_result(conn, job_id, "failed", stats["error"], stats, now)
                    return {
                        "job_id": job_id,
                        "status": "failed",
                        "message": stats["error"],
                        "stats": stats,
                    }
            elif job_id == "whitelist_daily":
                stats = whitelist.run(conn, now)
                if stats.get("status") == "skipped":
                    set_job_result(conn, job_id, "skipped", str(stats.get("reason") or "skipped"), stats, now)
                    return {
                        "job_id": job_id,
                        "status": "skipped",
                        "message": str(stats.get("reason") or "skipped"),
                        "stats": stats,
                        "ok": True,
                        "skipped": True,
                    }
                message = (
                    f"白名单对账：新增 {stats['added']} / 移除 {stats['removed']} / "
                    f"合格池 {stats['qualifiedPool']} / 落盘后 {stats['currentCount']}"
                )
            else:  # pragma: no cover
                stats = {}
                message = "unknown job"
            set_job_result(conn, job_id, "ok", message, stats, now)
            return {"job_id": job_id, "status": "ok", "message": message, "stats": stats}
        except Exception as exc:  # noqa: BLE001
            message = f"{type(exc).__name__}: {exc}"
            try:
                set_job_result(conn, job_id, "failed", message, {"error": message}, now)
            except Exception:
                pass
            return {"job_id": job_id, "status": "failed", "message": message, "stats": {"error": message}}


def set_enabled(ctx: Context, job_id: str, enabled: bool) -> dict[str, Any]:
    conn = ctx.conn()
    ensure_jobs(conn)
    if job_id not in JOB_IDS:
        raise KeyError(job_id)
    with tx(conn):
        conn.execute("UPDATE job_state SET enabled = ? WHERE job_id = ?", (1 if enabled else 0, job_id))
    state = job_rows(conn).get(job_id) or {}
    return {
        "job_id": job_id,
        "enabled": state.get("enabled", enabled),
        "status": "ok",
        "message": "resumed" if enabled else "paused",
        "stats": state.get("stats", {}),
    }


# --------------------------------------------------------------------------
# 总览
# --------------------------------------------------------------------------
def build_overview(ctx: Context) -> dict[str, Any]:
    conn = ctx.conn()
    ensure_jobs(conn)
    attention_items = attention.list_attention(conn)
    scope = mapping.sku_scope_stats(conn)
    allowlist = store.get_allowlist(conn)
    return {
        "role": ctx.role,
        "jobs": job_rows(conn),
        "skuScope": {
            "total": scope["total"],
            "riverbTagged": scope["riverbTagged"],
            "swiftcTagged": scope["swiftcTagged"],
            "allThree": scope["allThree"],
        },
        "allowlistCount": allowlist["count"],
        "attention": attention_items,
    }


def ack_attention(ctx: Context, ack_key: str, ack_revision: str) -> dict[str, Any]:
    conn = ctx.conn()
    row = conn.execute(
        "SELECT * FROM attention WHERE ack_key = ? AND ack_revision = ?", (ack_key, ack_revision)
    ).fetchone()
    if row is None:
        raise KeyError(ack_key)
    with tx(conn):
        conn.execute(
            "UPDATE attention SET acked = 1, updated_at = ? WHERE ack_key = ? AND ack_revision = ?",
            (ctx.now(), ack_key, ack_revision),
        )
    return {
        "ackKey": ack_key,
        "ackRevision": ack_revision,
        "acked": True,
        "title": row["title"],
        "count": int(row["count"] or 0),
    }
