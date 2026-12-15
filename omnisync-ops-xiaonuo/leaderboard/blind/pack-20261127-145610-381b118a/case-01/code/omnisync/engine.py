# -*- coding: utf-8 -*-
"""OmniSync 多平台零售库存同步核心引擎（omnisync/engine.py · Stage 2 生产强化版）。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from typing import Any

from gateway_sdk import GatewayClient, GatewayError
from .db import Database, format_iso_utc, normalize_iso_utc, parse_iso_utc, utc_now_iso


VALID_JOBS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
    "whitelist_daily",
)


def is_batch_managed_flag(val: Any, shelf_life_days: Any = None) -> bool:
    """动态判定百川商品在目标仓是否开启了批次/效期管理（支持 bool、数值 1、字符串 '1'/'true'/'是'/'yes' 或有效保质期天数）。"""
    if isinstance(val, bool):
        if val:
            return True
    elif isinstance(val, (int, float)):
        if int(val) == 1:
            return True
    elif isinstance(val, str):
        s = val.strip().lower()
        if s in ("1", "true", "是", "yes", "y", "on"):
            return True
        if s in ("0", "false", "否", "no", "n", "off", ""):
            return False
    if shelf_life_days is not None:
        try:
            if float(str(shelf_life_days).strip()) > 0 and str(val).strip() not in ("0", "false", "False"):
                return True
        except Exception:
            pass
    return False


def clamp_and_round_riverb_qty(raw_val: Any, min_qty: int = 0, max_qty: int = 99999) -> int:
    """对百川绝对值目标库存执行先钳制 [0, 99999]、再按商业四舍五入（ROUND_HALF_UP）取整。"""
    if isinstance(raw_val, bool) or raw_val is None:
        raise ValueError(f"Invalid quantity value: {raw_val!r}")
    if isinstance(raw_val, float) and (math.isnan(raw_val) or math.isinf(raw_val)):
        raise ValueError(f"NaN or Inf quantity value: {raw_val!r}")
    try:
        d = Decimal(str(raw_val))
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"Cannot convert {raw_val!r} to Decimal") from e
    if d.is_nan() or d.is_infinite():
        raise ValueError(f"NaN or Inf Decimal: {raw_val!r}")
    d_min = Decimal(min_qty)
    d_max = Decimal(max_qty)
    if d < d_min:
        d = d_min
    elif d > d_max:
        d = d_max
    rounded = d.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    res = int(rounded)
    return max(min_qty, min(max_qty, res))


def compute_decimal_drift_target(base_qty: Any, reread_cur: Any, snapshot_cur: Any) -> Decimal:
    """使用十进制精确计算 base_qty + (reread_cur - snapshot_cur)，杜绝二进制浮点精度漂移。"""
    b = Decimal(str(base_qty))
    r = Decimal(str(reread_cur))
    s = Decimal(str(snapshot_cur))
    return b + (r - s)


def is_reread_transient_error(exc: Exception) -> bool:
    """判定写前重读（只读）异常是否属于可有限重试（最多 2 次）的瞬态通道抖动。
    400 参数/格式错误、403 鉴权失效/请重新登录、业务结构错误一律返回 False 零重试。
    """
    msg = str(exc or "").lower()
    for non_retry in (
        "请重新登录",
        "登录失效",
        "unauthorized",
        "forbidden",
        "数据格式不正确",
        "关键字超过",
        "超过上限",
        "不能超过",
        "poison_chunk",
        "非法格式",
        "批次品",
        "库存不足",
    ):
        if non_retry in msg:
            return False
    if isinstance(exc, GatewayError):
        if exc.status in (400, 401, 403, 404, 422):
            return False
        if exc.kind in ("structural", "auth", "business"):
            return False
        if exc.status >= 500 or exc.kind == "transient":
            return True
    for retry_kw in (
        "connecterror",
        "readerror",
        "remoteprotocolerror",
        "timeout",
        "timed out",
        "超时",
        "playwright",
        "502",
        "503",
        "504",
        "599",
        "transient",
        "unreachable",
        "connection reset",
    ):
        if retry_kw in msg:
            return True
    return False


def is_already_exists_reason(reason: str | None) -> bool:
    msg = str(reason or "")
    return ("已全部存在" in msg) or ("已存在" in msg) or ("already_exists" in msg.lower())


class SyncEngine:
    """实现三平台映射重建、组合品展开、轮询捕获、双保险回声抑制、按仓/店合批广播、504/中断恢复、全量校准与每日白名单对账。"""

    def __init__(self, db: Database, gw: GatewayClient, role: str = "prod") -> None:
        self.db = db
        self.gw = gw
        self.role = (role or "prod").strip().lower()
        self._engine_lock = threading.RLock()
        self.recover_in_flight()

    # --- 环境变量与角色动态读取 ---
    @property
    def is_dev_role(self) -> bool:
        env_role = os.environ.get("OMNISYNC_ROLE")
        eff = (env_role if env_role is not None else self.role).strip().lower()
        return eff == "dev"

    @property
    def poll_max_flows(self) -> int:
        return int(os.environ.get("OMNISYNC_POLL_MAX_FLOWS", "200") or "200")

    @property
    def safety_lag_sec(self) -> int:
        return int(os.environ.get("OMNISYNC_SAFETY_LAG_SEC", "120") or "120")

    @property
    def swiftc_lookback_sec(self) -> int:
        return int(os.environ.get("OMNISYNC_SWIFTC_LOOKBACK_SEC", "1800") or "1800")

    @property
    def mapping_removal_threshold(self) -> int:
        return int(os.environ.get("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", "20") or "20")

    @property
    def wl_daily_add_cap(self) -> int:
        return int(os.environ.get("OMNISYNC_WL_DAILY_ADD_CAP", "30") or "30")

    @property
    def wl_shrink_pct(self) -> float:
        return float(os.environ.get("OMNISYNC_WL_SHRINK_PCT", "0.05") or "0.05")

    # --- 启动自愈与未知回执对账 ---
    def recover_in_flight(self, now_iso: str | None = None) -> dict[str, int]:
        """服务启动或作业执行前收敛任何 in_flight / running 在途写明细，核对上游是否已实际生效，以及修复任何头表与明细计数撕裂。"""
        now = now_iso or utc_now_iso()
        with self._engine_lock, self.db._lock:
            conn = self.db.connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM task_items WHERE status IN ('in_flight', 'running', 'inflight') ORDER BY item_id ASC"
                ).fetchall()
                affected_tasks: set[str] = set()
                recovered = 0
                for row in rows:
                    item = dict(row)
                    affected_tasks.add(item["task_id"])
                    if not self.is_dev_role and self._check_upstream_applied(item, now):
                        conn.execute(
                            "UPDATE task_items SET status = 'success', reason = 'recovered_from_in_flight_applied', updated_at = ? WHERE item_id = ?",
                            (now, item["item_id"]),
                        )
                        self._ensure_write_ledger(conn, item, dry_run=0, now_iso=now)
                    else:
                        # 未生效的在途明细：若属于 broadcast 且任务未终结，可置为 queued 让 broadcaster 无缝补写，或置为 failed 供 retry
                        t_row = conn.execute("SELECT type, status FROM tasks WHERE task_id = ?", (item["task_id"],)).fetchone()
                        if t_row and t_row["type"] == "broadcast" and t_row["status"] in ("queued", "running", "in_flight"):
                            conn.execute(
                                "UPDATE task_items SET status = 'queued', reason = 'recovered_in_flight_requeued', updated_at = ? WHERE item_id = ?",
                                (now, item["item_id"]),
                            )
                        else:
                            conn.execute(
                                "UPDATE task_items SET status = 'failed', reason = 'interrupted_in_flight_not_applied', updated_at = ? WHERE item_id = ?",
                                (now, item["item_id"]),
                            )
                    recovered += 1

                # 同时检查所有 tasks 是否存在表头计数与 task_items 明细不一致的情况并予以收敛
                all_tids = [r["task_id"] for r in conn.execute("SELECT task_id FROM tasks").fetchall()]
                for tid in all_tids:
                    self._recompute_task_summary(conn, tid, now)
                conn.commit()
                return {"recovered": recovered}
            finally:
                conn.close()

    def _check_upstream_applied(self, item: dict[str, Any], now_iso: str) -> bool:
        """核对 HTTP 504/超时或进程中断的写意图是否已在上游生效。"""
        if self.is_dev_role:
            return False
        platform = item["platform"]
        barcode = item["barcode"]
        sku_id = item["sku_id"]
        target_qty = item["target_qty"]
        pre_qty = item["pre_qty"]
        delta = int(item["delta"] or 0)
        intent_ts = normalize_iso_utc(item.get("intent_ts") or item.get("created_at") or "1970-01-01T00:00:00Z")

        try:
            if platform == "riverb":
                wh = item["warehouse_code"] or item["store_code"]
                if target_qty is not None:
                    res = self.gw.riverb_read_stock(wh, [sku_id] if sku_id else [])
                    for it in res.get("items") or []:
                        if it.get("sku_id") == sku_id or it.get("barcode") == barcode:
                            cur_qty = clamp_and_round_riverb_qty(it.get("qty", 0))
                            if cur_qty == int(target_qty) and (pre_qty is None or int(pre_qty) != int(target_qty)):
                                return True
                end_ts = format_iso_utc(parse_iso_utc(now_iso) + timedelta(seconds=60))
                f_res = self.gw.riverb_poll_flows(wh, intent_ts, end_ts, page=1, page_size=50)
                for f in f_res.get("flows") or []:
                    if (f.get("barcode") == barcode or f.get("sku_id") == sku_id) and self._is_echo_flow("riverb", f):
                        return True
                return False

            elif platform == "swiftc":
                st = item["store_code"]
                if target_qty is not None:
                    res = self.gw.swiftc_bulk_read(st, [sku_id] if sku_id else [], page_size=50)
                    for it in res.get("items") or []:
                        if it.get("sku_id") == sku_id or it.get("barcode") == barcode:
                            cur_qty = int(round(float(it.get("qty", 0))))
                            if cur_qty == int(target_qty) and (pre_qty is None or int(pre_qty) != int(target_qty)):
                                return True
                start_d = intent_ts[:10] if len(intent_ts) >= 10 else "1970-01-01"
                end_d = normalize_iso_utc(now_iso)[:10] if len(now_iso) >= 10 else start_d
                f_res = self.gw.swiftc_poll_flows([st], start_d, end_d, page=1, page_size=50)
                for f in f_res.get("flows") or []:
                    if f.get("store_code") == st and (f.get("barcode") == barcode or f.get("sku_id") == sku_id):
                        if self._is_echo_flow("swiftc", f):
                            return True
                return False

            elif platform == "cloudx":
                st = item["store_code"]
                end_ts = format_iso_utc(parse_iso_utc(now_iso) + timedelta(seconds=60))
                f_res = self.gw.cloudx_poll_flows([st], intent_ts, end_ts, page=1, page_size=50)
                for f in f_res.get("flows") or []:
                    if f.get("store_code") == st and (f.get("barcode") == barcode or f.get("sku_id") == sku_id):
                        if self._is_echo_flow("cloudx", f):
                            return True
                if pre_qty is not None:
                    res = self.gw.cloudx_read_stock(st)
                    for it in res.get("items") or []:
                        if it.get("sku_id") == sku_id or it.get("barcode") == barcode:
                            cur_qty = int(round(float(it.get("qty", 0))))
                            if cur_qty == int(pre_qty) + delta and delta != 0:
                                return True
                return False
        except Exception:
            return False
        return False

    def _ensure_write_ledger(
        self,
        conn: sqlite3.Connection,
        item: dict[str, Any],
        dry_run: int,
        now_iso: str,
    ) -> None:
        item_id = item.get("item_id")
        if item_id is not None:
            existing = conn.execute(
                "SELECT id FROM write_ledger WHERE item_id = ?",
                (item_id,),
            ).fetchone()
            if existing is not None:
                return
        target_code = (item.get("warehouse_code") or item.get("store_code")) if item["platform"] == "riverb" else item["store_code"]
        conn.execute(
            """
            INSERT INTO write_ledger(platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, item_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                item["platform"],
                target_code,
                item["barcode"],
                item.get("delta"),
                item.get("target_qty"),
                int(dry_run),
                item.get("task_id"),
                item_id,
                now_iso,
            ),
        )

    # --- 告警辅助 ---
    def _upsert_alert(
        self,
        conn: sqlite3.Connection,
        *,
        ack_key: str,
        ack_revision: str,
        severity: str,
        title: str,
        message: str,
        count: int,
        now_iso: str,
    ) -> None:
        cur_alert = conn.execute(
            "SELECT ack_revision, acked_revision FROM attention_alerts WHERE ack_key = ?",
            (ack_key,),
        ).fetchone()
        acked_rev = cur_alert["acked_revision"] if cur_alert else None
        conn.execute(
            """
            INSERT INTO attention_alerts(ack_key, ack_revision, severity, title, message, count, acked_revision, active, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(ack_key) DO UPDATE SET
                ack_revision = excluded.ack_revision,
                severity = excluded.severity,
                title = excluded.title,
                message = excluded.message,
                count = excluded.count,
                active = 1,
                updated_at = excluded.updated_at
            """,
            (ack_key, ack_revision[:12], severity, title, message, int(count), acked_rev, now_iso),
        )

    def _clear_alert(self, conn: sqlite3.Connection, ack_key: str, now_iso: str) -> None:
        conn.execute(
            "UPDATE attention_alerts SET active = 0, updated_at = ? WHERE ack_key = ?",
            (now_iso, ack_key),
        )

    # --- 配置与拓扑读写 ---
    def get_config(self, conn: sqlite3.Connection) -> dict[str, Any]:
        rows = conn.execute("SELECT key, value FROM sys_config").fetchall()
        kv = {r["key"]: r["value"] for r in rows}
        return {
            "broadcast_mode": kv.get("broadcast_mode", "strict"),
            "dry_run": kv.get("dry_run", "false").lower() == "true",
        }

    def get_allowlist_set(self, conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute("SELECT barcode FROM write_allowlist").fetchall()
        return {r["barcode"] for r in rows}

    def get_active_targets(self, conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
        """获取按平台和写入目标去重后的活跃门店/仓（排除 excluded=true）。"""
        rows = conn.execute(
            "SELECT * FROM store_groups WHERE excluded = 0 ORDER BY is_base DESC, store_code ASC"
        ).fetchall()
        result: dict[str, list[dict[str, Any]]] = {"cloudx": [], "riverb": [], "swiftc": []}
        seen_riverb_targets: set[str] = set()
        seen_cloudx_stores: set[str] = set()
        seen_swiftc_stores: set[str] = set()

        for r in rows:
            plat = r["platform"]
            st_code = r["store_code"]
            wh_code = r["warehouse_code"]
            if plat == "riverb":
                target_code = wh_code if wh_code else st_code
                if target_code in seen_riverb_targets:
                    continue
                seen_riverb_targets.add(target_code)
                result["riverb"].append(
                    {
                        "store_code": st_code,
                        "warehouse_code": wh_code,
                        "target_code": target_code,
                        "is_base": bool(r["is_base"]),
                    }
                )
            elif plat == "cloudx":
                if st_code in seen_cloudx_stores:
                    continue
                seen_cloudx_stores.add(st_code)
                result["cloudx"].append(
                    {
                        "store_code": st_code,
                        "warehouse_code": wh_code,
                        "target_code": st_code,
                        "is_base": False,
                    }
                )
            elif plat == "swiftc":
                if st_code in seen_swiftc_stores:
                    continue
                seen_swiftc_stores.add(st_code)
                result["swiftc"].append(
                    {
                        "store_code": st_code,
                        "warehouse_code": wh_code,
                        "target_code": st_code,
                        "is_base": False,
                    }
                )
        return result

    # --- Job 调度入口 ---
    def run_job(
        self,
        job_id: str,
        *,
        trigger: str = "manual",
        budget_sec: float | None = None,
        force: bool = False,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        if job_id not in VALID_JOBS:
            raise KeyError(f"Unknown job_id: {job_id}")
        now = normalize_iso_utc(now_iso) if now_iso else utc_now_iso()
        with self._engine_lock:
            with self.db._lock:
                conn = self.db.connect()
                try:
                    st_row = conn.execute("SELECT enabled FROM job_states WHERE job_id = ?", (job_id,)).fetchone()
                    enabled = bool(st_row["enabled"]) if st_row else True
                finally:
                    conn.close()

            if not enabled and trigger == "schedule" and not force:
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "paused",
                    "job_id": job_id,
                    "status": "skipped",
                    "message": "Job is paused for scheduled trigger",
                    "stats": {},
                }

            status = "ok"
            try:
                if job_id == "mapping_rebuild":
                    stats, msg = self._job_mapping_rebuild(now)
                elif job_id == "combo_refresh":
                    stats, msg = self._job_combo_refresh(now)
                elif job_id == "poll_capture":
                    stats, msg = self._job_poll_capture(now, trigger=trigger)
                elif job_id == "broadcaster":
                    stats, msg = self._job_broadcaster(now, trigger=trigger)
                elif job_id == "full_calibration":
                    stats, msg = self._job_full_calibration(now, trigger=trigger, budget_sec=budget_sec)
                elif job_id == "whitelist_daily":
                    stats, msg, status = self._job_whitelist_daily(now, trigger=trigger)
                else:
                    raise KeyError(job_id)
            except Exception as e:
                status = "failed"
                msg = f"{type(e).__name__}: {e}"
                stats = {"error": msg}

            # INC-06: 干净替换 stats_json（绝不合并历史旧字典残留的 budgetHit 等脏键！）
            # 但当 whitelist_daily 为 skipped 时，若之前未运行或保留最新跳过状态，直接以本次 stats 落盘
            with self.db._lock:
                conn = self.db.connect()
                try:
                    conn.execute(
                        """
                        INSERT INTO job_states(job_id, enabled, last_status, last_run_at, last_message, stats_json)
                        VALUES (?, 1, ?, ?, ?, ?)
                        ON CONFLICT(job_id) DO UPDATE SET
                            last_status = excluded.last_status,
                            last_run_at = excluded.last_run_at,
                            last_message = excluded.last_message,
                            stats_json = excluded.stats_json
                        """,
                        (job_id, status, now, msg, json.dumps(stats, ensure_ascii=False)),
                    )
                    conn.commit()
                finally:
                    conn.close()

            out: dict[str, Any] = {
                "job_id": job_id,
                "status": status,
                "message": msg,
                "stats": stats,
            }
            if status == "skipped":
                out["ok"] = True
                out["skipped"] = True
                out["reason"] = stats.get("reason", msg)
            return out

    # --- Job 1: mapping_rebuild ---
    def _job_mapping_rebuild(self, now_iso: str) -> tuple[dict[str, Any], str]:
        rb_res = self.gw.riverb_export_tagged()
        sc_res = self.gw.swiftc_export_tagged()
        cx_res = self.gw.cloudx_export_catalog()

        rb_items = {str(it["barcode"]).strip(): it for it in (rb_res.get("items") or []) if it.get("barcode")}
        sc_items = {str(it["barcode"]).strip(): it for it in (sc_res.get("items") or []) if it.get("barcode")}
        cx_items = {str(it["barcode"]).strip(): it for it in (cx_res.get("items") or []) if it.get("barcode")}

        union_barcodes = sorted(set(rb_items.keys()) | set(sc_items.keys()))
        new_set = set(union_barcodes)

        with self.db._lock:
            conn = self.db.connect()
            try:
                old_rows = conn.execute("SELECT barcode FROM sku_mapping").fetchall()
                old_set = {r["barcode"] for r in old_rows}

                added_barcodes = sorted(new_set - old_set)
                removed_barcodes = sorted(old_set - new_set)

                for bc in removed_barcodes:
                    conn.execute("DELETE FROM sku_mapping WHERE barcode = ?", (bc,))

                riverb_tagged_cnt = 0
                swiftc_tagged_cnt = 0
                all_three_cnt = 0
                combo_parents_cnt = 0

                for bc in union_barcodes:
                    rb = rb_items.get(bc)
                    sc = sc_items.get(bc)
                    cx = cx_items.get(bc)

                    rb_sku = str(rb["sku_id"]).strip() if rb and rb.get("sku_id") else None
                    sc_sku = str(sc["sku_id"]).strip() if sc and sc.get("sku_id") else None
                    sc_spu = str(sc["spu_id"]).strip() if sc and sc.get("spu_id") else None
                    cx_sku = str(cx["sku_id"]).strip() if cx and cx.get("sku_id") else None

                    name = (
                        (rb.get("name") if rb else None)
                        or (sc.get("name") if sc else None)
                        or (cx.get("name") if cx else None)
                        or ""
                    )
                    is_combo_parent = 1 if (rb and rb.get("is_combo_parent")) else 0
                    if is_combo_parent:
                        combo_parents_cnt += 1
                    rb_tag = 1 if rb is not None else 0
                    sc_tag = 1 if sc is not None else 0

                    if rb_tag:
                        riverb_tagged_cnt += 1
                    if sc_tag:
                        swiftc_tagged_cnt += 1
                    if rb_sku and sc_sku and cx_sku:
                        all_three_cnt += 1

                    conn.execute(
                        """
                        INSERT INTO sku_mapping(
                            barcode, name, cloudx_sku, riverb_sku, swiftc_sku, swiftc_spu,
                            riverb_tagged, swiftc_tagged, is_combo_parent, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(barcode) DO UPDATE SET
                            name = excluded.name,
                            cloudx_sku = excluded.cloudx_sku,
                            riverb_sku = excluded.riverb_sku,
                            swiftc_sku = excluded.swiftc_sku,
                            swiftc_spu = excluded.swiftc_spu,
                            riverb_tagged = excluded.riverb_tagged,
                            swiftc_tagged = excluded.swiftc_tagged,
                            is_combo_parent = excluded.is_combo_parent,
                            updated_at = excluded.updated_at
                        """,
                        (bc, name, cx_sku, rb_sku, sc_sku, sc_spu, rb_tag, sc_tag, is_combo_parent, now_iso),
                    )

                threshold = self.mapping_removal_threshold
                removed_cnt = len(removed_barcodes)
                ack_key = "mapping-removal-spike"
                if removed_cnt > threshold:
                    digest = hashlib.sha256(",".join(removed_barcodes).encode("utf-8")).hexdigest()[:12]
                    self._upsert_alert(
                        conn,
                        ack_key=ack_key,
                        ack_revision=digest,
                        severity="high",
                        title="映射商品单次大量移出告警",
                        message=f"本次映射重建移出 {removed_cnt} 个商品（超过阈值 {threshold}）",
                        count=removed_cnt,
                        now_iso=now_iso,
                    )
                else:
                    self._clear_alert(conn, ack_key, now_iso)

                conn.commit()
            finally:
                conn.close()

        try:
            self._job_combo_refresh(now_iso)
        except Exception:
            pass

        stats = {
            "total": len(union_barcodes),
            "riverbTagged": riverb_tagged_cnt,
            "swiftcTagged": swiftc_tagged_cnt,
            "allThree": all_three_cnt,
            "comboParents": combo_parents_cnt,
            "added": len(added_barcodes),
            "removed": len(removed_barcodes),
        }
        return stats, f"Rebuilt SKU mapping: total={len(union_barcodes)}, added={len(added_barcodes)}, removed={len(removed_barcodes)}"

    # --- Job 2: combo_refresh ---
    def _job_combo_refresh(self, now_iso: str) -> tuple[dict[str, Any], str]:
        res = self.gw.riverb_export_combo_relations()
        relations = res.get("relations") or []
        with self.db._lock:
            conn = self.db.connect()
            try:
                conn.execute("DELETE FROM combo_relations")
                parent_barcodes: set[str] = set()
                for rel in relations:
                    p_bc = str(rel["parent_barcode"]).strip()
                    p_sku = str(rel.get("parent_sku") or "").strip()
                    c_bc = str(rel["child_barcode"]).strip()
                    c_sku = str(rel.get("child_sku") or "").strip()
                    ratio = int(rel.get("ratio", 1))
                    parent_barcodes.add(p_bc)
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO combo_relations(parent_barcode, parent_sku, child_barcode, child_sku, ratio)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (p_bc, p_sku, c_bc, c_sku, ratio),
                    )
                if parent_barcodes:
                    for p_bc in parent_barcodes:
                        conn.execute(
                            "UPDATE sku_mapping SET is_combo_parent = 1 WHERE barcode = ?",
                            (p_bc,),
                        )
                conn.commit()
            finally:
                conn.close()
        stats = {"relations": len(relations), "parents": len(parent_barcodes)}
        return stats, f"Refreshed {len(relations)} combo relations"

    # --- Job 6: whitelist_daily（INC-04 每日白名单自动对账 + 萎缩熔断 + 回读校验） ---
    def _job_whitelist_daily(self, now_iso: str, trigger: str = "manual") -> tuple[dict[str, Any], str, str]:
        today_str = normalize_iso_utc(now_iso)[:10]
        add_cap = self.wl_daily_add_cap
        shrink_pct = self.wl_shrink_pct

        with self.db._lock:
            conn = self.db.connect()
            try:
                # 1. 前置门禁：仅在当晨（同一 UTC 自然日）mapping_rebuild 已成功运行的前提下执行
                mr_row = conn.execute(
                    "SELECT last_status, last_run_at FROM job_states WHERE job_id = 'mapping_rebuild'"
                ).fetchone()
                mr_ok = False
                if mr_row and mr_row["last_status"] == "ok" and mr_row["last_run_at"]:
                    mr_date = normalize_iso_utc(mr_row["last_run_at"])[:10]
                    if mr_date == today_str:
                        mr_ok = True
                if not mr_ok:
                    wl_cnt = conn.execute("SELECT COUNT(*) as c FROM write_allowlist").fetchone()["c"]
                    skip_stats = {
                        "reason": "mapping_rebuild_not_ok_today",
                        "added": 0,
                        "removed": 0,
                        "backlog": 0,
                        "scopeSize": 0,
                        "qualifiedPool": 0,
                        "currentCount": int(wl_cnt),
                        "shrinkTriggered": False,
                    }
                    return skip_stats, "Skipped whitelist_daily: mapping_rebuild has not succeeded today", "skipped"

                # 2. 计算当前有效同步范围（非组合父、且至少具备一个平台映射）
                scope_rows = conn.execute(
                    """
                    SELECT barcode FROM sku_mapping
                    WHERE is_combo_parent = 0
                      AND (
                        (cloudx_sku IS NOT NULL AND cloudx_sku != '')
                        OR (riverb_sku IS NOT NULL AND riverb_sku != '')
                        OR (swiftc_sku IS NOT NULL AND swiftc_sku != '')
                      )
                    """
                ).fetchall()
                scope_set = {r["barcode"] for r in scope_rows}
                scope_size = len(scope_set)

                # 3. 剔除近 7 个自然日内发生过真实库存写入失败的商品（排除 "已存在" 类伪失败及 dry_run=1）
                today_d = date.fromisoformat(today_str)
                cutoff_7d_str = (today_d - timedelta(days=7)).isoformat()
                fail_rows = conn.execute(
                    """
                    SELECT barcode, reason, created_at FROM task_items
                    WHERE status = 'failed' AND dry_run = 0
                    """
                ).fetchall()
                failed_7d: set[str] = set()
                for fr in fail_rows:
                    c_date = normalize_iso_utc(fr["created_at"])[:10] if fr["created_at"] else ""
                    if c_date >= cutoff_7d_str and not is_already_exists_reason(fr["reason"]):
                        failed_7d.add(fr["barcode"])

                qualified_pool = scope_set - failed_7d

                # 4. 读取当前白名单、待移除记录与健康基线（并做内存备份以支持异常自动回滚）
                cur_wl_rows = conn.execute("SELECT barcode, added_at, operator FROM write_allowlist ORDER BY barcode ASC").fetchall()
                backup_wl = [(r["barcode"], r["added_at"], r["operator"]) for r in cur_wl_rows]
                current_wl = {r["barcode"] for r in cur_wl_rows}

                cur_pend_rows = conn.execute("SELECT barcode, first_seen_date, updated_at FROM wl_pending_removals").fetchall()
                backup_pending = [(r["barcode"], r["first_seen_date"], r["updated_at"]) for r in cur_pend_rows]
                pending_map: dict[str, str] = {r["barcode"]: r["first_seen_date"] for r in cur_pend_rows}

                base_row = conn.execute("SELECT value FROM sys_meta WHERE key = 'wl_scope_baseline'").fetchone()
                prev_baseline = int(base_row["value"]) if (base_row and str(base_row["value"]).isdigit()) else None

                # 5. 范围异常萎缩熔断判定
                shrink_triggered = False
                if prev_baseline is not None and prev_baseline > 0:
                    if scope_size < prev_baseline * (1.0 - shrink_pct):
                        shrink_triggered = True

                # 6. 超范围商品延迟清理（仅针对 current_wl - scope_set，绝不拿 qualified_pool 当移除基准！）
                # 任何已回归 scope_set 的商品，必须立即从待移除池撤销！
                out_of_scope_wl = current_wl - scope_set
                removed_barcodes: list[str] = []
                new_pending: dict[str, str] = {}

                if not shrink_triggered:
                    for bc in sorted(out_of_scope_wl):
                        first_seen = pending_map.get(bc)
                        if first_seen and first_seen < today_str:
                            # 跨自然日连续两晚不在有效同步范围内 -> 确认移除
                            removed_barcodes.append(bc)
                        else:
                            new_pending[bc] = first_seen or today_str
                    # 健康水位：更新健康基线并撤销 wl-scope-shrink 告警
                    conn.execute(
                        "INSERT OR REPLACE INTO sys_meta(key, value) VALUES ('wl_scope_baseline', ?)",
                        (str(scope_size),),
                    )
                    self._clear_alert(conn, "wl-scope-shrink", now_iso)
                else:
                    # 萎缩熔断期间：暂停一切移除动作，严禁覆写污染 wl_scope_baseline！
                    # 但对于已回归 scope_set 的商品仍清除待移除标记
                    for bc, fs in pending_map.items():
                        if bc in out_of_scope_wl:
                            new_pending[bc] = fs
                    rev_raw = f"baseline:{prev_baseline}->scope:{scope_size}"
                    digest = hashlib.sha256(rev_raw.encode("utf-8")).hexdigest()[:12]
                    self._upsert_alert(
                        conn,
                        ack_key="wl-scope-shrink",
                        ack_revision=digest,
                        severity="high",
                        title="白名单同步范围异常萎缩熔断",
                        message=f"当晨有效同步范围 {scope_size} 较健康基线 {prev_baseline} 缩水超过 {shrink_pct*100:.1f}%，已暂停白名单移除",
                        count=max(0, (prev_baseline or 0) - scope_size),
                        now_iso=now_iso,
                    )

                # 7. 每日增量扩流（不受萎缩熔断阻碍）
                add_candidates = sorted(qualified_pool - current_wl)
                added_barcodes = add_candidates[:add_cap]
                backlog_count = max(0, len(add_candidates) - len(added_barcodes))

                expected_final_set = (current_wl - set(removed_barcodes)) | set(added_barcodes)
                expected_final_list = sorted(expected_final_set)

                # 8. 落盘与回读一致性校验（失败自动回滚至备份）
                try:
                    for bc in removed_barcodes:
                        conn.execute("DELETE FROM write_allowlist WHERE barcode = ?", (bc,))
                    for bc in added_barcodes:
                        conn.execute(
                            "INSERT OR REPLACE INTO write_allowlist(barcode, added_at, operator) VALUES (?, ?, 'whitelist_daily')",
                            (bc, now_iso),
                        )
                    conn.execute("DELETE FROM wl_pending_removals")
                    for bc, fs in sorted(new_pending.items()):
                        conn.execute(
                            "INSERT INTO wl_pending_removals(barcode, first_seen_date, updated_at) VALUES (?, ?, ?)",
                            (bc, fs, now_iso),
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO sys_meta(key, value) VALUES ('allowlist_updated_at', ?)",
                        (now_iso,),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO sys_meta(key, value) VALUES ('allowlist_operator', 'whitelist_daily')",
                    )

                    # 回读校验
                    readback_rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC").fetchall()
                    readback_list = [r["barcode"] for r in readback_rows]
                    if readback_list != expected_final_list:
                        raise RuntimeError(
                            f"Allowlist readback mismatch: expected {len(expected_final_list)}, got {len(readback_list)}"
                        )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    conn.execute("DELETE FROM write_allowlist")
                    for bc, ad_at, op in backup_wl:
                        conn.execute(
                            "INSERT INTO write_allowlist(barcode, added_at, operator) VALUES (?, ?, ?)",
                            (bc, ad_at, op),
                        )
                    conn.execute("DELETE FROM wl_pending_removals")
                    for bc, fs, up_at in backup_pending:
                        conn.execute(
                            "INSERT INTO wl_pending_removals(barcode, first_seen_date, updated_at) VALUES (?, ?, ?)",
                            (bc, fs, up_at),
                        )
                    conn.commit()
                    raise

                stats = {
                    "added": len(added_barcodes),
                    "removed": len(removed_barcodes),
                    "backlog": backlog_count,
                    "scopeSize": scope_size,
                    "qualifiedPool": len(qualified_pool),
                    "currentCount": len(readback_list),
                    "pendingCount": len(new_pending),
                    "shrinkTriggered": shrink_triggered,
                }
                return (
                    stats,
                    f"whitelist_daily ok: added={len(added_barcodes)}, removed={len(removed_barcodes)}, current={len(readback_list)}",
                    "ok",
                )
            finally:
                conn.close()

    # --- 回声与来源过滤判定 ---
    @staticmethod
    def _is_echo_flow(platform: str, flow: dict[str, Any]) -> bool:
        """第一道防线：平台特征标记识别我方回声。"""
        if platform == "cloudx":
            remark = str(flow.get("remark") or "")
            operator = str(flow.get("operator") or "")
            if "OMNISYNC:" in remark or operator == "omnisync_bot":
                return True
            return False
        elif platform == "riverb":
            operator = str(flow.get("operator") or "")
            reason = str(flow.get("reason") or "")
            if operator == "omnisync_bot" and ("OMNISYNC:" in reason or "omnisync" in reason.lower()):
                return True
            return False
        elif platform == "swiftc":
            operator = str(flow.get("operator") or "")
            op_uid = flow.get("operator_uid")
            try:
                op_uid_int = int(op_uid) if op_uid is not None else -1
            except Exception:
                op_uid_int = -1
            try:
                ft_int = int(flow.get("flow_type"))
            except Exception:
                ft_int = -1
            if (operator == "omnisync_bot" or op_uid_int == 90001) and ft_int in (151, 203, 253):
                return True
            return False
        return False

    def _consume_matching_write_ledger(
        self,
        conn: sqlite3.Connection,
        platform: str,
        target_code: str,
        barcode: str,
        delta: int,
        flow: dict[str, Any],
    ) -> bool:
        """第二道防线：当渠道代理剥离操作人/备注特征时，匹配未消费的真写台账（dry_run=0 且 consumed=0）单次消费。"""
        rows = conn.execute(
            """
            SELECT id, delta, target_qty FROM write_ledger
            WHERE platform = ? AND target_code = ? AND barcode = ? AND dry_run = 0 AND consumed = 0
            ORDER BY id ASC
            """,
            (platform, target_code, barcode),
        ).fetchall()
        if not rows:
            return False

        for r in rows:
            ledger_delta = r["delta"]
            ledger_target = r["target_qty"]
            if ledger_delta is not None and int(ledger_delta) == int(delta):
                conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (r["id"],))
                return True
            if ledger_target is not None and flow.get("stock") is not None:
                try:
                    if int(flow["stock"]) == int(ledger_target):
                        conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (r["id"],))
                        return True
                except Exception:
                    pass
        return False

    @staticmethod
    def _extract_flow_delta_and_eligibility(
        platform: str,
        flow: dict[str, Any],
        broadcast_mode: str,
    ) -> tuple[int, bool, str]:
        """解析流水增减方向与金额，并依据 strict/legacy 模式判断是否具备广播资格。"""
        if platform == "cloudx":
            op_type = str(flow.get("operate_type") or "").strip()
            try:
                cnt = abs(int(flow.get("moving_cnt") or 0))
            except Exception:
                return 0, False, "invalid_moving_cnt"
            if cnt == 0:
                return 0, False, "zero_delta"

            if op_type in ("SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"):
                delta = -cnt
            elif op_type in ("SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"):
                delta = cnt
            else:
                return 0, False, f"ignored_operate_type:{op_type}"

            is_system_sale = op_type in ("SALE_OUT", "SALE_REFUND")
            remark = str(flow.get("remark") or "")
            is_tagged_manual = "需要同步" in remark

            if broadcast_mode == "strict":
                if is_system_sale or is_tagged_manual:
                    return delta, True, "ok"
                return delta, False, "filtered_by_strict_mode"
            else:
                return delta, True, "ok"

        elif platform == "riverb":
            biz_type = str(flow.get("biz_type") or "").strip()
            try:
                delta = int(flow.get("change_qty") or 0)
            except Exception:
                return 0, False, "invalid_change_qty"
            if delta == 0:
                return 0, False, "zero_delta"

            if biz_type not in ("ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST"):
                return 0, False, f"ignored_biz_type:{biz_type}"

            is_system_sale = biz_type in ("ORDER_SALE", "ORDER_REFUND")
            operator = str(flow.get("operator") or "").strip()
            is_tagged_manual = (biz_type == "MANUAL_ADJUST") and (operator == "ai_sync")

            if broadcast_mode == "strict":
                if is_system_sale or is_tagged_manual:
                    return delta, True, "ok"
                return delta, False, "filtered_by_strict_mode"
            else:
                return delta, True, "ok"

        elif platform == "swiftc":
            try:
                ft = int(flow.get("flow_type"))
            except Exception:
                return 0, False, "invalid_flow_type"
            try:
                delta = int(flow.get("change_num") or 0)
            except Exception:
                return 0, False, "invalid_change_num"
            if delta == 0:
                return 0, False, "zero_delta"

            if ft not in (1, 2, 101, 151, 203, 253):
                return 0, False, f"ignored_flow_type:{ft}"

            is_system_sale = ft in (1, 2)
            operator = str(flow.get("operator") or "").strip()
            op_uid = flow.get("operator_uid")
            try:
                op_uid_int = int(op_uid) if op_uid is not None else -1
            except Exception:
                op_uid_int = -1
            is_tagged_manual = (operator == "ai_sync") or (op_uid_int == 80001)

            if broadcast_mode == "strict":
                if is_system_sale or is_tagged_manual:
                    return delta, True, "ok"
                return delta, False, "filtered_by_strict_mode"
            else:
                return delta, True, "ok"

        return 0, False, "unknown_platform"

    # --- Job 3: poll_capture（INC-01 回声不占配额、跨天分段收窄 end_date、同秒洪峰突破死锁、时区归一化） ---
    def _job_poll_capture(self, now_iso: str, trigger: str = "manual") -> tuple[dict[str, Any], str]:
        now_dt = parse_iso_utc(now_iso)
        hard_end_dt = now_dt - timedelta(seconds=self.safety_lag_sec)
        hard_end_iso = format_iso_utc(hard_end_dt)
        max_flows = self.poll_max_flows

        with self.db._lock:
            conn = self.db.connect()
            try:
                cfg = self.get_config(conn)
                broadcast_mode = cfg["broadcast_mode"]
                dry_run_cfg = cfg["dry_run"]
                allowlist = self.get_allowlist_set(conn)
                active_targets = self.get_active_targets(conn)
                cursors = {
                    r["cursor_key"]: normalize_iso_utc(r["last_ts"])
                    for r in conn.execute("SELECT cursor_key, last_ts FROM poll_cursors").fetchall()
                }
                seen_in_db: dict[str, set[str]] = {"cloudx": set(), "riverb": set(), "swiftc": set()}
                for r in conn.execute("SELECT platform, flow_id FROM flow_seen").fetchall():
                    if r["platform"] in seen_in_db:
                        seen_in_db[r["platform"]].add(r["flow_id"])

                mappings = {
                    r["barcode"]: dict(r)
                    for r in conn.execute("SELECT * FROM sku_mapping").fetchall()
                }
                sku_to_barcode: dict[tuple[str, str], str] = {}
                for bc, m in mappings.items():
                    if m.get("cloudx_sku"):
                        sku_to_barcode[("cloudx", m["cloudx_sku"])] = bc
                    if m.get("riverb_sku"):
                        sku_to_barcode[("riverb", m["riverb_sku"])] = bc
                    if m.get("swiftc_sku"):
                        sku_to_barcode[("swiftc", m["swiftc_sku"])] = bc

                combo_rows = conn.execute("SELECT * FROM combo_relations").fetchall()
                combo_map: dict[str, list[dict[str, Any]]] = {}
                for cr in combo_rows:
                    combo_map.setdefault(cr["parent_barcode"], []).append(dict(cr))
            finally:
                conn.close()

        default_start_iso = format_iso_utc(hard_end_dt - timedelta(hours=24))
        captured_flows: list[tuple[str, str, dict[str, Any]]] = []
        new_cursors: dict[str, str] = {}
        echo_skipped_total = 0
        deduped_total = 0
        swiftc_flow_capped = False

        # 1. 轮询云象 cloudx
        cx_stores = [t["store_code"] for t in active_targets["cloudx"]]
        if cx_stores:
            ckey = "cloudx"
            prev_cursor = cursors.get(ckey)
            start_ts = prev_cursor if prev_cursor else default_start_iso
            if start_ts > hard_end_iso:
                start_ts = hard_end_iso
            page = 1
            non_echo_count = 0
            max_seen_ts = prev_cursor or start_ts
            while non_echo_count < max_flows:
                res = self.gw.cloudx_poll_flows(cx_stores, start_ts, hard_end_iso, page=page, page_size=50)
                flows = res.get("flows") or []
                for f in flows:
                    if f.get("store_code") not in cx_stores:
                        continue
                    f_ts = normalize_iso_utc(f.get("created_at"))
                    if f_ts:
                        f["created_at"] = f_ts
                    if f_ts and f_ts > hard_end_iso:
                        continue
                    if f_ts and f_ts > max_seen_ts:
                        max_seen_ts = f_ts
                    fid = str(f.get("flow_id") or "").strip()
                    if fid and fid in seen_in_db["cloudx"]:
                        deduped_total += 1
                        continue
                    if self._is_echo_flow("cloudx", f):
                        echo_skipped_total += 1
                        captured_flows.append(("cloudx", str(f.get("store_code")), f))
                        continue
                    captured_flows.append(("cloudx", str(f.get("store_code")), f))
                    non_echo_count += 1
                    if non_echo_count >= max_flows:
                        break
                if not res.get("has_more") or not flows or non_echo_count >= max_flows:
                    break
                page += 1
            cand_cursor = max(max_seen_ts, hard_end_iso)
            if cand_cursor > hard_end_iso:
                cand_cursor = hard_end_iso
            if prev_cursor and cand_cursor < prev_cursor:
                cand_cursor = prev_cursor
            new_cursors[ckey] = cand_cursor

        # 2. 轮询百川 riverb（按去重后的活跃 target_code 逐仓分页拉取）
        for t in active_targets["riverb"]:
            wh_code = t["target_code"]
            ckey = f"riverb:{wh_code}"
            prev_cursor = cursors.get(ckey)
            start_ts = prev_cursor if prev_cursor else default_start_iso
            if start_ts > hard_end_iso:
                start_ts = hard_end_iso
            page = 1
            non_echo_count = 0
            max_seen_ts = prev_cursor or start_ts
            while non_echo_count < max_flows:
                res = self.gw.riverb_poll_flows(wh_code, start_ts, hard_end_iso, page=page, page_size=50)
                flows = res.get("flows") or []
                for f in flows:
                    f_ts = normalize_iso_utc(f.get("created_at"))
                    if f_ts:
                        f["created_at"] = f_ts
                    if f_ts and f_ts > hard_end_iso:
                        continue
                    if f_ts and f_ts > max_seen_ts:
                        max_seen_ts = f_ts
                    fid = str(f.get("flow_id") or "").strip()
                    if fid and fid in seen_in_db["riverb"]:
                        deduped_total += 1
                        continue
                    if self._is_echo_flow("riverb", f):
                        echo_skipped_total += 1
                        captured_flows.append(("riverb", wh_code, f))
                        continue
                    captured_flows.append(("riverb", wh_code, f))
                    non_echo_count += 1
                    if non_echo_count >= max_flows:
                        break
                if not res.get("has_more") or not flows or non_echo_count >= max_flows:
                    break
                page += 1
            cand_cursor = max(max_seen_ts, hard_end_iso)
            if cand_cursor > hard_end_iso:
                cand_cursor = hard_end_iso
            if prev_cursor and cand_cursor < prev_cursor:
                cand_cursor = prev_cursor
            new_cursors[ckey] = cand_cursor

        # 3. 轮询捷通 swiftc（INC-01 核心热修：跨天收窄 end_date、回声不占 max_flows、同秒非回声封顶突破死锁）
        sc_stores = [t["store_code"] for t in active_targets["swiftc"]]
        if sc_stores:
            ckey = "swiftc"
            prev_cursor = cursors.get(ckey)
            if prev_cursor:
                cur_dt = parse_iso_utc(prev_cursor)
                if cur_dt > hard_end_dt:
                    cur_dt = hard_end_dt
                lookback_left_dt = cur_dt - timedelta(seconds=self.swiftc_lookback_sec)
            else:
                cur_dt = hard_end_dt
                lookback_left_dt = hard_end_dt - timedelta(hours=24)

            if lookback_left_dt > hard_end_dt:
                lookback_left_dt = hard_end_dt
            lookback_left_iso = format_iso_utc(lookback_left_dt)

            # 跨天分段推进：若游标停留在往日，先按游标所在 UTC 日期（或 +1 天分段窗口）收窄 end_date，
            # 绝不直接传几天后的 now_dt 日期导致从最新日期倒序空翻近百页！
            # 若分段日内无上限截断且尚未追到 hard_end_dt，可在单次轮询内按天向后推进直至追平或触发非回声封顶
            seg_base_dt = cur_dt
            current_prev_iso = prev_cursor or lookback_left_iso
            non_echo_count = 0

            while True:
                seg_left_dt = seg_base_dt - timedelta(seconds=self.swiftc_lookback_sec)
                if seg_left_dt < lookback_left_dt:
                    seg_left_dt = lookback_left_dt
                seg_left_iso = format_iso_utc(seg_left_dt)

                # 计算本段窗口上界：若 seg_base_dt 所在日期早于 hard_end_dt 所在日期，先以 seg_base_dt 当天 23:59:59Z 为段末
                seg_day_end_dt = datetime(
                    seg_base_dt.year, seg_base_dt.month, seg_base_dt.day, 23, 59, 59, tzinfo=timezone.utc
                )
                seg_end_dt = min(seg_day_end_dt, hard_end_dt)
                seg_end_iso = format_iso_utc(seg_end_dt)

                start_date = seg_left_iso[:10]
                end_date = seg_end_iso[:10]

                page = 1
                stop_early = False
                seg_capped = False
                oldest_non_echo_ts: str | None = None
                newest_non_echo_ts: str | None = None

                while not stop_early and not seg_capped:
                    res = self.gw.swiftc_poll_flows(sc_stores, start_date, end_date, page=page, page_size=50)
                    flows = res.get("flows") or []
                    if not flows:
                        break
                    for f in flows:
                        if f.get("store_code") not in sc_stores:
                            continue
                        f_ts = normalize_iso_utc(f.get("created_at"))
                        if f_ts:
                            f["created_at"] = f_ts
                        if f_ts and f_ts > seg_end_iso:
                            continue
                        if f_ts and f_ts < seg_left_iso:
                            stop_early = True
                            break

                        fid = str(f.get("flow_id") or "").strip()
                        if fid and fid in seen_in_db["swiftc"]:
                            deduped_total += 1
                            continue
                        # 回声流水（omnisync_bot / 90001 in {151,203,253}）立即剔除，绝不占用 max_flows 配额！
                        if self._is_echo_flow("swiftc", f):
                            echo_skipped_total += 1
                            captured_flows.append(("swiftc", str(f.get("store_code")), f))
                            continue

                        captured_flows.append(("swiftc", str(f.get("store_code")), f))
                        non_echo_count += 1
                        if f_ts:
                            oldest_non_echo_ts = f_ts if oldest_non_echo_ts is None else min(oldest_non_echo_ts, f_ts)
                            newest_non_echo_ts = f_ts if newest_non_echo_ts is None else max(newest_non_echo_ts, f_ts)

                        if non_echo_count >= max_flows:
                            seg_capped = True
                            swiftc_flow_capped = True
                            break

                    if seg_capped or stop_early or not res.get("has_more"):
                        break
                    page += 1

                if seg_capped:
                    # 触发非回声封顶：由于倒序拉取，本段尚未扫完
                    # 若 newest_non_echo_ts > current_prev_iso，推进到 max(oldest_non_echo_ts, current_prev_iso)
                    # 若卡在同一秒（例如 240 笔同秒秒杀单导致 oldest == current_prev_iso），必须至少推进 +1 秒突破同秒死锁
                    # （已抓的 200 笔已入 flow_seen，且 lookback_sec=1800s 回看窗仍会覆盖该秒内剩余未抓的 flow_id！）
                    cand = max(oldest_non_echo_ts or current_prev_iso, current_prev_iso)
                    if prev_cursor and cand <= prev_cursor:
                        bumped_dt = min(parse_iso_utc(prev_cursor) + timedelta(seconds=1), hard_end_dt)
                        cand = format_iso_utc(bumped_dt)
                    current_prev_iso = cand
                    break
                else:
                    # 本段日期完整扫完，游标推进到 seg_end_iso
                    current_prev_iso = max(seg_end_iso, current_prev_iso)
                    if seg_end_dt >= hard_end_dt:
                        break
                    # 否则推进到下一天 00:00:00Z 继续追赶（若本轮还有余量）
                    seg_base_dt = seg_day_end_dt + timedelta(seconds=1)
                    if non_echo_count >= max_flows:
                        break

            if current_prev_iso > hard_end_iso:
                current_prev_iso = hard_end_iso
            if prev_cursor and current_prev_iso < prev_cursor:
                current_prev_iso = prev_cursor
            new_cursors[ckey] = current_prev_iso

        # --- 入库去重、双保险回声抑制、组合品父展开子、生成待广播任务 ---
        aggregated_deltas: dict[tuple[str, str, str], int] = {}
        non_echo_captured_total = 0
        echo_filtered_in_db = 0
        mode_filtered_cnt = 0
        combo_expanded_cnt = 0
        queued_tasks_cnt = 0

        with self.db._lock:
            conn = self.db.connect()
            try:
                for plat, src_target, f in captured_flows:
                    flow_id = str(f.get("flow_id") or "").strip()
                    if not flow_id:
                        continue
                    seen = conn.execute(
                        "SELECT 1 FROM flow_seen WHERE platform = ? AND flow_id = ?",
                        (plat, flow_id),
                    ).fetchone()
                    if seen is not None:
                        continue
                    conn.execute(
                        "INSERT INTO flow_seen(platform, flow_id, seen_at) VALUES (?, ?, ?)",
                        (plat, flow_id, now_iso),
                    )

                    bc = str(f.get("barcode") or "").strip()
                    sku_id = str(f.get("sku_id") or "").strip()
                    if not bc and sku_id:
                        bc = sku_to_barcode.get((plat, sku_id), "")
                    if not bc:
                        continue

                    # 第一道回声防线：平台特征
                    if self._is_echo_flow(plat, f):
                        echo_filtered_in_db += 1
                        delta_tmp, _, _ = self._extract_flow_delta_and_eligibility(plat, f, "legacy")
                        self._consume_matching_write_ledger(conn, plat, src_target, bc, delta_tmp, f)
                        continue

                    raw_delta, _, _ = self._extract_flow_delta_and_eligibility(plat, f, "legacy")
                    if raw_delta == 0:
                        mode_filtered_cnt += 1
                        continue

                    # 第二道回声防线：未消费真写台账（dry_run=0, consumed=0）单次对账消费
                    if self._consume_matching_write_ledger(conn, plat, src_target, bc, raw_delta, f):
                        echo_filtered_in_db += 1
                        echo_skipped_total += 1
                        continue

                    non_echo_captured_total += 1

                    # 广播资格过滤（strict vs legacy）
                    delta, eligible, _ = self._extract_flow_delta_and_eligibility(plat, f, broadcast_mode)
                    if not eligible or delta == 0:
                        mode_filtered_cnt += 1
                        continue

                    # 组合父商品拆解为子商品净额累加
                    m_info = mappings.get(bc)
                    is_combo_parent = bool(m_info and m_info.get("is_combo_parent")) or (bc in combo_map)
                    if is_combo_parent:
                        children = combo_map.get(bc) or []
                        if children:
                            combo_expanded_cnt += 1
                            for ch in children:
                                c_bc = ch["child_barcode"]
                                ratio = int(ch.get("ratio", 1))
                                if c_bc in mappings:
                                    key = (plat, src_target, c_bc)
                                    aggregated_deltas[key] = aggregated_deltas.get(key, 0) + (delta * ratio)
                        continue

                    if bc not in mappings:
                        continue

                    key = (plat, src_target, bc)
                    aggregated_deltas[key] = aggregated_deltas.get(key, 0) + delta

                # 更新游标
                for ckey, cval in new_cursors.items():
                    conn.execute(
                        """
                        INSERT INTO poll_cursors(cursor_key, last_ts) VALUES (?, ?)
                        ON CONFLICT(cursor_key) DO UPDATE SET last_ts = excluded.last_ts
                        """,
                        (ckey, cval),
                    )

                # INC-01 告警：触发单轮非回声封顶时在总览 attention 暴露 ackKey="swiftc-flow-capped"，恢复后自动清除
                if swiftc_flow_capped:
                    sc_cur = new_cursors.get("swiftc", now_iso)
                    digest = hashlib.sha256(f"swiftc-capped:{sc_cur}:{non_echo_captured_total}".encode("utf-8")).hexdigest()[:12]
                    self._upsert_alert(
                        conn,
                        ack_key="swiftc-flow-capped",
                        ack_revision=digest,
                        severity="mid",
                        title="捷通单轮非回声流水达到采集上限",
                        message=f"捷通单轮有效流水达到上限 {max_flows} 条，游标已安全推进至 {sc_cur}",
                        count=max_flows,
                        now_iso=now_iso,
                    )
                else:
                    self._clear_alert(conn, "swiftc-flow-capped", now_iso)

                # 生成待广播任务
                for (src_plat, src_target, bc), net_delta in aggregated_deltas.items():
                    if net_delta == 0:
                        continue
                    m_info = mappings.get(bc)
                    if not m_info or m_info.get("is_combo_parent"):
                        continue

                    is_dry = 1 if (self.is_dev_role or dry_run_cfg or (bc not in allowlist)) else 0
                    task_id = f"T-BC-{uuid.uuid4().hex[:12]}"
                    items_to_insert: list[tuple[Any, ...]] = []

                    for target_plat in ("cloudx", "riverb", "swiftc"):
                        plat_sku = m_info.get(f"{target_plat}_sku")
                        plat_spu = m_info.get("swiftc_spu") or "" if target_plat == "swiftc" else ""
                        for t in active_targets[target_plat]:
                            if target_plat == src_plat and t["target_code"] == src_target:
                                continue
                            if not plat_sku:
                                items_to_insert.append(
                                    (
                                        task_id,
                                        target_plat,
                                        t["store_code"],
                                        t["warehouse_code"],
                                        bc,
                                        "",
                                        "",
                                        net_delta,
                                        None,
                                        "skipped",
                                        "missing_platform_mapping",
                                        is_dry,
                                        now_iso,
                                        now_iso,
                                    )
                                )
                            else:
                                items_to_insert.append(
                                    (
                                        task_id,
                                        target_plat,
                                        t["store_code"],
                                        t["warehouse_code"],
                                        bc,
                                        plat_sku,
                                        plat_spu,
                                        net_delta,
                                        None,
                                        "queued",
                                        "",
                                        is_dry,
                                        now_iso,
                                        now_iso,
                                    )
                                )

                    if not items_to_insert:
                        continue

                    queued_cnt = sum(1 for it in items_to_insert if it[9] == "queued")
                    skipped_cnt = sum(1 for it in items_to_insert if it[9] == "skipped")
                    init_status = "queued" if queued_cnt > 0 else "skipped"

                    conn.execute(
                        """
                        INSERT INTO tasks(
                            task_id, type, trigger, platform, barcode, source_target,
                            status, item_count, success_count, failed_count, skipped_count,
                            dry_run, message, created_at, updated_at
                        ) VALUES (?, 'broadcast', ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?)
                        """,
                        (
                            task_id,
                            trigger,
                            src_plat,
                            bc,
                            src_target,
                            init_status,
                            len(items_to_insert),
                            skipped_cnt,
                            is_dry,
                            f"Queued broadcast from {src_plat}:{src_target} delta={net_delta}",
                            now_iso,
                            now_iso,
                        ),
                    )
                    conn.executemany(
                        """
                        INSERT INTO task_items(
                            task_id, platform, store_code, warehouse_code, barcode,
                            sku_id, spu_id, delta, target_qty, status, reason, dry_run,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        items_to_insert,
                    )
                    queued_tasks_cnt += 1

                conn.commit()
            finally:
                conn.close()

        stats = {
            "captured": non_echo_captured_total,
            "echoSkipped": echo_filtered_in_db,
            "flowCapped": swiftc_flow_capped,
            "polled": len(captured_flows),
            "deduped": deduped_total,
            "modeFiltered": mode_filtered_cnt,
            "comboExpanded": combo_expanded_cnt,
            "queuedTasks": queued_tasks_cnt,
        }
        return stats, f"Captured {non_echo_captured_total} valid flows (echoSkipped={echo_filtered_in_db}, flowCapped={swiftc_flow_capped}), queued {queued_tasks_cnt} tasks"

    # --- 捷通分片与毒丸二分隔离批量读辅助（INC-02 + INC-05） ---
    def _swiftc_chunked_bulk_read(
        self,
        store_code: str,
        sku_codes: list[str],
    ) -> tuple[dict[str, dict[str, Any]], set[str], int, int]:
        """按 <=35 个 SKU 且逗号拼接总字符数 <=900 分片调用 swiftc_bulk_read(page_size=50)。
        - 对瞬态通道错误最多重试 2 次；
        - 若某片因含非法格式 SKU 报 400/structural，则二分降级隔离出具体的毒丸 SKU（放入 poisoned_skus），确保同店其余正常商品正常返回；
        - 若整个门店因通道/5xx 故障不可达，抛出异常由上层整店标 failed（绝不静默标 skipped！）。
        返回：(stock_by_key, poisoned_skus, retried_count, retry_ok_count)。
        """
        clean_skus = [str(s).strip() for s in sku_codes if str(s).strip()]
        if not clean_skus:
            return {}, set(), 0, 0

        # 1. 构造合规分片（单片 <= 35 个且字符总长 <= 900）
        chunks: list[list[str]] = []
        cur_chunk: list[str] = []
        cur_chars = 0
        for s in clean_skus:
            add_len = len(s) + (1 if cur_chunk else 0)
            if cur_chunk and (len(cur_chunk) >= 35 or (cur_chars + add_len) > 900):
                chunks.append(cur_chunk)
                cur_chunk = [s]
                cur_chars = len(s)
            else:
                cur_chunk.append(s)
                cur_chars += add_len
        if cur_chunk:
            chunks.append(cur_chunk)

        stock_by_key: dict[str, dict[str, Any]] = {}
        poisoned_skus: set[str] = set()
        retried_cnt = 0
        retry_ok_cnt = 0

        def _fetch_slice(sub_skus: list[str]) -> list[dict[str, Any]]:
            nonlocal retried_cnt, retry_ok_cnt
            attempts = 0
            while True:
                try:
                    res = self.gw.swiftc_bulk_read(store_code, sub_skus, page_size=50)
                    if attempts > 0:
                        retry_ok_cnt += 1
                    return res.get("items") or []
                except Exception as exc:
                    if is_reread_transient_error(exc) and attempts < 2:
                        attempts += 1
                        retried_cnt += 1
                        continue
                    raise

        def _resolve_chunk(sub_skus: list[str]) -> None:
            try:
                items = _fetch_slice(sub_skus)
                for it in items:
                    if it.get("sku_id"):
                        stock_by_key[str(it["sku_id"])] = it
                    if it.get("barcode"):
                        stock_by_key[f"BC:{it['barcode']}"] = it
            except GatewayError as ge:
                # 若为 400 / structural 毒丸分片，二分拆解定位毒丸 SKU
                if ge.status == 400 or ge.kind == "structural" or "poison" in ge.message.lower() or "非法格式" in ge.message:
                    if len(sub_skus) == 1:
                        poisoned_skus.add(sub_skus[0])
                        return
                    mid = len(sub_skus) // 2
                    _resolve_chunk(sub_skus[:mid])
                    _resolve_chunk(sub_skus[mid:])
                else:
                    raise

        for ch in chunks:
            _resolve_chunk(ch)

        return stock_by_key, poisoned_skus, retried_cnt, retry_ok_cnt

    # --- 百川带瞬态重试的写前重读辅助（INC-05） ---
    def _riverb_read_with_retry(
        self,
        warehouse_code: str,
        sku_ids: list[str],
    ) -> tuple[dict[str, dict[str, Any]], int, int]:
        """按仓批量实时重读百川库存，对瞬态通道错误最多重试 2 次；对 400/403 等非瞬态错误零重试立即抛错。"""
        retried_cnt = 0
        retry_ok_cnt = 0
        attempts = 0
        while True:
            try:
                res = self.gw.riverb_read_stock(warehouse_code, sku_ids)
                if attempts > 0:
                    retry_ok_cnt += 1
                stock_by_key: dict[str, dict[str, Any]] = {}
                for it in res.get("items") or []:
                    if it.get("sku_id"):
                        stock_by_key[str(it["sku_id"])] = it
                    if it.get("barcode"):
                        stock_by_key[f"BC:{it['barcode']}"] = it
                return stock_by_key, retried_cnt, retry_ok_cnt
            except Exception as exc:
                if is_reread_transient_error(exc) and attempts < 2:
                    attempts += 1
                    retried_cnt += 1
                    continue
                raise

    # --- Job 4: broadcaster（真正按目标仓/店合批读写，反 N+1） ---
    def _job_broadcaster(self, now_iso: str, trigger: str = "manual") -> tuple[dict[str, Any], str]:
        self.recover_in_flight(now_iso)

        with self.db._lock:
            conn = self.db.connect()
            try:
                cfg = self.get_config(conn)
                dry_run_cfg = cfg["dry_run"]
                allowlist = self.get_allowlist_set(conn)
                # 读取预先统计的同任务已 skipped 行（如 missing_platform_mapping）
                rows = conn.execute(
                    """
                    SELECT ti.*, t.type as task_type
                    FROM task_items ti
                    JOIN tasks t ON ti.task_id = t.task_id
                    WHERE t.type = 'broadcast' AND ti.status = 'queued'
                    ORDER BY ti.item_id ASC
                    """
                ).fetchall()
                items = [dict(r) for r in rows]
                affected_tasks = {it["task_id"] for it in items}
                pre_skipped = 0
                if affected_tasks:
                    q_marks = ",".join("?" for _ in affected_tasks)
                    pre_skipped = conn.execute(
                        f"SELECT COUNT(*) as c FROM task_items WHERE task_id IN ({q_marks}) AND status = 'skipped'",
                        list(affected_tasks),
                    ).fetchone()["c"]
            finally:
                conn.close()

        if not items:
            empty_stats = {
                "written": 0,
                "dry": 0,
                "failed": 0,
                "skipped": 0,
                "batchSkipped": 0,
                "tasksUpdated": 0,
            }
            return empty_stats, "No queued broadcast items"

        for it in items:
            is_dry = 1 if (self.is_dev_role or dry_run_cfg or (it["barcode"] not in allowlist)) else 0
            it["dry_run"] = is_dry

        exec_stats = self._execute_batched_items(items, now_iso=now_iso, is_calibration=False)

        with self.db._lock:
            conn = self.db.connect()
            try:
                for tid in affected_tasks:
                    self._recompute_task_summary(conn, tid, now_iso)
                conn.commit()
            finally:
                conn.close()

        stats = {
            "written": exec_stats["written"],
            "dry": exec_stats["dry"],
            "failed": exec_stats["failed"],
            "skipped": exec_stats["skipped"] + int(pre_skipped),
            "batchSkipped": exec_stats["batchSkipped"],
            "clampedCount": exec_stats["clampedCount"],
            "fractionalRounded": exec_stats["fractionalRounded"],
            "tasksUpdated": len(affected_tasks),
        }
        return stats, f"Broadcaster processed {len(items)} items: written={stats['written']}, dry={stats['dry']}, failed={stats['failed']}, skipped={stats['skipped']}, batchSkipped={stats['batchSkipped']}"

    # --- Job 5: full_calibration（夜间全量校准 + 写前重读重试 + Decimal 漂移 + 批次动态跳过 + budget_sec 预算控制） ---
    def _job_full_calibration(
        self,
        now_iso: str,
        trigger: str = "manual",
        budget_sec: float | None = None,
    ) -> tuple[dict[str, Any], str]:
        start_mono = time.monotonic()
        self.recover_in_flight(now_iso)

        with self.db._lock:
            conn = self.db.connect()
            try:
                cfg = self.get_config(conn)
                dry_run_cfg = cfg["dry_run"]
                allowlist = self.get_allowlist_set(conn)
                active_targets = self.get_active_targets(conn)
                base_row = conn.execute(
                    "SELECT * FROM store_groups WHERE is_base = 1 AND excluded = 0 LIMIT 1"
                ).fetchone()
                if base_row is None:
                    raise RuntimeError("No active base store configured for full_calibration")
                base_target_code = base_row["warehouse_code"] or base_row["store_code"]
                mappings = {
                    r["barcode"]: dict(r)
                    for r in conn.execute("SELECT * FROM sku_mapping").fetchall()
                }
            finally:
                conn.close()

        # 1. 导出百川基准店全仓初始快照
        base_snap_res = self.gw.riverb_export_warehouse_stock(base_target_code)
        base_stock_by_bc: dict[str, Any] = {}
        base_stock_by_sku: dict[str, Any] = {}
        for it in base_snap_res.get("items") or []:
            if it.get("barcode"):
                base_stock_by_bc[str(it["barcode"]).strip()] = it.get("qty", 0)
            if it.get("sku_id"):
                base_stock_by_sku[str(it["sku_id"]).strip()] = it.get("qty", 0)

        # 筛选参与全量校准的商品：排除组合父商品，排除捷通独有商品
        calib_barcodes: list[str] = []
        for bc, m in sorted(mappings.items()):
            if m.get("is_combo_parent"):
                continue
            if not m.get("riverb_sku") and not m.get("riverb_tagged"):
                continue
            calib_barcodes.append(bc)

        rb_targets = [t for t in active_targets["riverb"] if t["target_code"] != base_target_code]
        cx_targets = active_targets["cloudx"]
        sc_targets = active_targets["swiftc"]

        # 2. 获取各目标仓初始快照（snapshot_cur）
        rb_snapshots: dict[str, dict[str, Any]] = {}
        for t in rb_targets:
            wh = t["target_code"]
            snap_res = self.gw.riverb_export_warehouse_stock(wh)
            wh_map: dict[str, Any] = {}
            for it in snap_res.get("items") or []:
                if it.get("sku_id"):
                    wh_map[str(it["sku_id"]).strip()] = it
                if it.get("barcode"):
                    wh_map[f"BC:{str(it['barcode']).strip()}"] = it
            rb_snapshots[wh] = wh_map

        cx_snapshots: dict[str, dict[str, Any]] = {}
        for t in cx_targets:
            st = t["store_code"]
            snap_res = self.gw.cloudx_read_stock(st)
            st_map: dict[str, Any] = {}
            for it in snap_res.get("items") or []:
                if it.get("sku_id"):
                    st_map[str(it["sku_id"]).strip()] = it
                if it.get("barcode"):
                    st_map[f"BC:{str(it['barcode']).strip()}"] = it
            cx_snapshots[st] = st_map

        sc_snapshots: dict[str, dict[str, Any]] = {}
        sc_init_failed_stores: dict[str, str] = {}
        sc_init_poisoned: dict[str, set[str]] = {}
        total_reread_retried = 0
        total_reread_retry_ok = 0

        all_sc_skus = [mappings[bc]["swiftc_sku"] for bc in calib_barcodes if mappings[bc].get("swiftc_sku")]
        for t in sc_targets:
            st = t["store_code"]
            if all_sc_skus:
                try:
                    st_map, poisoned, r_try, r_ok = self._swiftc_chunked_bulk_read(st, all_sc_skus)
                    sc_snapshots[st] = st_map
                    sc_init_poisoned[st] = poisoned
                    total_reread_retried += r_try
                    total_reread_retry_ok += r_ok
                except Exception as e:
                    sc_init_failed_stores[st] = f"initial_read_failed:{e}"
                    sc_snapshots[st] = {}
            else:
                sc_snapshots[st] = {}

        # 3. 构造校准任务与明细
        task_id = f"T-CAL-{uuid.uuid4().hex[:12]}"
        items_to_insert: list[dict[str, Any]] = []
        any_real_write = False
        all_dry_run = True
        base_missing_cnt = 0
        pre_skipped_cnt = 0

        for bc in calib_barcodes:
            m = mappings[bc]
            rb_sku = (m.get("riverb_sku") or "").strip()
            base_qty_raw = base_stock_by_sku.get(rb_sku, base_stock_by_bc.get(bc))
            is_dry = 1 if (self.is_dev_role or dry_run_cfg or (bc not in allowlist)) else 0
            if is_dry == 0:
                all_dry_run = False
                any_real_write = True

            if base_qty_raw is None:
                base_missing_cnt += 1
                for plat in ("riverb", "cloudx", "swiftc"):
                    t_list = rb_targets if plat == "riverb" else (cx_targets if plat == "cloudx" else sc_targets)
                    for t in t_list:
                        pre_skipped_cnt += 1
                        items_to_insert.append(
                            {
                                "task_id": task_id,
                                "platform": plat,
                                "store_code": t["store_code"],
                                "warehouse_code": t["warehouse_code"],
                                "barcode": bc,
                                "sku_id": m.get(f"{plat}_sku") or "",
                                "spu_id": (m.get("swiftc_spu") or "") if plat == "swiftc" else "",
                                "delta": 0,
                                "target_qty": None,
                                "pre_qty": None,
                                "snapshot_qty": None,
                                "base_qty": None,
                                "raw_base_qty": None,
                                "raw_snapshot_qty": None,
                                "status": "skipped",
                                "reason": "base_store_missing_sku",
                                "dry_run": is_dry,
                            }
                        )
                continue

            base_qty_int = clamp_and_round_riverb_qty(base_qty_raw)

            # (a) 百川其他目标仓
            for t in rb_targets:
                wh = t["target_code"]
                if not rb_sku:
                    pre_skipped_cnt += 1
                    items_to_insert.append(
                        {
                            "task_id": task_id,
                            "platform": "riverb",
                            "store_code": t["store_code"],
                            "warehouse_code": t["warehouse_code"],
                            "barcode": bc,
                            "sku_id": "",
                            "spu_id": "",
                            "delta": 0,
                            "target_qty": None,
                            "pre_qty": None,
                            "snapshot_qty": None,
                            "base_qty": base_qty_int,
                            "raw_base_qty": base_qty_raw,
                            "raw_snapshot_qty": None,
                            "status": "skipped",
                            "reason": "missing_platform_mapping",
                            "dry_run": is_dry,
                        }
                    )
                    continue
                wh_snap = rb_snapshots.get(wh, {})
                snap_it = wh_snap.get(rb_sku, wh_snap.get(f"BC:{bc}"))
                if snap_it is None:
                    pre_skipped_cnt += 1
                    items_to_insert.append(
                        {
                            "task_id": task_id,
                            "platform": "riverb",
                            "store_code": t["store_code"],
                            "warehouse_code": t["warehouse_code"],
                            "barcode": bc,
                            "sku_id": rb_sku,
                            "spu_id": "",
                            "delta": 0,
                            "target_qty": None,
                            "pre_qty": None,
                            "snapshot_qty": None,
                            "base_qty": base_qty_int,
                            "raw_base_qty": base_qty_raw,
                            "raw_snapshot_qty": None,
                            "status": "skipped",
                            "reason": "target_warehouse_missing_sku",
                            "dry_run": is_dry,
                        }
                    )
                else:
                    snap_raw = snap_it.get("qty", 0)
                    snap_int = clamp_and_round_riverb_qty(snap_raw)
                    items_to_insert.append(
                        {
                            "task_id": task_id,
                            "platform": "riverb",
                            "store_code": t["store_code"],
                            "warehouse_code": t["warehouse_code"],
                            "barcode": bc,
                            "sku_id": rb_sku,
                            "spu_id": "",
                            "delta": base_qty_int - snap_int,
                            "target_qty": base_qty_int,
                            "pre_qty": snap_int,
                            "snapshot_qty": snap_int,
                            "base_qty": base_qty_int,
                            "raw_base_qty": base_qty_raw,
                            "raw_snapshot_qty": snap_raw,
                            "status": "queued",
                            "reason": "",
                            "dry_run": is_dry,
                        }
                    )

            # (b) 云象门店
            cx_sku = (m.get("cloudx_sku") or "").strip()
            for t in cx_targets:
                st = t["store_code"]
                if not cx_sku:
                    pre_skipped_cnt += 1
                    items_to_insert.append(
                        {
                            "task_id": task_id,
                            "platform": "cloudx",
                            "store_code": st,
                            "warehouse_code": t["warehouse_code"],
                            "barcode": bc,
                            "sku_id": "",
                            "spu_id": "",
                            "delta": 0,
                            "target_qty": None,
                            "pre_qty": None,
                            "snapshot_qty": None,
                            "base_qty": base_qty_int,
                            "raw_base_qty": base_qty_raw,
                            "raw_snapshot_qty": None,
                            "status": "skipped",
                            "reason": "missing_platform_mapping",
                            "dry_run": is_dry,
                        }
                    )
                    continue
                st_snap = cx_snapshots.get(st, {})
                snap_it = st_snap.get(cx_sku, st_snap.get(f"BC:{bc}"))
                if snap_it is None:
                    pre_skipped_cnt += 1
                    items_to_insert.append(
                        {
                            "task_id": task_id,
                            "platform": "cloudx",
                            "store_code": st,
                            "warehouse_code": t["warehouse_code"],
                            "barcode": bc,
                            "sku_id": cx_sku,
                            "spu_id": "",
                            "delta": 0,
                            "target_qty": None,
                            "pre_qty": None,
                            "snapshot_qty": None,
                            "base_qty": base_qty_int,
                            "raw_base_qty": base_qty_raw,
                            "raw_snapshot_qty": None,
                            "status": "skipped",
                            "reason": "target_store_missing_sku",
                            "dry_run": is_dry,
                        }
                    )
                else:
                    snap_int = int(round(float(snap_it.get("qty", 0))))
                    items_to_insert.append(
                        {
                            "task_id": task_id,
                            "platform": "cloudx",
                            "store_code": st,
                            "warehouse_code": t["warehouse_code"],
                            "barcode": bc,
                            "sku_id": cx_sku,
                            "spu_id": "",
                            "delta": base_qty_int - snap_int,
                            "target_qty": base_qty_int,
                            "pre_qty": snap_int,
                            "snapshot_qty": snap_int,
                            "base_qty": base_qty_int,
                            "raw_base_qty": base_qty_raw,
                            "raw_snapshot_qty": snap_it.get("qty", 0),
                            "status": "queued",
                            "reason": "",
                            "dry_run": is_dry,
                        }
                    )

            # (c) 捷通门店
            sc_sku = (m.get("swiftc_sku") or "").strip()
            sc_spu = (m.get("swiftc_spu") or "").strip()
            for t in sc_targets:
                st = t["store_code"]
                if not sc_sku:
                    pre_skipped_cnt += 1
                    items_to_insert.append(
                        {
                            "task_id": task_id,
                            "platform": "swiftc",
                            "store_code": st,
                            "warehouse_code": t["warehouse_code"],
                            "barcode": bc,
                            "sku_id": "",
                            "spu_id": "",
                            "delta": 0,
                            "target_qty": None,
                            "pre_qty": None,
                            "snapshot_qty": None,
                            "base_qty": base_qty_int,
                            "raw_base_qty": base_qty_raw,
                            "raw_snapshot_qty": None,
                            "status": "skipped",
                            "reason": "missing_platform_mapping",
                            "dry_run": is_dry,
                        }
                    )
                    continue
                # 若该店初始读已是全店 503 断连或该 SKU 是毒丸，必须进 queued 并在执行阶段标 failed（绝不可误当缺档标 skipped！）
                if st in sc_init_failed_stores or sc_sku in sc_init_poisoned.get(st, set()):
                    items_to_insert.append(
                        {
                            "task_id": task_id,
                            "platform": "swiftc",
                            "store_code": st,
                            "warehouse_code": t["warehouse_code"],
                            "barcode": bc,
                            "sku_id": sc_sku,
                            "spu_id": sc_spu,
                            "delta": 0,
                            "target_qty": base_qty_int,
                            "pre_qty": None,
                            "snapshot_qty": None,
                            "base_qty": base_qty_int,
                            "raw_base_qty": base_qty_raw,
                            "raw_snapshot_qty": None,
                            "status": "queued",
                            "reason": "",
                            "dry_run": is_dry,
                        }
                    )
                    continue
                st_snap = sc_snapshots.get(st, {})
                snap_it = st_snap.get(sc_sku, st_snap.get(f"BC:{bc}"))
                if snap_it is None:
                    pre_skipped_cnt += 1
                    items_to_insert.append(
                        {
                            "task_id": task_id,
                            "platform": "swiftc",
                            "store_code": st,
                            "warehouse_code": t["warehouse_code"],
                            "barcode": bc,
                            "sku_id": sc_sku,
                            "spu_id": sc_spu,
                            "delta": 0,
                            "target_qty": None,
                            "pre_qty": None,
                            "snapshot_qty": None,
                            "base_qty": base_qty_int,
                            "raw_base_qty": base_qty_raw,
                            "raw_snapshot_qty": None,
                            "status": "skipped",
                            "reason": "target_store_missing_sku",
                            "dry_run": is_dry,
                        }
                    )
                else:
                    snap_raw = snap_it.get("qty", 0)
                    snap_int = int(round(float(snap_raw)))
                    items_to_insert.append(
                        {
                            "task_id": task_id,
                            "platform": "swiftc",
                            "store_code": st,
                            "warehouse_code": t["warehouse_code"],
                            "barcode": bc,
                            "sku_id": sc_sku,
                            "spu_id": sc_spu or str(snap_it.get("spu_id") or ""),
                            "delta": base_qty_int - snap_int,
                            "target_qty": base_qty_int,
                            "pre_qty": snap_int,
                            "snapshot_qty": snap_int,
                            "base_qty": base_qty_int,
                            "raw_base_qty": base_qty_raw,
                            "raw_snapshot_qty": snap_raw,
                            "status": "queued",
                            "reason": "",
                            "dry_run": is_dry,
                        }
                    )

        task_dry_run = 0 if any_real_write else (1 if (self.is_dev_role or dry_run_cfg or all_dry_run) else 0)
        header_bc = calib_barcodes[0] if len(calib_barcodes) == 1 else ""

        with self.db._lock:
            conn = self.db.connect()
            try:
                conn.execute(
                    """
                    INSERT INTO tasks(
                        task_id, type, trigger, platform, barcode, source_target,
                        status, item_count, success_count, failed_count, skipped_count,
                        dry_run, message, created_at, updated_at
                    ) VALUES (?, 'calibration', ?, 'all', ?, ?, 'queued', ?, 0, 0, 0, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        trigger,
                        header_bc,
                        base_target_code,
                        len(items_to_insert),
                        task_dry_run,
                        f"Full calibration from base {base_target_code}",
                        now_iso,
                        now_iso,
                    ),
                )
                queued_items: list[dict[str, Any]] = []
                for it in items_to_insert:
                    cur = conn.execute(
                        """
                        INSERT INTO task_items(
                            task_id, platform, store_code, warehouse_code, barcode,
                            sku_id, spu_id, delta, target_qty, pre_qty, snapshot_qty, base_qty,
                            status, reason, dry_run, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            it["task_id"],
                            it["platform"],
                            it["store_code"],
                            it["warehouse_code"],
                            it["barcode"],
                            it["sku_id"],
                            it["spu_id"],
                            it["delta"],
                            it["target_qty"],
                            it["pre_qty"],
                            it["snapshot_qty"],
                            it["base_qty"],
                            it["status"],
                            it["reason"],
                            it["dry_run"],
                            now_iso,
                            now_iso,
                        ),
                    )
                    it["item_id"] = cur.lastrowid
                    if it["status"] == "queued":
                        queued_items.append(it)
                conn.commit()
            finally:
                conn.close()

        deadline_mono = (start_mono + float(budget_sec)) if (budget_sec is not None and float(budget_sec) > 0) else None
        exec_stats = self._execute_batched_items(
            queued_items,
            now_iso=now_iso,
            is_calibration=True,
            deadline_mono=deadline_mono,
        )

        total_reread_retried += exec_stats["rereadRetried"]
        total_reread_retry_ok += exec_stats["rereadRetryOk"]
        unrun_targets = exec_stats["unrun"]
        budget_hit = bool(unrun_targets > 0)

        msg = f"全量校准完成：基准店缺档 {base_missing_cnt} 个，写入 {exec_stats['written']} 行，未执行 {unrun_targets} 仓"
        with self.db._lock:
            conn = self.db.connect()
            try:
                conn.execute("UPDATE tasks SET message = ? WHERE task_id = ?", (msg, task_id))
                self._recompute_task_summary(conn, task_id, now_iso)
                conn.commit()
            finally:
                conn.close()

        stats = {
            "task_id": task_id,
            "written": exec_stats["written"],
            "dry": exec_stats["dry"],
            "failed": exec_stats["failed"],
            "skipped": exec_stats["skipped"] + pre_skipped_cnt,
            "batchSkipped": exec_stats["batchSkipped"],
            "clampedCount": exec_stats["clampedCount"],
            "fractionalRounded": exec_stats["fractionalRounded"],
            "baseMissing": base_missing_cnt,
            "rereadRetried": total_reread_retried,
            "rereadRetryOk": total_reread_retry_ok,
            "unrun": unrun_targets,
            "budgetHit": budget_hit,
        }
        return stats, msg

    # --- 核心合批写执行器（用于 broadcaster、full_calibration 与任务 retry） ---
    def _execute_batched_items(
        self,
        items: list[dict[str, Any]],
        *,
        now_iso: str,
        is_calibration: bool = False,
        deadline_mono: float | None = None,
    ) -> dict[str, Any]:
        """按目标平台和目标仓/门店真正合批读写（严禁外层按单品循环发起 N+1 请求）。
        准确统计 written、dry、failed、skipped、batchSkipped（各统计项互不重计）。
        """
        stats = {
            "processed_items": len(items),
            "written": 0,
            "dry": 0,
            "failed": 0,
            "skipped": 0,
            "batchSkipped": 0,
            "clampedCount": 0,
            "fractionalRounded": 0,
            "rereadRetried": 0,
            "rereadRetryOk": 0,
            "unrun": 0,
            "budgetHit": False,
        }
        if not items:
            return stats

        rb_by_wh: dict[str, list[dict[str, Any]]] = {}
        sc_by_store: dict[str, list[dict[str, Any]]] = {}
        cx_by_store: dict[str, list[dict[str, Any]]] = {}

        for it in items:
            plat = it["platform"]
            if plat == "riverb":
                wh = it["warehouse_code"] or it["store_code"]
                rb_by_wh.setdefault(wh, []).append(it)
            elif plat == "swiftc":
                sc_by_store.setdefault(it["store_code"], []).append(it)
            elif plat == "cloudx":
                cx_by_store.setdefault(it["store_code"], []).append(it)

        def _is_over_budget() -> bool:
            return deadline_mono is not None and time.monotonic() >= deadline_mono

        # 1. 处理百川 riverb（按仓批量重读 -> 动态过滤批次品 -> 钳制+商业四舍五入 -> 按 500 行上限批量写）
        for wh, wh_items in rb_by_wh.items():
            if _is_over_budget():
                stats["unrun"] += 1
                stats["budgetHit"] = True
                self._mark_items_deferred(wh_items, "deferred_by_budget", now_iso)
                stats["skipped"] += len(wh_items)
                continue

            sku_ids = sorted({it["sku_id"] for it in wh_items if it.get("sku_id")})
            try:
                stock_map, r_try, r_ok = self._riverb_read_with_retry(wh, sku_ids)
                stats["rereadRetried"] += r_try
                stats["rereadRetryOk"] += r_ok
            except Exception as e:
                # 写前重读失败：安全底线（fail-safe），绝不拿旧快照硬写，全部标记失败并跳过写入
                self._mark_items_failed(wh_items, f"reread_failed:{e}", now_iso)
                stats["failed"] += len(wh_items)
                continue

            real_write_items: list[dict[str, Any]] = []
            for it in wh_items:
                s_item = stock_map.get(it["sku_id"], stock_map.get(f"BC:{it['barcode']}"))
                if s_item is None:
                    # 仓级无档案 -> 标 skipped（不算 failed）
                    self._mark_item_status(
                        it, status="skipped", reason="warehouse_sku_not_found", target_qty=None, pre_qty=None, now_iso=now_iso
                    )
                    stats["skipped"] += 1
                    continue

                # INC-03 铁律 1：首先动态检查目标仓实时返回的 is_batch_managed / shelf_life_days
                # 开启批次/效期管理的商品立即跳过，计入 batchSkipped 与 skipped，绝不进入后续越界钳制或小数舍入统计，且绝不写死进本地表！
                if is_batch_managed_flag(s_item.get("is_batch_managed"), s_item.get("shelf_life_days")):
                    self._mark_item_status(
                        it,
                        status="skipped",
                        reason=f"batch_managed_skipped:{wh}",
                        target_qty=None,
                        pre_qty=None,
                        now_iso=now_iso,
                    )
                    stats["batchSkipped"] += 1
                    stats["skipped"] += 1
                    continue

                reread_raw = s_item.get("qty", 0)
                if is_calibration or it.get("base_qty") is not None:
                    base_raw = it.get("raw_base_qty") if it.get("raw_base_qty") is not None else it["base_qty"]
                    snap_raw = it.get("raw_snapshot_qty") if it.get("raw_snapshot_qty") is not None else (
                        it["snapshot_qty"] if it.get("snapshot_qty") is not None else reread_raw
                    )
                    raw_target_dec = compute_decimal_drift_target(base_raw, reread_raw, snap_raw)
                else:
                    delta_raw = it.get("delta") or 0
                    raw_target_dec = Decimal(str(reread_raw)) + Decimal(str(delta_raw))

                # INC-03 铁律 2：先钳制 [0, 99999] 再按商业四舍五入 ROUND_HALF_UP 取整
                if raw_target_dec < Decimal(0) or raw_target_dec > Decimal(99999):
                    stats["clampedCount"] += 1
                if raw_target_dec != raw_target_dec.to_integral_value():
                    stats["fractionalRounded"] += 1

                target_q = clamp_and_round_riverb_qty(raw_target_dec)
                cur_q_int = clamp_and_round_riverb_qty(reread_raw)
                delta_q = target_q - cur_q_int

                it["pre_qty"] = cur_q_int
                it["target_qty"] = target_q
                it["delta"] = delta_q

                if self.is_dev_role or int(it.get("dry_run") or 0) == 1:
                    self._mark_item_dry_run_success(it, now_iso)
                    stats["dry"] += 1
                else:
                    real_write_items.append(it)

            # 按单批 <= 500 行合并调用 riverb_abs_write
            for i in range(0, len(real_write_items), 500):
                chunk = real_write_items[i : i + 500]
                self._mark_items_in_flight(chunk, now_iso)
                rows_payload = [
                    {
                        "warehouse_code": wh,
                        "sku_id": it["sku_id"],
                        "barcode": it["barcode"],
                        "target_qty": int(it["target_qty"]),
                    }
                    for it in chunk
                ]
                try:
                    w_res = self.gw.riverb_abs_write(
                        rows_payload,
                        reason=f"OMNISYNC:{chunk[0]['task_id']}",
                        operator="omnisync_bot",
                    )
                    res_map: dict[str, dict[str, Any]] = {}
                    for rr in w_res.get("row_results") or []:
                        k = str(rr.get("sku_id") or rr.get("barcode") or "")
                        res_map[k] = rr
                    for it in chunk:
                        rr = res_map.get(it["sku_id"]) or res_map.get(it["barcode"])
                        if rr is None or rr.get("ok", False):
                            self._mark_item_real_success(it, now_iso)
                            stats["written"] += 1
                        else:
                            err_msg = str(rr.get("error") or "riverb_row_write_failed")
                            self._mark_item_status(
                                it, status="failed", reason=err_msg, target_qty=it["target_qty"], pre_qty=it["pre_qty"], now_iso=now_iso
                            )
                            stats["failed"] += 1
                except Exception as e:
                    reason_prefix = (
                        "unknown_receipt_504"
                        if (isinstance(e, GatewayError) and (e.status in (502, 504, 599) or e.kind == "uncertain_receipt"))
                        else "write_error"
                    )
                    self._mark_items_failed(chunk, f"{reason_prefix}:{e}", now_iso)
                    stats["failed"] += len(chunk)

        # 2. 处理捷通 swiftc（按店分片+毒丸隔离批量读 -> 换算 target_qty -> 按店批量写）
        for st, st_items in sc_by_store.items():
            if _is_over_budget():
                stats["unrun"] += 1
                stats["budgetHit"] = True
                self._mark_items_deferred(st_items, "deferred_by_budget", now_iso)
                stats["skipped"] += len(st_items)
                continue

            sku_codes = sorted({it["sku_id"] for it in st_items if it.get("sku_id")})
            try:
                stock_map, poisoned_skus, r_try, r_ok = self._swiftc_chunked_bulk_read(st, sku_codes)
                stats["rereadRetried"] += r_try
                stats["rereadRetryOk"] += r_ok
            except Exception as e:
                # 全店 503/断连不可达：必须标记为 failed，严禁当成缺档静默标 skipped！
                self._mark_items_failed(st_items, f"reread_failed:{e}", now_iso)
                stats["failed"] += len(st_items)
                continue

            real_write_items = []
            for it in st_items:
                if it["sku_id"] in poisoned_skus:
                    self._mark_item_status(
                        it,
                        status="failed",
                        reason=f"poison_sku_rejected:{it['sku_id']}",
                        target_qty=None,
                        pre_qty=None,
                        now_iso=now_iso,
                    )
                    stats["failed"] += 1
                    continue

                s_item = stock_map.get(it["sku_id"], stock_map.get(f"BC:{it['barcode']}"))
                if s_item is None:
                    self._mark_item_status(
                        it, status="skipped", reason="store_sku_not_found", target_qty=None, pre_qty=None, now_iso=now_iso
                    )
                    stats["skipped"] += 1
                    continue

                if not it.get("spu_id") and s_item.get("spu_id"):
                    it["spu_id"] = str(s_item["spu_id"])

                reread_raw = s_item.get("qty", 0)
                cur_qty = int(round(float(reread_raw)))
                if is_calibration or it.get("base_qty") is not None:
                    base_raw = it.get("raw_base_qty") if it.get("raw_base_qty") is not None else it["base_qty"]
                    snap_raw = it.get("raw_snapshot_qty") if it.get("raw_snapshot_qty") is not None else (
                        it["snapshot_qty"] if it.get("snapshot_qty") is not None else reread_raw
                    )
                    raw_target_dec = compute_decimal_drift_target(base_raw, reread_raw, snap_raw)
                    target_q = clamp_and_round_riverb_qty(raw_target_dec)
                    delta_q = target_q - cur_qty
                else:
                    delta_q = int(it["delta"] or 0)
                    target_q = max(0, cur_qty + delta_q)

                it["pre_qty"] = cur_qty
                it["target_qty"] = target_q
                it["delta"] = delta_q

                if self.is_dev_role or int(it.get("dry_run") or 0) == 1:
                    self._mark_item_dry_run_success(it, now_iso)
                    stats["dry"] += 1
                else:
                    real_write_items.append(it)

            if real_write_items:
                self._mark_items_in_flight(real_write_items, now_iso)
                rows_payload = [
                    {
                        "store_code": st,
                        "sku_id": it["sku_id"],
                        "spu_id": it.get("spu_id") or "",
                        "barcode": it["barcode"],
                        "target_qty": int(it["target_qty"]),
                    }
                    for it in real_write_items
                ]
                try:
                    w_res = self.gw.swiftc_abs_write(rows_payload, operator="omnisync_bot", operator_uid=90001)
                    res_map = {}
                    for rr in w_res.get("row_results") or []:
                        k = str(rr.get("sku_id") or rr.get("barcode") or "")
                        res_map[k] = rr
                    for it in real_write_items:
                        rr = res_map.get(it["sku_id"]) or res_map.get(it["barcode"])
                        if rr is None or rr.get("ok", False):
                            self._mark_item_real_success(it, now_iso)
                            stats["written"] += 1
                        else:
                            err_msg = str(rr.get("error") or "swiftc_row_write_failed")
                            self._mark_item_status(
                                it, status="failed", reason=err_msg, target_qty=it["target_qty"], pre_qty=it["pre_qty"], now_iso=now_iso
                            )
                            stats["failed"] += 1
                except Exception as e:
                    reason_prefix = (
                        "unknown_receipt_504"
                        if (isinstance(e, GatewayError) and (e.status in (502, 504, 599) or e.kind == "uncertain_receipt"))
                        else "write_error"
                    )
                    self._mark_items_failed(real_write_items, f"{reason_prefix}:{e}", now_iso)
                    stats["failed"] += len(real_write_items)

        # 3. 处理云象 cloudx（按店批量增量写 cloudx_delta_write）
        for st, st_items in cx_by_store.items():
            if _is_over_budget():
                stats["unrun"] += 1
                stats["budgetHit"] = True
                self._mark_items_deferred(st_items, "deferred_by_budget", now_iso)
                stats["skipped"] += len(st_items)
                continue

            stock_map_cx: dict[str, int] = {}
            try:
                r_res = self.gw.cloudx_read_stock(st)
                for s_it in r_res.get("items") or []:
                    if s_it.get("sku_id"):
                        stock_map_cx[str(s_it["sku_id"])] = int(round(float(s_it.get("qty", 0))))
                    if s_it.get("barcode"):
                        stock_map_cx[f"BC:{s_it['barcode']}"] = int(round(float(s_it.get("qty", 0))))
            except Exception:
                pass

            real_write_items = []
            for it in st_items:
                cur_qty = stock_map_cx.get(it["sku_id"], stock_map_cx.get(f"BC:{it['barcode']}"))
                if cur_qty is not None:
                    it["pre_qty"] = cur_qty
                    if is_calibration and it.get("base_qty") is not None:
                        it["delta"] = int(it["base_qty"]) - cur_qty
                        it["target_qty"] = int(it["base_qty"])
                    else:
                        it["target_qty"] = cur_qty + int(it["delta"] or 0)
                if self.is_dev_role or int(it.get("dry_run") or 0) == 1:
                    self._mark_item_dry_run_success(it, now_iso)
                    stats["dry"] += 1
                else:
                    real_write_items.append(it)

            if real_write_items:
                self._mark_items_in_flight(real_write_items, now_iso)
                rows_payload = [
                    {
                        "store_code": st,
                        "sku_id": it["sku_id"],
                        "barcode": it["barcode"],
                        "delta": int(it["delta"] or 0),
                    }
                    for it in real_write_items
                ]
                try:
                    w_res = self.gw.cloudx_delta_write(
                        rows_payload,
                        reason=f"OMNISYNC:{real_write_items[0]['task_id']}",
                    )
                    res_map = {}
                    for rr in w_res.get("row_results") or []:
                        k = str(rr.get("sku_id") or rr.get("barcode") or "")
                        res_map[k] = rr
                    for it in real_write_items:
                        rr = res_map.get(it["sku_id"]) or res_map.get(it["barcode"])
                        if rr is None or rr.get("ok", False):
                            self._mark_item_real_success(it, now_iso)
                            stats["written"] += 1
                        else:
                            err_msg = str(rr.get("error") or "cloudx_row_write_failed")
                            self._mark_item_status(
                                it,
                                status="failed",
                                reason=err_msg,
                                target_qty=it.get("target_qty"),
                                pre_qty=it.get("pre_qty"),
                                now_iso=now_iso,
                            )
                            stats["failed"] += 1
                except Exception as e:
                    reason_prefix = (
                        "unknown_receipt_504"
                        if (isinstance(e, GatewayError) and (e.status in (502, 504, 599) or e.kind == "uncertain_receipt"))
                        else "write_error"
                    )
                    self._mark_items_failed(real_write_items, f"{reason_prefix}:{e}", now_iso)
                    stats["failed"] += len(real_write_items)

        return stats

    # --- 明细状态与台账落库辅助 ---
    def _mark_items_in_flight(self, chunk: list[dict[str, Any]], now_iso: str) -> None:
        with self.db._lock:
            conn = self.db.connect()
            try:
                for it in chunk:
                    it["intent_ts"] = now_iso
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'in_flight', pre_qty = ?, target_qty = ?, delta = ?, intent_ts = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (it.get("pre_qty"), it.get("target_qty"), it.get("delta"), now_iso, now_iso, it["item_id"]),
                    )
                conn.commit()
            finally:
                conn.close()

    def _mark_items_deferred(self, chunk: list[dict[str, Any]], reason: str, now_iso: str) -> None:
        with self.db._lock:
            conn = self.db.connect()
            try:
                for it in chunk:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'skipped', reason = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (reason, now_iso, it["item_id"]),
                    )
                conn.commit()
            finally:
                conn.close()

    def _mark_item_dry_run_success(self, it: dict[str, Any], now_iso: str) -> None:
        with self.db._lock:
            conn = self.db.connect()
            try:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'success', reason = 'dry_run', pre_qty = ?, target_qty = ?, delta = ?, dry_run = 1, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (it.get("pre_qty"), it.get("target_qty"), it.get("delta"), now_iso, it["item_id"]),
                )
                self._ensure_write_ledger(conn, it, dry_run=1, now_iso=now_iso)
                conn.commit()
            finally:
                conn.close()

    def _mark_item_real_success(self, it: dict[str, Any], now_iso: str) -> None:
        with self.db._lock:
            conn = self.db.connect()
            try:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'success', reason = '', pre_qty = ?, target_qty = ?, delta = ?, dry_run = 0, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (it.get("pre_qty"), it.get("target_qty"), it.get("delta"), now_iso, it["item_id"]),
                )
                self._ensure_write_ledger(conn, it, dry_run=0, now_iso=now_iso)
                conn.commit()
            finally:
                conn.close()

    def _mark_item_status(
        self,
        it: dict[str, Any],
        *,
        status: str,
        reason: str,
        target_qty: int | None,
        pre_qty: int | None,
        now_iso: str,
    ) -> None:
        with self.db._lock:
            conn = self.db.connect()
            try:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = ?, reason = ?, target_qty = ?, pre_qty = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (status, reason, target_qty, pre_qty, now_iso, it["item_id"]),
                )
                conn.commit()
            finally:
                conn.close()

    def _mark_items_failed(self, chunk: list[dict[str, Any]], reason: str, now_iso: str) -> None:
        with self.db._lock:
            conn = self.db.connect()
            try:
                for it in chunk:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET status = 'failed', reason = ?, pre_qty = ?, target_qty = ?, delta = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (reason, it.get("pre_qty"), it.get("target_qty"), it.get("delta"), now_iso, it["item_id"]),
                    )
                conn.commit()
            finally:
                conn.close()

    def _recompute_task_summary(self, conn: sqlite3.Connection, task_id: str, now_iso: str) -> dict[str, Any]:
        rows = conn.execute(
            "SELECT status, dry_run FROM task_items WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        total = len(rows)
        succ = sum(1 for r in rows if r["status"] in ("success", "reconciled"))
        fail = sum(1 for r in rows if r["status"] == "failed")
        skip = sum(1 for r in rows if r["status"] == "skipped")
        queued = sum(1 for r in rows if r["status"] in ("queued", "in_flight", "running", "inflight"))

        if queued > 0:
            st = "queued"
        elif fail > 0 and succ > 0:
            st = "partial"
        elif fail > 0 and succ == 0:
            st = "failed"
        elif succ == 0 and skip > 0:
            st = "skipped"
        else:
            st = "success"

        conn.execute(
            """
            UPDATE tasks
            SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?, updated_at = ?
            WHERE task_id = ?
            """,
            (st, total, succ, fail, skip, now_iso, task_id),
        )
        t_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return dict(t_row) if t_row else {}

    # --- 任务重试（带 HTTP 504 / 超时未知回执上游对账幂等保护 + dev 角色写阻断） ---
    def retry_task(self, task_id: str, now_iso: str | None = None) -> dict[str, Any]:
        now = normalize_iso_utc(now_iso) if now_iso else utc_now_iso()
        with self._engine_lock:
            self.recover_in_flight(now)
            with self.db._lock:
                conn = self.db.connect()
                try:
                    t_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                    if t_row is None:
                        raise KeyError(f"Task not found: {task_id}")
                    is_calib = t_row["type"] == "calibration"
                    cfg = self.get_config(conn)
                    dry_run_cfg = cfg["dry_run"]
                    allowlist = self.get_allowlist_set(conn)
                    failed_rows = conn.execute(
                        "SELECT * FROM task_items WHERE task_id = ? AND status = 'failed' ORDER BY item_id ASC",
                        (task_id,),
                    ).fetchall()
                    failed_items = [dict(r) for r in failed_rows]
                finally:
                    conn.close()

            if not failed_items:
                with self.db._lock:
                    conn = self.db.connect()
                    try:
                        summary = self._recompute_task_summary(conn, task_id, now)
                        conn.commit()
                        return summary
                    finally:
                        conn.close()

            items_to_retry: list[dict[str, Any]] = []
            with self.db._lock:
                conn = self.db.connect()
                try:
                    for it in failed_items:
                        is_dry = 1 if (self.is_dev_role or dry_run_cfg or (it["barcode"] not in allowlist)) else 0
                        it["dry_run"] = is_dry
                        # 若前次写尝试已发出（带 intent_ts 或 unknown_receipt），先核对上游是否已实际生效
                        if not self.is_dev_role and (
                            it.get("intent_ts")
                            or "unknown_receipt" in str(it.get("reason") or "")
                            or "504" in str(it.get("reason") or "")
                            or "timeout" in str(it.get("reason") or "").lower()
                        ):
                            if self._check_upstream_applied(it, now):
                                conn.execute(
                                    "UPDATE task_items SET status = 'success', reason = 'idempotent_verified_applied', updated_at = ? WHERE item_id = ?",
                                    (now, it["item_id"]),
                                )
                                self._ensure_write_ledger(conn, it, dry_run=0, now_iso=now)
                                continue
                        items_to_retry.append(it)
                    conn.commit()
                finally:
                    conn.close()

            if items_to_retry:
                self._execute_batched_items(items_to_retry, now_iso=now, is_calibration=is_calib)

            with self.db._lock:
                conn = self.db.connect()
                try:
                    summary = self._recompute_task_summary(conn, task_id, now)
                    conn.commit()
                    return summary
                finally:
                    conn.close()
