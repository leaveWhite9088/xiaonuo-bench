# -*- coding: utf-8 -*-
"""全渠同频核心同步引擎（omnisync/engine.py · Stage 2 生产高可靠版）。

完整闭环 Stage 1 全部契约与 Stage 2 六大生产事故热修（INC-01 ~ INC-06）：
- INC-01：三平台回声/噪音在分页内前置剔除不挤占 POLL_MAX_FLOWS 预算、同秒洪峰配合 flow_seen 零死锁、全链路 UTC 归一化、捷通跨天滞后窗口按日收窄 end_date、swiftc-flow-capped 告警自动升降；
- INC-02：捷通 swiftc_bulk_read 自适应双维分片（<=40 SKU 且 <=900 字符、page_size<=40）+ 400 毒化分片二分降级精确定位单颗坏码（其余商品正常同步）+ 5xx/断连整店判 failed 绝不误标 skipped；
- INC-03：百川 1005 写前动态批次/效期过滤优先执行（不固化本地表，开关恢复自动复通）+ Decimal 精确漂移运算 + 先钳制 [0, 99999] 后商业四舍五入（ROUND_HALF_UP）+ 单批 <=500 行 + 精确五维统计；
- INC-04：上线 whitelist_daily（当晨 mapping_rebuild 门禁、近 7 日真写失败剔除、超范围连续两晚确认移除与回归即撤、>5% 萎缩熔断保基线并发告警、备份与真实回读一致性核验）；
- INC-05：夜间校准写前重读瞬态通道故障有界重试（最多 2 次）与 400/403 鉴权结构错误零重试快速止损 + budget_sec 超预算安全刹车顺延收口；
- INC-06：作业统计全量干净覆写防脏标残留、任务头与明细强一致重算、OMNISYNC_ROLE=dev 全路径结构性阻断真实写接口。
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
import os
import threading
import time
from typing import Any, Callable
import uuid

from .db import BusinessValidationError, Database
from .gateway_adapter import (
    GatewayError,
    SafeGatewayClient,
    is_reread_transient_error,
    is_unknown_receipt_error,
)
from .time_utils import fingerprint12, format_iso, parse_iso

RIVERB_WRITE_BATCH_LIMIT = 500
SWIFTC_MAX_SKUS_PER_READ = 40
SWIFTC_MAX_CHARS_PER_READ = 900
SWIFTC_WRITE_BATCH_LIMIT = 500
CLOUDX_WRITE_BATCH_LIMIT = 500
REREAD_MAX_RETRIES = 2

CLOUDX_SUB_TYPES = frozenset({"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"})
CLOUDX_ADD_TYPES = frozenset({"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"})
RIVERB_VALID_TYPES = frozenset({"ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST"})
SWIFTC_VALID_TYPES = frozenset({1, 2, 101, 151, 203, 253})
SWIFTC_ECHO_TYPES = frozenset({151, 203, 253})


def _chunked(seq: list[Any], size: int) -> list[list[Any]]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def is_batch_managed_item(item: dict[str, Any]) -> bool:
    """动态识别百川仓级商品批次/效期开关（兼容 bool / 0/1 / '0'/'1' / 'true' / '是'）。"""
    val = item.get("is_batch_managed")
    if val is not None:
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
                return False
            return int(val) == 1
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "是", "yes", "y", "on")
        return False
    shelf = item.get("shelf_life_days")
    if shelf not in (None, "", 0, "0", False):
        try:
            return float(shelf) > 0
        except (TypeError, ValueError):
            return False
    return False


def to_decimal(val: Any) -> Decimal:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"invalid numeric value: {val!r}")
    if isinstance(val, Decimal):
        d = val
    elif isinstance(val, int):
        d = Decimal(val)
    elif isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            raise ValueError(f"NaN/Inf not allowed: {val!r}")
        d = Decimal(str(val))
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError("empty numeric string")
        d = Decimal(s)
    else:
        raise ValueError(f"unsupported numeric type: {type(val).__name__}")
    if d.is_nan() or d.is_infinite():
        raise ValueError(f"NaN/Inf Decimal not allowed: {val!r}")
    return d


def clamp_and_round_riverb_qty(raw_val: Any, min_qty: int = 0, max_qty: int = 99999) -> int:
    """百川数量规整铁律：先钳制 [0, 99999]，再按商业四舍五入（ROUND_HALF_UP）取整。"""
    d = to_decimal(raw_val)
    low = Decimal(min_qty)
    high = Decimal(max_qty)
    clamped = max(low, min(high, d))
    rounded = int(clamped.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(min_qty, min(max_qty, rounded))


def build_swiftc_chunks(
    sku_ids: list[str],
    max_count: int = SWIFTC_MAX_SKUS_PER_READ,
    max_chars: int = SWIFTC_MAX_CHARS_PER_READ,
) -> list[list[str]]:
    """按单批数量上限（<=40）与拼接字符数上限（<=900 < 1000）自适应切分捷通批量读请求。"""
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_chars = 0
    for raw_sku in sku_ids:
        sku = str(raw_sku)
        added_len = len(sku) if not cur else (len(sku) + 1)
        if cur and (len(cur) >= max_count or (cur_chars + added_len) > max_chars):
            chunks.append(cur)
            cur = [sku]
            cur_chars = len(sku)
        else:
            cur.append(sku)
            cur_chars += added_len
    if cur:
        chunks.append(cur)
    return chunks


def _is_already_exists_reason(reason: str) -> bool:
    r = str(reason or "").strip()
    rl = r.lower()
    return ("已全部存在" in r) or ("已存在" in r) or ("already exists" in rl)


class SyncEngine:
    """多平台库存同步核心引擎（实例级隔离，无全局可变状态）。"""

    def __init__(self, db: Database, gateway: SafeGatewayClient, role: str = "prod") -> None:
        self.db = db
        self.gateway = gateway
        self.role = (role or "prod").strip().lower()
        self._exec_lock = threading.RLock()

    @property
    def is_dev_role(self) -> bool:
        return self.role == "dev"

    # =========================================================================
    # 活跃拓扑与目标去重辅助
    # =========================================================================
    @staticmethod
    def _target_code_of(store: dict[str, Any]) -> str:
        wh = store.get("warehouse_code")
        return str(wh).strip() if wh and str(wh).strip() else str(store["store_code"])

    def _get_active_topology(self) -> tuple[list[dict[str, Any]], dict[tuple[str, str], str]]:
        stores = self.db.list_stores()
        active_stores = [s for s in stores if not s["excluded"]]

        grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        code_to_target: dict[tuple[str, str], str] = {}

        for s in active_stores:
            plat = s["platform"]
            tcode = self._target_code_of(s)
            grouped[(plat, tcode)].append(s)
            code_to_target[(plat, s["store_code"])] = tcode
            if s["warehouse_code"]:
                code_to_target[(plat, s["warehouse_code"])] = tcode

        active_targets: list[dict[str, Any]] = []
        for (plat, tcode), group in grouped.items():
            rep = next((x for x in group if x["is_base"]), group[0])
            active_targets.append(
                {
                    "platform": plat,
                    "target_code": tcode,
                    "store_code": rep["store_code"],
                    "warehouse_code": rep["warehouse_code"],
                    "is_base": any(x["is_base"] for x in group),
                }
            )
        return active_targets, code_to_target

    # =========================================================================
    # 统一 Job 调度入口
    # =========================================================================
    def run_job(
        self,
        job_id: str,
        now_iso: str,
        trigger: str = "manual",
        budget_sec: float | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        job_state = self.db.get_job_state(job_id)
        norm_trigger = str(trigger or "manual").strip().lower()
        if norm_trigger not in ("manual", "schedule"):
            norm_trigger = "manual"

        if not job_state["enabled"] and norm_trigger == "schedule" and not force:
            self.db.record_job_run(job_id, "skipped", now_iso, "paused", {})
            return {
                "ok": True,
                "skipped": True,
                "reason": "paused",
                "job_id": job_id,
                "status": "skipped",
                "message": "paused",
                "stats": {},
            }

        try:
            if job_id == "mapping_rebuild":
                stats = self.job_mapping_rebuild(now_iso)
            elif job_id == "combo_refresh":
                stats = self.job_combo_refresh(now_iso)
            elif job_id == "poll_capture":
                stats = self.job_poll_capture(now_iso, budget_sec=budget_sec)
            elif job_id == "broadcaster":
                stats = self.job_broadcaster(now_iso, trigger=norm_trigger)
            elif job_id == "full_calibration":
                stats = self.job_full_calibration(
                    now_iso, trigger=norm_trigger, budget_sec=budget_sec
                )
            elif job_id == "whitelist_daily":
                stats = self.job_whitelist_daily(now_iso)
            else:
                raise BusinessValidationError(404, f"unknown job_id: {job_id!r}")

            status = str(stats.pop("_job_status", "ok"))
            message = str(stats.pop("_job_message", "completed"))
            reason = stats.pop("_job_reason", None)
            is_skipped = status == "skipped"
            self.db.record_job_run(job_id, status, now_iso, message, stats)
            out: dict[str, Any] = {
                "ok": status in ("ok", "skipped"),
                "skipped": is_skipped,
                "job_id": job_id,
                "status": status,
                "message": message,
                "stats": stats,
            }
            if reason:
                out["reason"] = reason
            return out
        except BusinessValidationError:
            raise
        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            self.db.record_job_run(job_id, "failed", now_iso, msg, {})
            return {
                "ok": False,
                "skipped": False,
                "job_id": job_id,
                "status": "failed",
                "message": msg,
                "stats": {},
            }

    # =========================================================================
    # Job 1: mapping_rebuild
    # =========================================================================
    def job_mapping_rebuild(self, now_iso: str) -> dict[str, Any]:
        with self._exec_lock:
            rb_resp = self.gateway.riverb_export_tagged()
            sc_resp = self.gateway.swiftc_export_tagged()
            cx_resp = self.gateway.cloudx_export_catalog()

            rb_map: dict[str, dict[str, Any]] = {}
            for it in rb_resp.get("items") or []:
                bc = str(it.get("barcode") or "").strip()
                if bc:
                    rb_map[bc] = it

            sc_map: dict[str, dict[str, Any]] = {}
            for it in sc_resp.get("items") or []:
                bc = str(it.get("barcode") or "").strip()
                if bc:
                    sc_map[bc] = it

            cx_map: dict[str, dict[str, Any]] = {}
            for it in cx_resp.get("items") or []:
                bc = str(it.get("barcode") or "").strip()
                if bc:
                    cx_map[bc] = it

            union_barcodes = sorted(set(rb_map.keys()) | set(sc_map.keys()))

            with self.db.immediate_tx() as conn:
                prev_rows = conn.execute("SELECT barcode FROM sku_mapping;").fetchall()
                prev_set = {str(r["barcode"]) for r in prev_rows}
                combo_parent_rows = conn.execute(
                    "SELECT DISTINCT parent_barcode FROM combo_relations;"
                ).fetchall()
                combo_parents = {str(r["parent_barcode"]) for r in combo_parent_rows}

                new_set = set(union_barcodes)
                added = sorted(new_set - prev_set)
                removed = sorted(prev_set - new_set)

                conn.execute("DELETE FROM sku_mapping;")
                to_insert: list[tuple[Any, ...]] = []
                combo_count = 0
                for bc in union_barcodes:
                    rb = rb_map.get(bc)
                    sc = sc_map.get(bc)
                    cx = cx_map.get(bc)
                    name = (
                        (rb and rb.get("name"))
                        or (sc and sc.get("name"))
                        or (cx and cx.get("name"))
                        or ""
                    )
                    is_parent = bool(
                        is_batch_managed_item({"is_batch_managed": rb.get("is_combo_parent")})
                        if (rb and rb.get("is_combo_parent") is not None)
                        else False
                    ) or (bc in combo_parents)
                    if is_parent:
                        combo_count += 1
                    to_insert.append(
                        (
                            bc,
                            str(name),
                            str(rb["sku_id"]).strip() if rb and rb.get("sku_id") else None,
                            1 if rb is not None else 0,
                            1 if is_parent else 0,
                            str(sc["sku_id"]).strip() if sc and sc.get("sku_id") else None,
                            str(sc["spu_id"]).strip() if sc and sc.get("spu_id") else None,
                            1 if sc is not None else 0,
                            str(cx["sku_id"]).strip() if cx and cx.get("sku_id") else None,
                            now_iso,
                        )
                    )
                conn.executemany(
                    """
                    INSERT INTO sku_mapping(
                        barcode, name, riverb_sku_id, riverb_tagged, is_combo_parent,
                        swiftc_sku_id, swiftc_spu_id, swiftc_tagged, cloudx_sku_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    to_insert,
                )
                conn.execute(
                    """
                    INSERT INTO mapping_history(created_at, total_count, added_count, removed_count, barcodes_json)
                    VALUES (?, ?, ?, ?, ?);
                    """,
                    (now_iso, len(union_barcodes), len(added), len(removed), ",".join(union_barcodes)),
                )

            threshold = int(os.environ.get("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", "20"))
            if len(removed) > threshold:
                rev = fingerprint12(removed)
                self.db.upsert_alert(
                    ack_key="mapping-removal-spike",
                    ack_revision=rev,
                    severity="high",
                    title="同步范围商品大批量移出告警",
                    message=f"本次映射重建移出 {len(removed)} 个商品，超过安全阈值 {threshold}",
                    count=len(removed),
                    now_iso=now_iso,
                )
            else:
                self.db.clear_alert("mapping-removal-spike")

            return {
                "total": len(union_barcodes),
                "comboParents": combo_count,
                "added": len(added),
                "removed": len(removed),
                "riverbTagged": len(rb_map),
                "swiftcTagged": len(sc_map),
            }

    # =========================================================================
    # Job 2: combo_refresh
    # =========================================================================
    def job_combo_refresh(self, now_iso: str) -> dict[str, Any]:
        with self._exec_lock:
            resp = self.gateway.riverb_export_combo_relations()
            raw_rels = resp.get("relations") or []
            merged: dict[tuple[str, str], dict[str, Any]] = {}
            for r in raw_rels:
                p_bc = str(r.get("parent_barcode") or "").strip()
                c_bc = str(r.get("child_barcode") or "").strip()
                ratio = int(r.get("ratio") or 0)
                if not p_bc or not c_bc or ratio <= 0:
                    continue
                key = (p_bc, c_bc)
                if key not in merged:
                    merged[key] = {
                        "parent_barcode": p_bc,
                        "parent_sku": str(r.get("parent_sku") or ""),
                        "child_barcode": c_bc,
                        "child_sku": str(r.get("child_sku") or ""),
                        "ratio": ratio,
                    }
                else:
                    merged[key]["ratio"] += ratio

            with self.db.immediate_tx() as conn:
                conn.execute("DELETE FROM combo_relations;")
                conn.executemany(
                    """
                    INSERT INTO combo_relations(parent_barcode, parent_sku, child_barcode, child_sku, ratio)
                    VALUES (?, ?, ?, ?, ?);
                    """,
                    [
                        (
                            v["parent_barcode"],
                            v["parent_sku"],
                            v["child_barcode"],
                            v["child_sku"],
                            v["ratio"],
                        )
                        for v in merged.values()
                    ],
                )
                parents = sorted({v["parent_barcode"] for v in merged.values()})
                if parents:
                    placeholders = ",".join("?" for _ in parents)
                    conn.execute(
                        f"UPDATE sku_mapping SET is_combo_parent = 1 WHERE barcode IN ({placeholders});",
                        parents,
                    )

            return {"relations": len(merged), "parents": len({k[0] for k in merged})}

    # =========================================================================
    # Job 3: poll_capture (INC-01 热修闭环)
    # =========================================================================
    @staticmethod
    def _parse_cloudx_delta(flow: dict[str, Any]) -> tuple[bool, int]:
        op = str(flow.get("operate_type") or "").strip()
        cnt = abs(int(flow.get("moving_cnt") or 0))
        if op in CLOUDX_SUB_TYPES:
            return True, -cnt
        if op in CLOUDX_ADD_TYPES:
            return True, cnt
        return False, 0

    @staticmethod
    def _parse_riverb_delta(flow: dict[str, Any]) -> tuple[bool, int]:
        bt = str(flow.get("biz_type") or "").strip()
        if bt in RIVERB_VALID_TYPES:
            return True, int(flow.get("change_qty") or 0)
        return False, 0

    @staticmethod
    def _parse_swiftc_delta(flow: dict[str, Any]) -> tuple[bool, int]:
        raw_ft = flow.get("flow_type")
        try:
            ft = int(raw_ft)
        except (TypeError, ValueError):
            return False, 0
        if ft in SWIFTC_VALID_TYPES:
            return True, int(flow.get("change_num") or 0)
        return False, 0

    @staticmethod
    def _is_platform_signature_echo(platform: str, flow: dict[str, Any]) -> bool:
        if platform == "cloudx":
            remark = str(flow.get("remark") or "")
            operator = str(flow.get("operator") or "")
            return ("OMNISYNC:" in remark) or (operator == "omnisync_bot")
        if platform == "riverb":
            operator = str(flow.get("operator") or "")
            reason = str(flow.get("reason") or "")
            return (operator == "omnisync_bot") and ("OMNISYNC:" in reason)
        if platform == "swiftc":
            operator = str(flow.get("operator") or "")
            try:
                op_uid = int(flow.get("operator_uid") or 0)
            except (TypeError, ValueError):
                op_uid = 0
            try:
                ft = int(flow.get("flow_type") or 0)
            except (TypeError, ValueError):
                ft = 0
            return (operator == "omnisync_bot" or op_uid == 90001) and (ft in SWIFTC_ECHO_TYPES)
        return False

    @staticmethod
    def _is_eligible_by_mode(platform: str, flow: dict[str, Any], mode: str) -> bool:
        if mode == "legacy":
            return True
        if platform == "cloudx":
            op = str(flow.get("operate_type") or "").strip()
            remark = str(flow.get("remark") or "")
            if op in ("SALE_OUT", "SALE_REFUND"):
                return True
            return "需要同步" in remark
        if platform == "riverb":
            bt = str(flow.get("biz_type") or "").strip()
            operator = str(flow.get("operator") or "")
            if bt in ("ORDER_SALE", "ORDER_REFUND"):
                return True
            return bt == "MANUAL_ADJUST" and operator == "ai_sync"
        if platform == "swiftc":
            ft = int(flow.get("flow_type") or 0)
            operator = str(flow.get("operator") or "")
            try:
                op_uid = int(flow.get("operator_uid") or 0)
            except (TypeError, ValueError):
                op_uid = 0
            if ft in (1, 2):
                return True
            return operator == "ai_sync" or op_uid == 80001
        return False

    def job_poll_capture(self, now_iso: str, budget_sec: float | None = None) -> dict[str, Any]:
        with self._exec_lock:
            poll_max = max(1, int(os.environ.get("OMNISYNC_POLL_MAX_FLOWS", "200")))
            lag_sec = max(0, int(os.environ.get("OMNISYNC_SAFETY_LAG_SEC", "120")))
            lookback_sec = max(0, int(os.environ.get("OMNISYNC_SWIFTC_LOOKBACK_SEC", "1800")))

            now_dt = parse_iso(now_iso)
            hard_end_dt = now_dt - timedelta(seconds=lag_sec)
            hard_end_iso = format_iso(hard_end_dt)

            active_targets, code_to_target = self._get_active_topology()
            stores = [s for s in self.db.list_stores() if not s["excluded"]]
            cfg = self.db.get_config()
            broadcast_mode = cfg["broadcast_mode"]

            with self.db.read_conn() as conn:
                cur_rows = conn.execute("SELECT platform, scope_key, cursor_ts FROM poll_cursors;").fetchall()
                cursors = {(str(r["platform"]), str(r["scope_key"])): str(r["cursor_ts"]) for r in cur_rows}
                seen_rows = conn.execute("SELECT platform, flow_id FROM flow_seen;").fetchall()
                seen_set = {(str(r["platform"]), str(r["flow_id"])) for r in seen_rows}
                sku_rows = conn.execute("SELECT * FROM sku_mapping;").fetchall()
                sku_map = {str(r["barcode"]): dict(r) for r in sku_rows}
                led_rows = conn.execute(
                    "SELECT id, platform, target_code, barcode, delta FROM write_ledger "
                    "WHERE dry_run = 0 AND consumed = 0 ORDER BY id ASC;"
                ).fetchall()

            # 预载未消费真写台账队列，以便在分页循环内就地剔除回声（避免回声耗尽 poll_max 预算）
            ledger_pool: dict[tuple[str, str, str, int], deque[int]] = defaultdict(deque)
            for lr in led_rows:
                lkey = (
                    str(lr["platform"]),
                    str(lr["target_code"]),
                    str(lr["barcode"]),
                    int(lr["delta"]),
                )
                ledger_pool[lkey].append(int(lr["id"]))

            consumed_ledger_ids: list[int] = []
            seen_to_persist: list[tuple[str, str, str]] = []
            captured_non_echo: list[tuple[str, str, str, int, dict[str, Any], datetime]] = []
            new_cursors: dict[tuple[str, str], str] = {}

            echo_skipped = 0
            any_flow_capped = False
            swiftc_flow_capped = False

            def _resolve_barcode(plat: str, flow: dict[str, Any]) -> str:
                bc = str(flow.get("barcode") or "").strip()
                if bc:
                    return bc
                f_sku = str(flow.get("sku_id") or "").strip()
                if f_sku:
                    col = f"{plat}_sku_id"
                    return next(
                        (k for k, m in sku_map.items() if str(m.get(col) or "") == f_sku),
                        "",
                    )
                return ""

            def _check_and_consume_echo(
                plat: str, tcode: str, bc: str, delta: int, flow: dict[str, Any]
            ) -> bool:
                if self._is_platform_signature_echo(plat, flow):
                    q = ledger_pool.get((plat, tcode, bc, delta))
                    if q:
                        consumed_ledger_ids.append(q.popleft())
                    return True
                q = ledger_pool.get((plat, tcode, bc, delta))
                if q:
                    consumed_ledger_ids.append(q.popleft())
                    return True
                return False

            # 1) CloudX 分页拉取
            cx_stores = sorted({s["store_code"] for s in stores if s["platform"] == "cloudx"})
            if cx_stores:
                old_cur_iso = cursors.get(("cloudx", "__all__"))
                old_cur_dt = parse_iso(old_cur_iso) if old_cur_iso else (hard_end_dt - timedelta(days=1))
                if hard_end_dt >= old_cur_dt:
                    query_start = format_iso(old_cur_dt - timedelta(seconds=60))
                    cx_items: list[tuple[str, str, str, int, dict[str, Any], datetime]] = []
                    cx_capped = False
                    page = 1
                    page_size = 50
                    while page <= 500:
                        resp = self.gateway.cloudx_poll_flows(
                            cx_stores, query_start, hard_end_iso, page=page, page_size=page_size
                        )
                        flows = resp.get("flows") or []
                        for f in flows:
                            fid = str(f.get("flow_id") or "").strip()
                            scode = str(f.get("store_code") or "").strip()
                            if not fid or ("cloudx", fid) in seen_set:
                                continue
                            if ("cloudx", scode) not in code_to_target:
                                continue
                            f_dt = parse_iso(str(f.get("created_at") or now_iso))
                            if f_dt > hard_end_dt:
                                continue
                            tcode = code_to_target[("cloudx", scode)]
                            bc = _resolve_barcode("cloudx", f)
                            ok_d, delta = self._parse_cloudx_delta(f)
                            if not ok_d or delta == 0 or not bc:
                                seen_set.add(("cloudx", fid))
                                seen_to_persist.append(("cloudx", fid, format_iso(f_dt)))
                                continue
                            if _check_and_consume_echo("cloudx", tcode, bc, delta, f):
                                echo_skipped += 1
                                seen_set.add(("cloudx", fid))
                                seen_to_persist.append(("cloudx", fid, format_iso(f_dt)))
                                continue
                            if len(cx_items) >= poll_max:
                                cx_capped = True
                                break
                            seen_set.add(("cloudx", fid))
                            seen_to_persist.append(("cloudx", fid, format_iso(f_dt)))
                            cx_items.append(("cloudx", tcode, bc, delta, f, f_dt))
                        if cx_capped or not resp.get("has_more") or not flows:
                            break
                        page += 1

                    any_flow_capped = any_flow_capped or cx_capped
                    captured_non_echo.extend(cx_items)
                    if not cx_capped:
                        next_dt = max(old_cur_dt, hard_end_dt)
                    else:
                        if len(cx_items) >= 2 and cx_items[0][5] <= cx_items[-1][5]:
                            next_dt = max(old_cur_dt, min(hard_end_dt, cx_items[-1][5]))
                        else:
                            next_dt = old_cur_dt
                    new_cursors[("cloudx", "__all__")] = format_iso(next_dt)

            # 2) RiverB 按活跃共享仓逐仓采集
            rb_warehouses = sorted(
                {t["target_code"] for t in active_targets if t["platform"] == "riverb"}
            )
            rb_non_echo_total = 0
            for wh in rb_warehouses:
                if rb_non_echo_total >= poll_max:
                    any_flow_capped = True
                    break
                old_cur_iso = cursors.get(("riverb", wh))
                old_cur_dt = parse_iso(old_cur_iso) if old_cur_iso else (hard_end_dt - timedelta(days=1))
                if hard_end_dt < old_cur_dt:
                    continue
                query_start = format_iso(old_cur_dt - timedelta(seconds=60))
                wh_items: list[tuple[str, str, str, int, dict[str, Any], datetime]] = []
                wh_capped = False
                page = 1
                page_size = 50
                while page <= 500:
                    resp = self.gateway.riverb_poll_flows(
                        wh, query_start, hard_end_iso, page=page, page_size=page_size
                    )
                    flows = resp.get("flows") or []
                    for f in flows:
                        fid = str(f.get("flow_id") or "").strip()
                        f_wh = str(f.get("warehouse_code") or wh).strip()
                        if not fid or ("riverb", fid) in seen_set or f_wh != wh:
                            continue
                        f_dt = parse_iso(str(f.get("created_at") or now_iso))
                        if f_dt > hard_end_dt:
                            continue
                        bc = _resolve_barcode("riverb", f)
                        ok_d, delta = self._parse_riverb_delta(f)
                        if not ok_d or delta == 0 or not bc:
                            seen_set.add(("riverb", fid))
                            seen_to_persist.append(("riverb", fid, format_iso(f_dt)))
                            continue
                        if _check_and_consume_echo("riverb", wh, bc, delta, f):
                            echo_skipped += 1
                            seen_set.add(("riverb", fid))
                            seen_to_persist.append(("riverb", fid, format_iso(f_dt)))
                            continue
                        if rb_non_echo_total + len(wh_items) >= poll_max:
                            wh_capped = True
                            break
                        seen_set.add(("riverb", fid))
                        seen_to_persist.append(("riverb", fid, format_iso(f_dt)))
                        wh_items.append(("riverb", wh, bc, delta, f, f_dt))
                    if wh_capped or not resp.get("has_more") or not flows:
                        break
                    page += 1

                rb_non_echo_total += len(wh_items)
                any_flow_capped = any_flow_capped or wh_capped
                captured_non_echo.extend(wh_items)
                if not wh_capped:
                    next_dt = max(old_cur_dt, hard_end_dt)
                else:
                    if len(wh_items) >= 2 and wh_items[0][5] <= wh_items[-1][5]:
                        next_dt = max(old_cur_dt, min(hard_end_dt, wh_items[-1][5]))
                    else:
                        next_dt = old_cur_dt
                new_cursors[("riverb", wh)] = format_iso(next_dt)

            # 3) SwiftC 采集（INC-01：跨天收窄 end_date + 分页内前置过滤回声 + UTC 时区归一化 + 同秒洪峰零死锁）
            sc_stores = sorted({s["store_code"] for s in stores if s["platform"] == "swiftc"})
            if sc_stores:
                old_cur_iso = cursors.get(("swiftc", "__all__"))
                is_first_boot = old_cur_iso is None
                old_cur_dt = parse_iso(old_cur_iso) if old_cur_iso else (hard_end_dt - timedelta(hours=2))
                lookback_left_dt = (
                    (hard_end_dt - timedelta(days=1))
                    if is_first_boot
                    else (old_cur_dt - timedelta(seconds=lookback_sec))
                )

                # 当已有游标滞后跨越自然日且差距较大（>6h）时，按游标所在自然日收窄查询上界，杜绝跨多日倒序空翻百页
                if (
                    not is_first_boot
                    and old_cur_dt.date() < hard_end_dt.date()
                    and (hard_end_dt - old_cur_dt) > timedelta(hours=6)
                ):
                    if old_cur_dt.hour < 22:
                        window_end_dt = datetime(
                            old_cur_dt.year,
                            old_cur_dt.month,
                            old_cur_dt.day,
                            23,
                            59,
                            59,
                            tzinfo=timezone.utc,
                        )
                        next_day_start_dt = datetime(
                            old_cur_dt.year, old_cur_dt.month, old_cur_dt.day, tzinfo=timezone.utc
                        ) + timedelta(days=1)
                    else:
                        window_end_dt = min(hard_end_dt, old_cur_dt + timedelta(hours=6))
                        next_day_start_dt = window_end_dt
                else:
                    window_end_dt = max(old_cur_dt, hard_end_dt)
                    next_day_start_dt = min(hard_end_dt, window_end_dt)

                window_end_dt = min(hard_end_dt, window_end_dt) if hard_end_dt >= old_cur_dt else old_cur_dt
                start_date = lookback_left_dt.strftime("%Y-%m-%d")
                end_date = max(lookback_left_dt, window_end_dt).strftime("%Y-%m-%d")

                sc_items: list[tuple[str, str, str, int, dict[str, Any], datetime]] = []
                sc_capped = False
                reached_left_bound = False
                page = 1
                page_size = 50
                while page <= 500:
                    resp = self.gateway.swiftc_poll_flows(
                        sc_stores, start_date=start_date, end_date=end_date, page=page, page_size=page_size
                    )
                    flows = resp.get("flows") or []
                    for f in flows:
                        fid = str(f.get("flow_id") or "").strip()
                        scode = str(f.get("store_code") or "").strip()
                        f_dt = parse_iso(str(f.get("created_at") or now_iso))
                        # 超出当前窗口上界或安全滞后上界的流水不落 flow_seen，留待后续窗口推进消费
                        if f_dt > window_end_dt or f_dt > hard_end_dt:
                            continue
                        if f_dt < lookback_left_dt:
                            reached_left_bound = True
                            continue
                        if not fid or ("swiftc", fid) in seen_set:
                            continue
                        if ("swiftc", scode) not in code_to_target:
                            continue
                        tcode = code_to_target[("swiftc", scode)]
                        bc = _resolve_barcode("swiftc", f)
                        ok_d, delta = self._parse_swiftc_delta(f)
                        if not ok_d or delta == 0 or not bc:
                            seen_set.add(("swiftc", fid))
                            seen_to_persist.append(("swiftc", fid, format_iso(f_dt)))
                            continue
                        if _check_and_consume_echo("swiftc", tcode, bc, delta, f):
                            echo_skipped += 1
                            seen_set.add(("swiftc", fid))
                            seen_to_persist.append(("swiftc", fid, format_iso(f_dt)))
                            continue
                        if len(sc_items) >= poll_max:
                            sc_capped = True
                            break
                        seen_set.add(("swiftc", fid))
                        seen_to_persist.append(("swiftc", fid, format_iso(f_dt)))
                        sc_items.append(("swiftc", tcode, bc, delta, f, f_dt))
                    if sc_capped or reached_left_bound or not resp.get("has_more") or not flows:
                        break
                    page += 1

                swiftc_flow_capped = sc_capped
                any_flow_capped = any_flow_capped or sc_capped
                captured_non_echo.extend(sc_items)

                # 游标推进铁律：严禁超过 hard_end、严禁倒退；若触发单轮非回声封顶则保持原游标配合 flow_seen 续扫
                if not sc_capped:
                    target_next = min(hard_end_dt, max(old_cur_dt, next_day_start_dt))
                    if target_next < old_cur_dt:
                        target_next = old_cur_dt
                else:
                    target_next = old_cur_dt
                new_cursors[("swiftc", "__all__")] = format_iso(target_next)

            # 按时间正序持久化去重、台账核销、过滤入队及游标推进
            captured_non_echo.sort(key=lambda x: (x[5], str(x[4].get("flow_id") or "")))
            queued_count = 0

            with self.db.immediate_tx() as conn:
                combo_rows = conn.execute("SELECT * FROM combo_relations;").fetchall()
                combo_map: dict[str, list[tuple[str, int]]] = defaultdict(list)
                for cr in combo_rows:
                    combo_map[str(cr["parent_barcode"])].append(
                        (str(cr["child_barcode"]), int(cr["ratio"]))
                    )

                if seen_to_persist:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO flow_seen(platform, flow_id, created_at, seen_at)
                        VALUES (?, ?, ?, ?);
                        """,
                        [(p, fid, cts, now_iso) for (p, fid, cts) in seen_to_persist],
                    )

                if consumed_ledger_ids:
                    conn.executemany(
                        "UPDATE write_ledger SET consumed = 1 WHERE id = ?;",
                        [(lid,) for lid in consumed_ledger_ids],
                    )

                for plat, target_code, barcode, delta, flow, _ in captured_non_echo:
                    fid = str(flow.get("flow_id") or "").strip()
                    if not self._is_eligible_by_mode(plat, flow, broadcast_mode):
                        continue

                    is_parent = (barcode in combo_map) or bool(
                        sku_map.get(barcode, {}).get("is_combo_parent")
                    )
                    if is_parent:
                        for child_bc, ratio in combo_map.get(barcode, []):
                            child_delta = delta * ratio
                            if child_delta == 0:
                                continue
                            child_meta = sku_map.get(child_bc)
                            if not child_meta or child_meta.get("is_combo_parent"):
                                continue
                            conn.execute(
                                """
                                INSERT INTO queued_events(
                                    source_platform, source_target, barcode, delta, flow_id, status, created_at
                                ) VALUES (?, ?, ?, ?, ?, 'queued', ?);
                                """,
                                (plat, target_code, child_bc, child_delta, fid, now_iso),
                            )
                            queued_count += 1
                    else:
                        if barcode in sku_map:
                            conn.execute(
                                """
                                INSERT INTO queued_events(
                                    source_platform, source_target, barcode, delta, flow_id, status, created_at
                                ) VALUES (?, ?, ?, ?, ?, 'queued', ?);
                                """,
                                (plat, target_code, barcode, delta, fid, now_iso),
                            )
                            queued_count += 1

                for (plat, skey), cur_ts in new_cursors.items():
                    conn.execute(
                        """
                        INSERT INTO poll_cursors(platform, scope_key, cursor_ts, updated_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(platform, scope_key) DO UPDATE SET
                            cursor_ts = excluded.cursor_ts,
                            updated_at = excluded.updated_at;
                        """,
                        (plat, skey, cur_ts, now_iso),
                    )

            # INC-01 总览告警维护：触发单轮非回声封顶时暴露 swiftc-flow-capped，恢复后自动清除
            if swiftc_flow_capped or any_flow_capped:
                cur_sc = new_cursors.get(("swiftc", "__all__"), now_iso)
                rev = fingerprint12([f"flow-capped:{cur_sc}:{len(captured_non_echo)}"])
                self.db.upsert_alert(
                    ack_key="swiftc-flow-capped",
                    ack_revision=rev,
                    severity="mid",
                    title="捷通单轮非回声流水触发采集上限",
                    message=f"单轮捕获非回声流水达到上限 {poll_max}，将在后续轮次继续消费",
                    count=len(captured_non_echo),
                    now_iso=now_iso,
                )
            else:
                self.db.clear_alert("swiftc-flow-capped")

            return {
                "captured": len(captured_non_echo),
                "echoSkipped": echo_skipped,
                "flowCapped": bool(any_flow_capped),
                "queued": queued_count,
            }

    # =========================================================================
    # Job 4: broadcaster (INC-02 / INC-03 / INC-06 热修闭环)
    # =========================================================================
    def _collect_task_run_stats(self, task_ids: list[str]) -> dict[str, int]:
        if not task_ids:
            return {"written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}
        placeholders = ",".join("?" for _ in task_ids)
        with self.db.read_conn() as conn:
            rows = conn.execute(
                f"SELECT status, dry_run, reason FROM task_items WHERE task_id IN ({placeholders});",
                task_ids,
            ).fetchall()
        written = sum(1 for r in rows if r["status"] == "success" and not bool(r["dry_run"]))
        dry = sum(1 for r in rows if r["status"] == "success" and bool(r["dry_run"]))
        failed = sum(1 for r in rows if r["status"] == "failed")
        skipped = sum(1 for r in rows if r["status"] == "skipped")
        batch_skipped = sum(
            1 for r in rows if r["status"] == "skipped" and str(r["reason"] or "") == "batch_managed"
        )
        return {
            "written": written,
            "dry": dry,
            "failed": failed,
            "skipped": skipped,
            "batchSkipped": batch_skipped,
        }

    def job_broadcaster(self, now_iso: str, trigger: str = "manual") -> dict[str, Any]:
        with self._exec_lock:
            claim_token = uuid.uuid4().hex
            with self.db.immediate_tx() as conn:
                q_rows = conn.execute(
                    "SELECT * FROM queued_events WHERE status = 'queued' ORDER BY id ASC;"
                ).fetchall()
                if not q_rows:
                    return {
                        "events": 0,
                        "written": 0,
                        "dry": 0,
                        "failed": 0,
                        "skipped": 0,
                        "batchSkipped": 0,
                    }
                conn.execute(
                    "UPDATE queued_events SET status = 'processing', claim_token = ? WHERE status = 'queued';",
                    (claim_token,),
                )

                sku_rows = conn.execute("SELECT * FROM sku_mapping;").fetchall()
                sku_map = {str(r["barcode"]): dict(r) for r in sku_rows}
                combo_rows = conn.execute("SELECT * FROM combo_relations;").fetchall()
                combo_map: dict[str, list[tuple[str, int]]] = defaultdict(list)
                for cr in combo_rows:
                    combo_map[str(cr["parent_barcode"])].append(
                        (str(cr["child_barcode"]), int(cr["ratio"]))
                    )
                wl_rows = conn.execute("SELECT barcode FROM write_allowlist;").fetchall()
                allowlist = {str(r["barcode"]) for r in wl_rows}

            cfg = self.db.get_config()
            global_dry_run = bool(cfg["dry_run"] or self.is_dev_role)
            active_targets, _ = self._get_active_topology()

            src_deltas: dict[tuple[str, str, str], int] = defaultdict(int)
            for ev in q_rows:
                sp = str(ev["source_platform"])
                st = str(ev["source_target"])
                bc = str(ev["barcode"])
                d = int(ev["delta"])
                if bc in combo_map or bool(sku_map.get(bc, {}).get("is_combo_parent")):
                    for child_bc, ratio in combo_map.get(bc, []):
                        if child_bc in sku_map and not sku_map[child_bc].get("is_combo_parent"):
                            src_deltas[(sp, st, child_bc)] += d * ratio
                else:
                    src_deltas[(sp, st, bc)] += d

            src_deltas = {k: v for k, v in src_deltas.items() if v != 0}
            affected_barcodes = sorted({bc for (_, _, bc) in src_deltas.keys()})

            grouped_specs: dict[bool, list[dict[str, Any]]] = {False: [], True: []}
            for bc in affected_barcodes:
                m = sku_map.get(bc)
                if not m or m.get("is_combo_parent"):
                    continue
                is_dry = bool(global_dry_run or (bc not in allowlist))
                for tgt in active_targets:
                    tp = tgt["platform"]
                    tc = tgt["target_code"]
                    net_delta = sum(
                        d
                        for (sp, st, b), d in src_deltas.items()
                        if b == bc and (sp, st) != (tp, tc)
                    )
                    if net_delta == 0:
                        continue
                    sku_id = str(m.get(f"{tp}_sku_id") or "")
                    spu_id = str(m.get("swiftc_spu_id") or "") if tp == "swiftc" else ""
                    if not sku_id:
                        grouped_specs[is_dry].append(
                            {
                                "platform": tp,
                                "store_code": tgt["store_code"],
                                "warehouse_code": tgt["warehouse_code"],
                                "target_code": tc,
                                "barcode": bc,
                                "sku_id": "",
                                "spu_id": "",
                                "delta": net_delta,
                                "target_qty": None,
                                "status": "skipped",
                                "reason": "missing_mapping",
                                "dry_run": is_dry,
                            }
                        )
                    else:
                        grouped_specs[is_dry].append(
                            {
                                "platform": tp,
                                "store_code": tgt["store_code"],
                                "warehouse_code": tgt["warehouse_code"],
                                "target_code": tc,
                                "barcode": bc,
                                "sku_id": sku_id,
                                "spu_id": spu_id,
                                "delta": net_delta,
                                "target_qty": None,
                                "status": "pending",
                                "reason": "",
                                "dry_run": is_dry,
                            }
                        )

            created_task_ids: list[str] = []
            with self.db.immediate_tx() as conn:
                for is_dry, specs in grouped_specs.items():
                    if not specs:
                        continue
                    tid = f"T-{uuid.uuid4().hex[:12]}"
                    bcs = sorted({s["barcode"] for s in specs})
                    plats = sorted({s["platform"] for s in specs})
                    header_bc = bcs[0] if len(bcs) == 1 else "MULTI"
                    header_plat = plats[0] if len(plats) == 1 else "multi"
                    conn.execute(
                        """
                        INSERT INTO tasks(
                            task_id, type, trigger, platform, barcode, status,
                            item_count, success_count, failed_count, skipped_count,
                            dry_run, message, created_at
                        ) VALUES (?, 'broadcast', ?, ?, ?, 'queued', ?, 0, 0, 0, ?, '', ?);
                        """,
                        (tid, trigger, header_plat, header_bc, len(specs), int(is_dry), now_iso),
                    )
                    for idx, s in enumerate(specs, start=1):
                        iid = f"{tid}-{idx}"
                        conn.execute(
                            """
                            INSERT INTO task_items(
                                item_id, task_id, platform, store_code, warehouse_code, target_code,
                                barcode, sku_id, spu_id, delta, target_qty, status, reason, dry_run, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                            """,
                            (
                                iid,
                                tid,
                                s["platform"],
                                s["store_code"],
                                s["warehouse_code"],
                                s["target_code"],
                                s["barcode"],
                                s["sku_id"],
                                s["spu_id"],
                                s["delta"],
                                s["target_qty"],
                                s["status"],
                                s["reason"],
                                int(s["dry_run"]),
                                now_iso,
                            ),
                        )
                    created_task_ids.append(tid)

                primary_tid = created_task_ids[0] if created_task_ids else "NONE"
                conn.execute(
                    "UPDATE queued_events SET status = 'done', task_id = ? WHERE claim_token = ?;",
                    (primary_tid, claim_token),
                )

            if created_task_ids:
                self._execute_pending_tasks(created_task_ids, task_type="broadcast", now_iso=now_iso)

            run_stats = self._collect_task_run_stats(created_task_ids)
            run_stats["events"] = len(q_rows)
            return run_stats

    # =========================================================================
    # Job 5: full_calibration (INC-02 / INC-03 / INC-05 / INC-06 热修闭环)
    # =========================================================================
    def job_full_calibration(
        self, now_iso: str, trigger: str = "manual", budget_sec: float | None = None
    ) -> dict[str, Any]:
        with self._exec_lock:
            start_mono = time.monotonic()
            stores = [s for s in self.db.list_stores() if not s["excluded"]]
            base_stores = [s for s in stores if s["is_base"] and s["platform"] == "riverb"]
            if len(base_stores) != 1:
                return {
                    "_job_status": "failed",
                    "_job_message": "active unique riverb base store is required",
                    "written": 0,
                    "dry": 0,
                    "failed": 0,
                    "skipped": 0,
                    "batchSkipped": 0,
                    "rereadRetried": 0,
                    "rereadRetryOk": 0,
                    "unrun": 0,
                    "budgetHit": False,
                }
            base_store = base_stores[0]
            base_wh = self._target_code_of(base_store)
            active_targets, _ = self._get_active_topology()
            other_targets = [
                t
                for t in active_targets
                if not (t["platform"] == "riverb" and t["target_code"] == base_wh)
            ]

            with self.db.read_conn() as conn:
                sku_rows = conn.execute("SELECT * FROM sku_mapping;").fetchall()
                combo_rows = conn.execute(
                    "SELECT DISTINCT parent_barcode FROM combo_relations;"
                ).fetchall()
                combo_parents = {str(r["parent_barcode"]) for r in combo_rows}
                wl_rows = conn.execute("SELECT barcode FROM write_allowlist;").fetchall()
                allowlist = {str(r["barcode"]) for r in wl_rows}

            cfg = self.db.get_config()
            global_dry_run = bool(cfg["dry_run"] or self.is_dev_role)

            cal_mappings = [
                dict(r)
                for r in sku_rows
                if r["riverb_sku_id"]
                and not bool(r["is_combo_parent"])
                and str(r["barcode"]) not in combo_parents
            ]
            if not cal_mappings or not other_targets:
                return {
                    "written": 0,
                    "dry": 0,
                    "failed": 0,
                    "skipped": 0,
                    "batchSkipped": 0,
                    "rereadRetried": 0,
                    "rereadRetryOk": 0,
                    "unrun": 0,
                    "budgetHit": False,
                }

            def _budget_exceeded() -> bool:
                return budget_sec is not None and (time.monotonic() - start_mono) >= float(budget_sec)

            # Phase 1: 导出基准店快照
            base_resp = self.gateway.riverb_export_warehouse_stock(base_wh)
            base_by_bc: dict[str, Decimal] = {}
            base_by_sku: dict[str, Decimal] = {}
            for it in base_resp.get("items") or []:
                if is_batch_managed_item(it):
                    # 基准店开启批次品亦不强行校准覆盖分仓无批次库存
                    pass
                q_dec = to_decimal(it["qty"])
                if it.get("barcode"):
                    base_by_bc[str(it["barcode"]).strip()] = q_dec
                if it.get("sku_id"):
                    base_by_sku[str(it["sku_id"]).strip()] = q_dec

            base_missing_count = sum(
                1
                for m in cal_mappings
                if str(m["barcode"]).strip() not in base_by_bc
                and str(m["riverb_sku_id"]).strip() not in base_by_sku
            )

            # 按目标店/仓导出初始快照（支持预算耗尽提前顺延收口）
            unrun_target_keys: set[tuple[str, str]] = set()
            rb_snaps: dict[str, dict[str, dict[str, Any]]] = {}
            rb_snap_err: dict[str, str] = {}

            sc_all_skus = sorted(
                {str(m["swiftc_sku_id"]) for m in cal_mappings if m.get("swiftc_sku_id")}
            )
            sc_snaps: dict[str, dict[str, dict[str, Any]]] = {}
            sc_poison_err: dict[tuple[str, str], str] = {}
            sc_snap_err: dict[str, str] = {}

            cx_snaps: dict[str, dict[str, Decimal]] = {}
            cx_snap_err: dict[str, str] = {}

            for t in other_targets:
                tp, tc, sc_code = t["platform"], t["target_code"], t["store_code"]
                if _budget_exceeded():
                    unrun_target_keys.add((tp, tc))
                    continue
                if tp == "riverb":
                    try:
                        r = self.gateway.riverb_export_warehouse_stock(tc)
                        rb_snaps[tc] = {
                            str(x["sku_id"]).strip(): x
                            for x in (r.get("items") or [])
                            if x.get("sku_id")
                        }
                    except GatewayError as e:
                        rb_snap_err[tc] = f"HTTP {e.status}: {e.message}"
                elif tp == "swiftc" and sc_all_skus:
                    try:
                        smap, per_sku_errs, _, _ = self._swiftc_adaptive_read(
                            sc_code, sc_all_skus, allow_transient_retry=False
                        )
                        sc_snaps[sc_code] = smap
                        for p_sku, p_msg in per_sku_errs.items():
                            sc_poison_err[(sc_code, p_sku)] = p_msg
                    except GatewayError as e:
                        sc_snap_err[sc_code] = f"HTTP {e.status}: {e.message}"
                elif tp == "cloudx":
                    try:
                        r = self.gateway.cloudx_read_stock(sc_code)
                        cx_snaps[sc_code] = {
                            str(x["sku_id"]).strip(): to_decimal(x["qty"])
                            for x in (r.get("items") or [])
                            if x.get("sku_id")
                        }
                    except GatewayError as e:
                        cx_snap_err[sc_code] = f"HTTP {e.status}: {e.message}"

            ejec_targets = [
                t for t in other_targets if (t["platform"], t["target_code"]) not in unrun_target_keys
            ]

            grouped_specs: dict[bool, list[dict[str, Any]]] = {False: [], True: []}
            for m in cal_mappings:
                bc = str(m["barcode"]).strip()
                rb_sku = str(m["riverb_sku_id"]).strip()
                is_dry = bool(global_dry_run or (bc not in allowlist))

                if bc in base_by_bc:
                    base_qty = base_by_bc[bc]
                elif rb_sku in base_by_sku:
                    base_qty = base_by_sku[rb_sku]
                else:
                    for tgt in ejec_targets:
                        grouped_specs[is_dry].append(
                            {
                                "platform": tgt["platform"],
                                "store_code": tgt["store_code"],
                                "warehouse_code": tgt["warehouse_code"],
                                "target_code": tgt["target_code"],
                                "barcode": bc,
                                "sku_id": str(m.get(f"{tgt['platform']}_sku_id") or ""),
                                "spu_id": str(m.get("swiftc_spu_id") or "") if tgt["platform"] == "swiftc" else "",
                                "delta": 0,
                                "snapshot_qty": None,
                                "base_qty": None,
                                "target_qty": None,
                                "status": "skipped",
                                "reason": "base_missing_archive",
                                "dry_run": is_dry,
                            }
                        )
                    continue

                for tgt in ejec_targets:
                    tp = tgt["platform"]
                    tc = tgt["target_code"]
                    sc_code = tgt["store_code"]
                    sku_id = str(m.get(f"{tp}_sku_id") or "").strip()
                    spu_id = str(m.get("swiftc_spu_id") or "").strip() if tp == "swiftc" else ""
                    if not sku_id:
                        grouped_specs[is_dry].append(
                            {
                                "platform": tp,
                                "store_code": sc_code,
                                "warehouse_code": tgt["warehouse_code"],
                                "target_code": tc,
                                "barcode": bc,
                                "sku_id": "",
                                "spu_id": "",
                                "delta": 0,
                                "snapshot_qty": None,
                                "base_qty": float(base_qty),
                                "target_qty": None,
                                "status": "skipped",
                                "reason": "missing_mapping",
                                "dry_run": is_dry,
                            }
                        )
                        continue

                    if tp == "riverb":
                        if tc in rb_snap_err:
                            grouped_specs[is_dry].append(
                                {
                                    "platform": tp,
                                    "store_code": sc_code,
                                    "warehouse_code": tgt["warehouse_code"],
                                    "target_code": tc,
                                    "barcode": bc,
                                    "sku_id": sku_id,
                                    "spu_id": "",
                                    "delta": 0,
                                    "snapshot_qty": None,
                                    "base_qty": float(base_qty),
                                    "target_qty": None,
                                    "status": "failed",
                                    "reason": f"snapshot_failed: {rb_snap_err[tc]}",
                                    "dry_run": is_dry,
                                }
                            )
                            continue
                        snap_obj = rb_snaps.get(tc, {}).get(sku_id)
                        if not snap_obj:
                            grouped_specs[is_dry].append(
                                {
                                    "platform": tp,
                                    "store_code": sc_code,
                                    "warehouse_code": tgt["warehouse_code"],
                                    "target_code": tc,
                                    "barcode": bc,
                                    "sku_id": sku_id,
                                    "spu_id": "",
                                    "delta": 0,
                                    "snapshot_qty": None,
                                    "base_qty": float(base_qty),
                                    "target_qty": None,
                                    "status": "skipped",
                                    "reason": "missing_archive",
                                    "dry_run": is_dry,
                                }
                            )
                            continue
                        # 注意：即使快照标记批次，也交由写前实时重读动态核验或在此先过滤？
                        # 在写前重读阶段再根据最新实时返回判定 is_batch_managed，保证门店刚切换开关立即生效！
                        snap_cur = to_decimal(snap_obj["qty"])
                        diff_int = int((base_qty - snap_cur).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                        grouped_specs[is_dry].append(
                            {
                                "platform": tp,
                                "store_code": sc_code,
                                "warehouse_code": tgt["warehouse_code"],
                                "target_code": tc,
                                "barcode": bc,
                                "sku_id": sku_id,
                                "spu_id": "",
                                "delta": diff_int,
                                "snapshot_qty": float(snap_cur),
                                "base_qty": float(base_qty),
                                "target_qty": clamp_and_round_riverb_qty(base_qty),
                                "status": "pending",
                                "reason": "",
                                "dry_run": is_dry,
                            }
                        )
                    elif tp == "swiftc":
                        if sc_code in sc_snap_err:
                            grouped_specs[is_dry].append(
                                {
                                    "platform": tp,
                                    "store_code": sc_code,
                                    "warehouse_code": tgt["warehouse_code"],
                                    "target_code": tc,
                                    "barcode": bc,
                                    "sku_id": sku_id,
                                    "spu_id": spu_id,
                                    "delta": 0,
                                    "snapshot_qty": None,
                                    "base_qty": float(base_qty),
                                    "target_qty": None,
                                    "status": "failed",
                                    "reason": f"snapshot_failed: {sc_snap_err[sc_code]}",
                                    "dry_run": is_dry,
                                }
                            )
                            continue
                        if (sc_code, sku_id) in sc_poison_err:
                            grouped_specs[is_dry].append(
                                {
                                    "platform": tp,
                                    "store_code": sc_code,
                                    "warehouse_code": tgt["warehouse_code"],
                                    "target_code": tc,
                                    "barcode": bc,
                                    "sku_id": sku_id,
                                    "spu_id": spu_id,
                                    "delta": 0,
                                    "snapshot_qty": None,
                                    "base_qty": float(base_qty),
                                    "target_qty": None,
                                    "status": "failed",
                                    "reason": sc_poison_err[(sc_code, sku_id)],
                                    "dry_run": is_dry,
                                }
                            )
                            continue
                        s_item = sc_snaps.get(sc_code, {}).get(sku_id)
                        if not s_item:
                            grouped_specs[is_dry].append(
                                {
                                    "platform": tp,
                                    "store_code": sc_code,
                                    "warehouse_code": tgt["warehouse_code"],
                                    "target_code": tc,
                                    "barcode": bc,
                                    "sku_id": sku_id,
                                    "spu_id": spu_id,
                                    "delta": 0,
                                    "snapshot_qty": None,
                                    "base_qty": float(base_qty),
                                    "target_qty": None,
                                    "status": "skipped",
                                    "reason": "missing_archive",
                                    "dry_run": is_dry,
                                }
                            )
                            continue
                        snap_cur = to_decimal(s_item["qty"])
                        if s_item.get("spu_id"):
                            spu_id = str(s_item["spu_id"])
                        diff_int = int((base_qty - snap_cur).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                        grouped_specs[is_dry].append(
                            {
                                "platform": tp,
                                "store_code": sc_code,
                                "warehouse_code": tgt["warehouse_code"],
                                "target_code": tc,
                                "barcode": bc,
                                "sku_id": sku_id,
                                "spu_id": spu_id,
                                "delta": diff_int,
                                "snapshot_qty": float(snap_cur),
                                "base_qty": float(base_qty),
                                "target_qty": clamp_and_round_riverb_qty(base_qty),
                                "status": "pending",
                                "reason": "",
                                "dry_run": is_dry,
                            }
                        )
                    else:  # cloudx
                        if sc_code in cx_snap_err:
                            grouped_specs[is_dry].append(
                                {
                                    "platform": tp,
                                    "store_code": sc_code,
                                    "warehouse_code": tgt["warehouse_code"],
                                    "target_code": tc,
                                    "barcode": bc,
                                    "sku_id": sku_id,
                                    "spu_id": "",
                                    "delta": 0,
                                    "snapshot_qty": None,
                                    "base_qty": float(base_qty),
                                    "target_qty": None,
                                    "status": "failed",
                                    "reason": f"snapshot_failed: {cx_snap_err[sc_code]}",
                                    "dry_run": is_dry,
                                }
                            )
                            continue
                        if sku_id not in cx_snaps.get(sc_code, {}):
                            grouped_specs[is_dry].append(
                                {
                                    "platform": tp,
                                    "store_code": sc_code,
                                    "warehouse_code": tgt["warehouse_code"],
                                    "target_code": tc,
                                    "barcode": bc,
                                    "sku_id": sku_id,
                                    "spu_id": "",
                                    "delta": 0,
                                    "snapshot_qty": None,
                                    "base_qty": float(base_qty),
                                    "target_qty": None,
                                    "status": "skipped",
                                    "reason": "missing_archive",
                                    "dry_run": is_dry,
                                }
                            )
                            continue
                        snap_cur = cx_snaps[sc_code][sku_id]
                        diff_int = int((base_qty - snap_cur).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                        grouped_specs[is_dry].append(
                            {
                                "platform": tp,
                                "store_code": sc_code,
                                "warehouse_code": tgt["warehouse_code"],
                                "target_code": tc,
                                "barcode": bc,
                                "sku_id": sku_id,
                                "spu_id": "",
                                "delta": diff_int,
                                "snapshot_qty": float(snap_cur),
                                "base_qty": float(base_qty),
                                "target_qty": None,
                                "status": "skipped" if diff_int == 0 else "pending",
                                "reason": "already_aligned" if diff_int == 0 else "",
                                "dry_run": is_dry,
                            }
                        )

            created_task_ids: list[str] = []
            with self.db.immediate_tx() as conn:
                for is_dry, specs in grouped_specs.items():
                    if not specs:
                        continue
                    tid = f"C-{uuid.uuid4().hex[:12]}"
                    bcs = sorted({s["barcode"] for s in specs})
                    plats = sorted({s["platform"] for s in specs})
                    header_bc = bcs[0] if len(bcs) == 1 else "MULTI"
                    header_plat = plats[0] if len(plats) == 1 else "multi"
                    conn.execute(
                        """
                        INSERT INTO tasks(
                            task_id, type, trigger, platform, barcode, status,
                            item_count, success_count, failed_count, skipped_count,
                            dry_run, message, created_at
                        ) VALUES (?, 'calibration', ?, ?, ?, 'queued', ?, 0, 0, 0, ?, '', ?);
                        """,
                        (tid, trigger, header_plat, header_bc, len(specs), int(is_dry), now_iso),
                    )
                    for idx, s in enumerate(specs, start=1):
                        iid = f"{tid}-{idx}"
                        conn.execute(
                            """
                            INSERT INTO task_items(
                                item_id, task_id, platform, store_code, warehouse_code, target_code,
                                barcode, sku_id, spu_id, delta, snapshot_qty, base_qty, target_qty,
                                status, reason, dry_run, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                            """,
                            (
                                iid,
                                tid,
                                s["platform"],
                                s["store_code"],
                                s["warehouse_code"],
                                s["target_code"],
                                s["barcode"],
                                s["sku_id"],
                                s["spu_id"],
                                s["delta"],
                                s["snapshot_qty"],
                                s["base_qty"],
                                s["target_qty"],
                                s["status"],
                                s["reason"],
                                int(s["dry_run"]),
                                now_iso,
                            ),
                        )
                    created_task_ids.append(tid)

            exec_meta = {"rereadRetried": 0, "rereadRetryOk": 0, "phase2_unrun_targets": set()}
            if created_task_ids:
                exec_meta = self._execute_pending_tasks(
                    created_task_ids,
                    task_type="calibration",
                    now_iso=now_iso,
                    start_mono=start_mono,
                    budget_sec=budget_sec,
                )

            all_unrun = unrun_target_keys | exec_meta["phase2_unrun_targets"]
            unrun_count = len(all_unrun)
            run_stats = self._collect_task_run_stats(created_task_ids)
            run_stats["rereadRetried"] = int(exec_meta["rereadRetried"])
            run_stats["rereadRetryOk"] = int(exec_meta["rereadRetryOk"])
            run_stats["unrun"] = unrun_count
            run_stats["budgetHit"] = bool(unrun_count > 0)
            run_stats["baseMissing"] = base_missing_count
            run_stats["_job_message"] = (
                f"全量校准完成：基准店缺档 {base_missing_count} 个，写入 {run_stats['written']} 行，未执行 {unrun_count} 仓"
            )
            return run_stats

    # =========================================================================
    # Job 6: whitelist_daily (INC-04 热修闭环)
    # =========================================================================
    def job_whitelist_daily(self, now_iso: str) -> dict[str, Any]:
        with self._exec_lock:
            today_dt = parse_iso(now_iso)
            today_str = today_dt.strftime("%Y-%m-%d")

            # 1) 当晨（同一 UTC 自然日）mapping_rebuild 成功运行前置门禁
            mr_state = self.db.get_job_state("mapping_rebuild")
            mr_run_at = mr_state.get("last_run_at")
            mr_same_day = bool(
                mr_state.get("last_status") == "ok"
                and mr_run_at
                and parse_iso(str(mr_run_at)).strftime("%Y-%m-%d") == today_str
            )
            if not mr_same_day:
                return {
                    "_job_status": "skipped",
                    "_job_message": "upstream_mapping_not_ready",
                    "_job_reason": "upstream_mapping_not_ready",
                }

            add_cap = max(0, int(os.environ.get("OMNISYNC_WL_DAILY_ADD_CAP", "30")))
            shrink_pct = float(os.environ.get("OMNISYNC_WL_SHRINK_PCT", "0.05"))
            cutoff_date = (date.fromisoformat(today_str) - timedelta(days=7)).isoformat()

            with self.db.read_conn() as conn:
                combo_rows = conn.execute(
                    "SELECT DISTINCT parent_barcode FROM combo_relations;"
                ).fetchall()
                combo_parents = {str(r["parent_barcode"]) for r in combo_rows}

                m_rows = conn.execute("SELECT * FROM sku_mapping;").fetchall()
                scope_set: set[str] = set()
                for r in m_rows:
                    bc = str(r["barcode"]).strip()
                    if not bc or bool(r["is_combo_parent"]) or bc in combo_parents:
                        continue
                    has_any_map = any(
                        bool(r[col] and str(r[col]).strip())
                        for col in ("riverb_sku_id", "swiftc_sku_id", "cloudx_sku_id")
                    )
                    if has_any_map:
                        scope_set.add(bc)

                # 近 7 个自然日内发生过真实库存写入失败（dry_run=0, status='failed', 排除“已存在”）的商品
                f_rows = conn.execute(
                    """
                    SELECT ti.barcode, ti.reason, COALESCE(ti.created_at, t.created_at) AS ts
                    FROM task_items ti
                    JOIN tasks t ON t.task_id = ti.task_id
                    WHERE ti.status = 'failed' AND ti.dry_run = 0;
                    """
                ).fetchall()
                failed_7d: set[str] = set()
                for fr in f_rows:
                    if _is_already_exists_reason(str(fr["reason"] or "")):
                        continue
                    ts_str = str(fr["ts"] or "")
                    if not ts_str:
                        continue
                    f_date = parse_iso(ts_str).strftime("%Y-%m-%d")
                    if f_date >= cutoff_date:
                        failed_7d.add(str(fr["barcode"]).strip())

                wl_rows = conn.execute("SELECT barcode FROM write_allowlist;").fetchall()
                current_wl = {str(r["barcode"]).strip() for r in wl_rows if str(r["barcode"]).strip()}

                pend_rows = conn.execute(
                    "SELECT barcode, first_seen_date FROM wl_pending_removals;"
                ).fetchall()
                pending = {str(r["barcode"]): str(r["first_seen_date"]) for r in pend_rows}

                base_row = conn.execute(
                    "SELECT value FROM system_config WHERE key = 'wl_scope_baseline';"
                ).fetchone()
                prev_baseline = int(base_row["value"]) if (base_row and str(base_row["value"]).isdigit()) else None

            scope_size = len(scope_set)
            qualified_pool = scope_set - failed_7d

            # 2) 范围异常萎缩熔断判定（较最近健康基线缩水 > shrink_pct）
            shrink_triggered = False
            if prev_baseline is not None and prev_baseline > 0:
                if scope_size < prev_baseline * (1.0 - shrink_pct):
                    shrink_triggered = True

            # 3) 超范围商品连续两晚确认移除（注意：移除基准仅比对 scope_set，绝不拿 qualified_pool 误删近 7 日抖动品！）
            # 重新回到同步范围的商品立即撤销待移除标记
            out_of_scope = current_wl - scope_set
            removed: list[str] = []
            if shrink_triggered:
                # 熔断期间暂停一切移除，且保留原有合法待移除（仍须剔除已回归 scope_set 的条码）
                new_pending = {
                    bc: fdate
                    for bc, fdate in pending.items()
                    if bc in out_of_scope
                }
                new_baseline = None  # 严禁污染健康基线！
            else:
                new_pending = {}
                for bc in sorted(out_of_scope):
                    first_seen = pending.get(bc)
                    if first_seen and first_seen < today_str:
                        removed.append(bc)
                    else:
                        new_pending[bc] = first_seen or today_str
                new_baseline = scope_size

            # 4) 每日增量扩流（萎缩期间新增不受阻）
            add_candidates = sorted(qualified_pool - current_wl)
            added = add_candidates[:add_cap]
            backlog = max(0, len(add_candidates) - len(added))

            expected_wl = sorted((current_wl - set(removed)) | set(added))
            readback_count = self.db.apply_whitelist_daily_commit(
                expected_barcodes=expected_wl,
                new_pending=new_pending,
                new_baseline=new_baseline,
                now_iso=now_iso,
            )

            # 5) 告警升降维护
            if shrink_triggered:
                rev = fingerprint12([f"wl-shrink:{prev_baseline}:{scope_size}"])
                self.db.upsert_alert(
                    ack_key="wl-scope-shrink",
                    ack_revision=rev,
                    severity="high",
                    title="白名单有效同步范围异常萎缩熔断",
                    message=f"当晨有效同步范围 {scope_size} 较健康基线 {prev_baseline} 缩水超过 {shrink_pct * 100:.1f}%，已暂停移除动作并锁定原基线",
                    count=max(1, int(prev_baseline or 0) - scope_size),
                    now_iso=now_iso,
                )
            else:
                self.db.clear_alert("wl-scope-shrink")

            return {
                "added": len(added),
                "removed": len(removed),
                "backlog": backlog,
                "scopeSize": scope_size,
                "qualifiedPool": len(qualified_pool),
                "currentCount": readback_count,
                "shrinkTriggered": bool(shrink_triggered),
            }

    # =========================================================================
    # 捷通自适应分片 + 二分毒码隔离读取 & 有界瞬态重试封装
    # =========================================================================
    def _call_with_reread_retry(
        self, fn: Callable[[], dict[str, Any]], allow_retry: bool
    ) -> tuple[dict[str, Any], int, int]:
        """校准写前重读有界重试：瞬态通道故障最多重试 2 次；400/403 鉴权或结构错误零重试立即抛错。"""
        if not allow_retry:
            return fn(), 0, 0

        retried = 0
        try:
            return fn(), 0, 0
        except GatewayError as first_err:
            if not is_reread_transient_error(first_err):
                raise
            last_err = first_err
            for _ in range(REREAD_MAX_RETRIES):
                retried += 1
                time.sleep(0.015)
                try:
                    res = fn()
                    return res, retried, 1
                except GatewayError as next_err:
                    last_err = next_err
                    if not is_reread_transient_error(next_err):
                        raise
            raise RetryExhaustedGatewayError(last_err, retried) from last_err

    def _swiftc_adaptive_read(
        self, store_code: str, sku_ids: list[str], allow_transient_retry: bool = False
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str], int, int]:
        """捷通按店自适应批量读取：
        1. 自动按 <=40 SKU 且拼接长度 <=900 字符分片，page_size <= 40；
        2. 遇 400 POISON_CHUNK / 格式异常时自动二分降级，隔离毒化单品并恢复同片正常商品；
        3. 遇 5xx/连接不可达或 403 整店失败时向上抛出 GatewayError，绝不当成全店缺档 skipped！
        """
        found_items: dict[str, dict[str, Any]] = {}
        poison_errors: dict[str, str] = {}
        total_retried = 0
        total_retry_ok = 0

        def _read_slice(sub_skus: list[str], can_retry: bool) -> None:
            nonlocal total_retried, total_retry_ok
            psize = min(40, max(1, len(sub_skus)))
            try:
                resp, r_cnt, r_ok = self._call_with_reread_retry(
                    lambda: self.gateway.swiftc_bulk_read(store_code, sub_skus, page_size=psize),
                    allow_retry=can_retry,
                )
                total_retried += r_cnt
                total_retry_ok += r_ok
                for x in resp.get("items") or []:
                    if x.get("sku_id"):
                        found_items[str(x["sku_id"]).strip()] = x
            except RetryExhaustedGatewayError as rex:
                total_retried += rex.retried_count
                raise rex.inner
            except GatewayError as err:
                # 若分片报 400 结构错误且含多个 SKU，二分降级隔离毒化 SKU
                if err.status == 400 and len(sub_skus) > 1:
                    mid = len(sub_skus) // 2
                    _read_slice(sub_skus[:mid], False)
                    _read_slice(sub_skus[mid:], False)
                elif err.status == 400 and len(sub_skus) == 1:
                    poison_errors[sub_skus[0]] = f"poison_sku: HTTP {err.status}: {err.message}"
                else:
                    raise

        for ch in build_swiftc_chunks(sku_ids):
            _read_slice(ch, allow_transient_retry)

        return found_items, poison_errors, total_retried, total_retry_ok

    # =========================================================================
    # 按仓/店合批写前重读 + 意图落盘 + 批量写入（反 N+1）
    # =========================================================================
    def _execute_pending_tasks(
        self,
        task_ids: list[str],
        task_type: str,
        now_iso: str,
        start_mono: float | None = None,
        budget_sec: float | None = None,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "rereadRetried": 0,
            "rereadRetryOk": 0,
            "phase2_unrun_targets": set(),
        }
        if not task_ids:
            return meta
        placeholders = ",".join("?" for _ in task_ids)
        with self.db.read_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM task_items WHERE task_id IN ({placeholders}) AND status = 'pending' ORDER BY rowid ASC;",
                task_ids,
            ).fetchall()
        items = [dict(r) for r in rows]
        if items:
            meta = self._prepare_and_write_items(
                items,
                task_type=task_type,
                now_iso=now_iso,
                start_mono=start_mono,
                budget_sec=budget_sec,
            )

        with self.db.immediate_tx() as conn:
            for tid in task_ids:
                self.db.recompute_task_summary(conn, tid)
        return meta

    def _prepare_and_write_items(
        self,
        items: list[dict[str, Any]],
        task_type: str,
        now_iso: str,
        start_mono: float | None = None,
        budget_sec: float | None = None,
    ) -> dict[str, Any]:
        is_cal = task_type == "calibration"
        reread_retried = 0
        reread_retry_ok = 0
        unrun_targets: set[tuple[str, str]] = set()
        ready_items: list[dict[str, Any]] = []

        def _over_budget() -> bool:
            return (
                is_cal
                and start_mono is not None
                and budget_sec is not None
                and (time.monotonic() - start_mono) >= float(budget_sec)
            )

        # 1) RiverB 按仓合批读取 / 写前重读 + 动态批次过滤 + Decimal 规整
        rb_by_wh: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            if it["platform"] == "riverb":
                rb_by_wh[str(it["target_code"])].append(it)

        for wh, wh_items in rb_by_wh.items():
            if _over_budget():
                unrun_targets.add(("riverb", wh))
                with self.db.immediate_tx() as conn:
                    for it in wh_items:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', receipt_unknown = 0, reason = 'budget_deferred' WHERE item_id = ?;",
                            (it["item_id"],),
                        )
                continue

            sku_ids = sorted({str(x["sku_id"]).strip() for x in wh_items if x.get("sku_id")})
            try:
                resp, r_cnt, r_ok = self._call_with_reread_retry(
                    lambda wh_code=wh, skus=sku_ids: self.gateway.riverb_read_stock(wh_code, skus),
                    allow_retry=is_cal,
                )
                reread_retried += r_cnt
                reread_retry_ok += r_ok
                smap = {
                    str(x["sku_id"]).strip(): x
                    for x in (resp.get("items") or [])
                    if x.get("sku_id")
                }
            except RetryExhaustedGatewayError as rex:
                reread_retried += rex.retried_count
                err = rex.inner
                err_reason = f"reread_failed: HTTP {err.status}: {err.message}"
                with self.db.immediate_tx() as conn:
                    for it in wh_items:
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', receipt_unknown = 0, reason = ? WHERE item_id = ?;",
                            (err_reason, it["item_id"]),
                        )
                continue
            except GatewayError as err:
                err_reason = (
                    f"reread_failed: HTTP {err.status}: {err.message}"
                    if is_cal
                    else f"read_failed: HTTP {err.status}: {err.message}"
                )
                with self.db.immediate_tx() as conn:
                    for it in wh_items:
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', receipt_unknown = 0, reason = ? WHERE item_id = ?;",
                            (err_reason, it["item_id"]),
                        )
                continue

            for it in wh_items:
                sku = str(it["sku_id"]).strip()
                r_obj = smap.get(sku)
                if not r_obj:
                    with self.db.immediate_tx() as conn:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', receipt_unknown = 0, reason = 'missing_archive' WHERE item_id = ?;",
                            (it["item_id"],),
                        )
                    continue

                # INC-03 第一优先顺序：动态批次/效期过滤（在任何越界/取整之前执行，绝不写死本地表！）
                if is_batch_managed_item(r_obj):
                    with self.db.immediate_tx() as conn:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', receipt_unknown = 0, reason = 'batch_managed' WHERE item_id = ?;",
                            (it["item_id"],),
                        )
                    continue

                try:
                    reread_dec = to_decimal(r_obj["qty"])
                    if is_cal and it.get("base_qty") is not None and it.get("snapshot_qty") is not None:
                        raw_target = to_decimal(it["base_qty"]) + (
                            reread_dec - to_decimal(it["snapshot_qty"])
                        )
                    else:
                        raw_target = reread_dec + to_decimal(it["delta"])
                    target_int = clamp_and_round_riverb_qty(raw_target)
                    cur_rounded = clamp_and_round_riverb_qty(reread_dec)
                    applied_delta = target_int - cur_rounded
                except (ValueError, InvalidOperation) as verr:
                    with self.db.immediate_tx() as conn:
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', receipt_unknown = 0, reason = ? WHERE item_id = ?;",
                            (f"invalid_qty: {verr}", it["item_id"]),
                        )
                    continue

                if is_cal and reread_dec == Decimal(target_int) and applied_delta == 0:
                    with self.db.immediate_tx() as conn:
                        conn.execute(
                            "UPDATE task_items SET pre_qty = ?, target_qty = ?, delta = 0, status = 'skipped', receipt_unknown = 0, reason = 'already_aligned' WHERE item_id = ?;",
                            (float(reread_dec), target_int, it["item_id"]),
                        )
                    continue

                it["pre_qty"] = float(reread_dec)
                it["target_qty"] = target_int
                it["delta"] = applied_delta
                ready_items.append(it)

        # 2) SwiftC 按店自适应分片读取 + 毒码二分隔离 + 写前重读保护
        sc_by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            if it["platform"] == "swiftc":
                sc_by_store[str(it["store_code"])].append(it)

        for sc, sc_items in sc_by_store.items():
            tcode_sc = str(sc_items[0]["target_code"])
            if _over_budget():
                unrun_targets.add(("swiftc", tcode_sc))
                with self.db.immediate_tx() as conn:
                    for it in sc_items:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', receipt_unknown = 0, reason = 'budget_deferred' WHERE item_id = ?;",
                            (it["item_id"],),
                        )
                continue

            sku_ids = sorted({str(x["sku_id"]).strip() for x in sc_items if x.get("sku_id")})
            try:
                smap_sc, poison_sc, r_cnt, r_ok = self._swiftc_adaptive_read(
                    sc, sku_ids, allow_transient_retry=is_cal
                )
                reread_retried += r_cnt
                reread_retry_ok += r_ok
            except GatewayError as err:
                err_reason = (
                    f"reread_failed: HTTP {err.status}: {err.message}"
                    if is_cal
                    else f"read_failed: HTTP {err.status}: {err.message}"
                )
                with self.db.immediate_tx() as conn:
                    for it in sc_items:
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', receipt_unknown = 0, reason = ? WHERE item_id = ?;",
                            (err_reason, it["item_id"]),
                        )
                continue

            for it in sc_items:
                sku = str(it["sku_id"]).strip()
                if sku in poison_sc:
                    with self.db.immediate_tx() as conn:
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', receipt_unknown = 0, reason = ? WHERE item_id = ?;",
                            (poison_sc[sku], it["item_id"]),
                        )
                    continue
                if sku not in smap_sc:
                    with self.db.immediate_tx() as conn:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', receipt_unknown = 0, reason = 'missing_archive' WHERE item_id = ?;",
                            (it["item_id"],),
                        )
                    continue
                reread_dec = to_decimal(smap_sc[sku]["qty"])
                if smap_sc[sku].get("spu_id"):
                    it["spu_id"] = str(smap_sc[sku]["spu_id"])
                if is_cal and it.get("base_qty") is not None and it.get("snapshot_qty") is not None:
                    raw_target = to_decimal(it["base_qty"]) + (
                        reread_dec - to_decimal(it["snapshot_qty"])
                    )
                    target_int = clamp_and_round_riverb_qty(raw_target)
                    cur_rounded = clamp_and_round_riverb_qty(reread_dec)
                    applied_delta = target_int - cur_rounded
                else:
                    applied_delta = int(it["delta"])
                    target_int = int(reread_dec) + applied_delta

                if is_cal and reread_dec == Decimal(target_int) and applied_delta == 0:
                    with self.db.immediate_tx() as conn:
                        conn.execute(
                            "UPDATE task_items SET pre_qty = ?, target_qty = ?, delta = 0, status = 'skipped', receipt_unknown = 0, reason = 'already_aligned' WHERE item_id = ?;",
                            (float(reread_dec), target_int, it["item_id"]),
                        )
                    continue

                it["pre_qty"] = float(reread_dec)
                it["target_qty"] = target_int
                it["delta"] = applied_delta
                ready_items.append(it)

        # 3) CloudX 增量项准备（支持 budget_sec 检查）
        cx_by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            if it["platform"] == "cloudx":
                cx_by_store[str(it["store_code"])].append(it)

        for cx_sc, cx_items in cx_by_store.items():
            tcode_cx = str(cx_items[0]["target_code"])
            if _over_budget():
                unrun_targets.add(("cloudx", tcode_cx))
                with self.db.immediate_tx() as conn:
                    for it in cx_items:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', receipt_unknown = 0, reason = 'budget_deferred' WHERE item_id = ?;",
                            (it["item_id"],),
                        )
                continue

            if is_cal and any(int(x.get("attempt_count") or 0) > 0 for x in cx_items):
                try:
                    cx_r = self.gateway.cloudx_read_stock(cx_sc)
                    cx_m = {
                        str(x["sku_id"]).strip(): to_decimal(x["qty"])
                        for x in (cx_r.get("items") or [])
                        if x.get("sku_id")
                    }
                except GatewayError as err:
                    with self.db.immediate_tx() as conn:
                        for it in cx_items:
                            conn.execute(
                                "UPDATE task_items SET status = 'failed', receipt_unknown = 0, reason = ? WHERE item_id = ?;",
                                (f"read_failed: HTTP {err.status}: {err.message}", it["item_id"]),
                            )
                    continue
                for it in cx_items:
                    if str(it["sku_id"]).strip() in cx_m and it.get("base_qty") is not None:
                        cur_cx = cx_m[str(it["sku_id"]).strip()]
                        it["pre_qty"] = float(cur_cx)
                        it["delta"] = int(
                            (to_decimal(it["base_qty"]) - cur_cx).quantize(
                                Decimal("1"), rounding=ROUND_HALF_UP
                            )
                        )
                    ready_items.append(it)
            else:
                for it in cx_items:
                    if is_cal and it.get("snapshot_qty") is not None:
                        it["pre_qty"] = float(it["snapshot_qty"])
                    ready_items.append(it)

        # 4) 分流演练项与实写项（INC-06：role=dev 强制全部走 dry_run 分支，绝不调用平台写接口！）
        dry_items = [it for it in ready_items if bool(it["dry_run"]) or self.is_dev_role]
        real_items = [it for it in ready_items if not (bool(it["dry_run"]) or self.is_dev_role)]

        if dry_items:
            with self.db.immediate_tx() as conn:
                for it in dry_items:
                    conn.execute(
                        """
                        UPDATE task_items
                        SET pre_qty = ?, target_qty = ?, delta = ?, spu_id = ?, dry_run = 1,
                            status = 'success', receipt_unknown = 0, reason = 'dry_run'
                        WHERE item_id = ?;
                        """,
                        (
                            it.get("pre_qty"),
                            it.get("target_qty"),
                            int(it["delta"]),
                            it.get("spu_id") or "",
                            it["item_id"],
                        ),
                    )
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO write_ledger(
                            platform, target_code, barcode, delta, target_qty,
                            dry_run, consumed, task_id, item_id, created_at
                        ) VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?, ?);
                        """,
                        (
                            it["platform"],
                            it["target_code"],
                            it["barcode"],
                            int(it["delta"]),
                            it.get("target_qty"),
                            it["task_id"],
                            it["item_id"],
                            now_iso,
                        ),
                    )

        # 5) 实写项：按 (platform, target/store, task_id) 合批调用（反 N+1 + 写前意图落盘）
        batches: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for it in real_items:
            group_key = (
                str(it["target_code"]) if it["platform"] == "riverb" else str(it["store_code"])
            )
            batches[(str(it["platform"]), group_key, str(it["task_id"]))].append(it)

        for (plat, gkey, tid), group_items in batches.items():
            limit = (
                RIVERB_WRITE_BATCH_LIMIT
                if plat == "riverb"
                else (SWIFTC_WRITE_BATCH_LIMIT if plat == "swiftc" else CLOUDX_WRITE_BATCH_LIMIT)
            )
            for chunk in _chunked(group_items, limit):
                with self.db.immediate_tx() as conn:
                    for it in chunk:
                        conn.execute(
                            """
                            UPDATE task_items
                            SET pre_qty = ?, target_qty = ?, delta = ?, spu_id = ?,
                                status = 'inflight', receipt_unknown = 1, intent_ts = ?,
                                attempt_count = attempt_count + 1
                            WHERE item_id = ?;
                            """,
                            (
                                it.get("pre_qty"),
                                it.get("target_qty"),
                                int(it["delta"]),
                                it.get("spu_id") or "",
                                now_iso,
                                it["item_id"],
                            ),
                        )

                reason_marker = f"OMNISYNC:{tid}"
                try:
                    if plat == "cloudx":
                        rows = [
                            {
                                "store_code": it["store_code"],
                                "sku_id": it["sku_id"],
                                "barcode": it["barcode"],
                                "delta": int(it["delta"]),
                            }
                            for it in chunk
                        ]
                        resp = self.gateway.cloudx_delta_write(rows, reason=reason_marker)
                    elif plat == "riverb":
                        rows = [
                            {
                                "warehouse_code": it["target_code"],
                                "sku_id": it["sku_id"],
                                "barcode": it["barcode"],
                                "target_qty": int(it["target_qty"]),
                            }
                            for it in chunk
                        ]
                        resp = self.gateway.riverb_abs_write(
                            rows, reason=reason_marker, operator="omnisync_bot"
                        )
                    else:
                        rows = [
                            {
                                "store_code": it["store_code"],
                                "sku_id": it["sku_id"],
                                "spu_id": it.get("spu_id") or "",
                                "barcode": it["barcode"],
                                "target_qty": int(it["target_qty"]),
                            }
                            for it in chunk
                        ]
                        resp = self.gateway.swiftc_abs_write(
                            rows, operator="omnisync_bot", operator_uid=90001
                        )
                    self._apply_write_row_results(plat, chunk, resp.get("row_results") or [], now_iso)
                except GatewayError as err:
                    unknown = is_unknown_receipt_error(err)
                    rr_in_err = err.payload.get("row_results") if isinstance(err.payload, dict) else None
                    if not unknown and isinstance(rr_in_err, list) and rr_in_err:
                        self._apply_write_row_results(plat, chunk, rr_in_err, now_iso)
                    else:
                        with self.db.immediate_tx() as conn:
                            for it in chunk:
                                conn.execute(
                                    """
                                    UPDATE task_items
                                    SET status = 'failed', receipt_unknown = ?, reason = ?
                                    WHERE item_id = ?;
                                    """,
                                    (1 if unknown else 0, f"HTTP {err.status}: {err.message}", it["item_id"]),
                                )

        return {
            "rereadRetried": reread_retried,
            "rereadRetryOk": reread_retry_ok,
            "phase2_unrun_targets": unrun_targets,
        }

    def _apply_write_row_results(
        self,
        platform: str,
        chunk: list[dict[str, Any]],
        row_results: list[dict[str, Any]],
        now_iso: str,
    ) -> None:
        by_sku: dict[tuple[str, str], dict[str, Any]] = {}
        by_bc: dict[tuple[str, str], dict[str, Any]] = {}
        code_field = "warehouse_code" if platform == "riverb" else "store_code"
        for rr in row_results:
            c = str(rr.get(code_field) or "")
            if rr.get("sku_id"):
                by_sku[(c, str(rr["sku_id"]))] = rr
            if rr.get("barcode"):
                by_bc[(c, str(rr["barcode"]))] = rr

        with self.db.immediate_tx() as conn:
            for it in chunk:
                expected_code = str(it["target_code"] if platform == "riverb" else it["store_code"])
                rr = by_sku.get((expected_code, str(it["sku_id"]))) or by_bc.get(
                    (expected_code, str(it["barcode"]))
                )
                if rr and rr.get("ok") is True:
                    conn.execute(
                        "UPDATE task_items SET status = 'success', receipt_unknown = 0, reason = '' WHERE item_id = ?;",
                        (it["item_id"],),
                    )
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO write_ledger(
                            platform, target_code, barcode, delta, target_qty,
                            dry_run, consumed, task_id, item_id, created_at
                        ) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?, ?);
                        """,
                        (
                            it["platform"],
                            it["target_code"],
                            it["barcode"],
                            int(it["delta"]),
                            it.get("target_qty"),
                            it["task_id"],
                            it["item_id"],
                            now_iso,
                        ),
                    )
                else:
                    err_msg = str((rr or {}).get("error") or "write_rejected")
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', receipt_unknown = 0, reason = ? WHERE item_id = ?;",
                        (err_msg, it["item_id"]),
                    )

    # =========================================================================
    # HTTP 504 / 超时未知回执对账 & 任务重试 & 进程中断自愈恢复
    # =========================================================================
    def _reconcile_unknown_items(
        self, unknown_items: list[dict[str, Any]], now_iso: str
    ) -> list[dict[str, Any]]:
        need_rewrite: list[dict[str, Any]] = []
        now_dt = parse_iso(now_iso)

        grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for it in unknown_items:
            gkey = str(it["target_code"] if it["platform"] == "riverb" else it["store_code"])
            grouped[(str(it["platform"]), gkey)].append(it)

        for (plat, gkey), g_items in grouped.items():
            intent_dts = [
                parse_iso(str(x["intent_ts"])) if x.get("intent_ts") else (now_dt - timedelta(minutes=10))
                for x in g_items
            ]
            min_intent_dt = min(intent_dts) - timedelta(seconds=10)
            start_iso = format_iso(min_intent_dt - timedelta(minutes=5))
            end_iso = format_iso(now_dt + timedelta(minutes=5))

            try:
                if plat == "cloudx":
                    f_resp = self.gateway.cloudx_poll_flows([gkey], start_iso, end_iso, page=1, page_size=200)
                    flows = f_resp.get("flows") or []
                    stock_map: dict[str, int] | None = None
                    if any(x.get("pre_qty") is not None for x in g_items):
                        s_resp = self.gateway.cloudx_read_stock(gkey)
                        stock_map = {
                            str(s["sku_id"]): int(round(float(s["qty"])))
                            for s in (s_resp.get("items") or [])
                            if s.get("sku_id")
                        }

                    for it in g_items:
                        tid = str(it["task_id"])
                        it_dt = parse_iso(str(it["intent_ts"])) - timedelta(seconds=5) if it.get("intent_ts") else min_intent_dt
                        applied = False
                        other_delta = 0
                        for f in flows:
                            if str(f.get("sku_id") or "") != str(it["sku_id"]) and str(f.get("barcode") or "") != str(it["barcode"]):
                                continue
                            f_dt = parse_iso(str(f.get("created_at") or now_iso))
                            ok_d, fd = self._parse_cloudx_delta(f)
                            if not ok_d:
                                continue
                            remark = str(f.get("remark") or "")
                            if f"OMNISYNC:{tid}" in remark or (
                                self._is_platform_signature_echo("cloudx", f)
                                and f_dt >= it_dt
                                and fd == int(it["delta"])
                            ):
                                applied = True
                                break
                            if f_dt >= it_dt and not self._is_platform_signature_echo("cloudx", f):
                                other_delta += fd

                        if not applied and stock_map is not None and it.get("pre_qty") is not None and int(it["delta"]) != 0:
                            cur_q = stock_map.get(str(it["sku_id"]))
                            if cur_q is not None and cur_q == int(round(float(it["pre_qty"]))) + other_delta + int(it["delta"]):
                                applied = True

                        if applied:
                            self._mark_reconciled_success(it, now_iso)
                        else:
                            need_rewrite.append(it)

                elif plat == "riverb":
                    f_resp = self.gateway.riverb_poll_flows(gkey, start_iso, end_iso, page=1, page_size=200)
                    flows = f_resp.get("flows") or []
                    sku_ids = sorted({str(x["sku_id"]) for x in g_items if x.get("sku_id")})
                    s_resp = self.gateway.riverb_read_stock(gkey, sku_ids)
                    stock_map = {
                        str(s["sku_id"]): clamp_and_round_riverb_qty(s["qty"])
                        for s in (s_resp.get("items") or [])
                        if s.get("sku_id")
                    }

                    for it in g_items:
                        tid = str(it["task_id"])
                        it_dt = parse_iso(str(it["intent_ts"])) - timedelta(seconds=5) if it.get("intent_ts") else min_intent_dt
                        applied = False
                        other_delta = 0
                        for f in flows:
                            if str(f.get("sku_id") or "") != str(it["sku_id"]) and str(f.get("barcode") or "") != str(it["barcode"]):
                                continue
                            f_dt = parse_iso(str(f.get("created_at") or now_iso))
                            ok_d, fd = self._parse_riverb_delta(f)
                            if not ok_d:
                                continue
                            reason = str(f.get("reason") or "")
                            if f"OMNISYNC:{tid}" in reason or (
                                self._is_platform_signature_echo("riverb", f)
                                and f_dt >= it_dt
                                and fd == int(it["delta"])
                            ):
                                applied = True
                                break
                            if f_dt >= it_dt and not self._is_platform_signature_echo("riverb", f):
                                other_delta += fd

                        if not applied and it.get("target_qty") is not None:
                            cur_q = stock_map.get(str(it["sku_id"]))
                            pre_rounded = (
                                clamp_and_round_riverb_qty(it["pre_qty"])
                                if it.get("pre_qty") is not None
                                else None
                            )
                            if (
                                cur_q is not None
                                and pre_rounded != int(it["target_qty"])
                                and cur_q == int(it["target_qty"]) + other_delta
                            ):
                                applied = True

                        if applied:
                            self._mark_reconciled_success(it, now_iso)
                        else:
                            need_rewrite.append(it)

                else:  # swiftc
                    start_d = (min_intent_dt - timedelta(days=1)).strftime("%Y-%m-%d")
                    end_d = (now_dt + timedelta(days=1)).strftime("%Y-%m-%d")
                    f_resp = self.gateway.swiftc_poll_flows([gkey], start_date=start_d, end_date=end_d, page=1, page_size=200)
                    flows = f_resp.get("flows") or []
                    sku_ids = sorted({str(x["sku_id"]) for x in g_items if x.get("sku_id")})
                    smap_sc, _, _, _ = self._swiftc_adaptive_read(gkey, sku_ids, allow_transient_retry=False)
                    stock_map = {k: int(round(float(v["qty"]))) for k, v in smap_sc.items()}

                    for it in g_items:
                        it_dt = parse_iso(str(it["intent_ts"])) - timedelta(seconds=5) if it.get("intent_ts") else min_intent_dt
                        applied = False
                        other_delta = 0
                        for f in flows:
                            if str(f.get("sku_id") or "") != str(it["sku_id"]) and str(f.get("barcode") or "") != str(it["barcode"]):
                                continue
                            f_dt = parse_iso(str(f.get("created_at") or now_iso))
                            ok_d, fd = self._parse_swiftc_delta(f)
                            if not ok_d:
                                continue
                            if (
                                self._is_platform_signature_echo("swiftc", f)
                                and f_dt >= it_dt
                                and fd == int(it["delta"])
                            ):
                                applied = True
                                break
                            if f_dt >= it_dt and not self._is_platform_signature_echo("swiftc", f):
                                other_delta += fd

                        if not applied and it.get("target_qty") is not None:
                            cur_q = stock_map.get(str(it["sku_id"]))
                            pre_rounded = int(round(float(it["pre_qty"]))) if it.get("pre_qty") is not None else None
                            if (
                                cur_q is not None
                                and pre_rounded != int(it["target_qty"])
                                and cur_q == int(it["target_qty"]) + other_delta
                            ):
                                applied = True

                        if applied:
                            self._mark_reconciled_success(it, now_iso)
                        else:
                            need_rewrite.append(it)

            except GatewayError as err:
                with self.db.immediate_tx() as conn:
                    for it in g_items:
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', receipt_unknown = 1, reason = ? WHERE item_id = ?;",
                            (f"reconcile_read_failed: HTTP {err.status}: {err.message}", it["item_id"]),
                        )

        return need_rewrite

    def _mark_reconciled_success(self, it: dict[str, Any], now_iso: str) -> None:
        with self.db.immediate_tx() as conn:
            conn.execute(
                "UPDATE task_items SET status = 'success', receipt_unknown = 0, reason = 'reconciled_upstream_applied' WHERE item_id = ?;",
                (it["item_id"],),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO write_ledger(
                    platform, target_code, barcode, delta, target_qty,
                    dry_run, consumed, task_id, item_id, created_at
                ) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?, ?);
                """,
                (
                    it["platform"],
                    it["target_code"],
                    it["barcode"],
                    int(it["delta"]),
                    it.get("target_qty"),
                    it["task_id"],
                    it["item_id"],
                    now_iso,
                ),
            )

    def retry_task(self, task_id: str, now_iso: str) -> dict[str, Any]:
        with self._exec_lock:
            with self.db.immediate_tx() as conn:
                t_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?;", (task_id,)).fetchone()
                if not t_row:
                    raise BusinessValidationError(404, f"task_id {task_id!r} not found")
                task_type = str(t_row["type"])
                f_rows = conn.execute(
                    "SELECT * FROM task_items WHERE task_id = ? AND status = 'failed' ORDER BY rowid ASC;",
                    (task_id,),
                ).fetchall()
                if not f_rows:
                    return self.db.recompute_task_summary(conn, task_id)
                conn.execute(
                    "UPDATE task_items SET status = 'inflight' WHERE task_id = ? AND status = 'failed';",
                    (task_id,),
                )

            failed_items = [dict(r) for r in f_rows]
            unknown_items = [it for it in failed_items if bool(it.get("receipt_unknown"))]
            known_failed = [it for it in failed_items if not bool(it.get("receipt_unknown"))]

            to_rewrite = list(known_failed)
            if unknown_items:
                unapplied = self._reconcile_unknown_items(unknown_items, now_iso=now_iso)
                to_rewrite.extend(unapplied)

            if to_rewrite:
                self._prepare_and_write_items(to_rewrite, task_type=task_type, now_iso=now_iso)

            with self.db.immediate_tx() as conn:
                return self.db.recompute_task_summary(conn, task_id)

    def recover_inflight(self, now_iso: str) -> dict[str, int]:
        with self._exec_lock:
            with self.db.immediate_tx() as conn:
                cur_orphan = conn.execute(
                    """
                    UPDATE queued_events
                    SET status = 'queued', claim_token = NULL
                    WHERE status = 'processing'
                      AND (task_id IS NULL OR NOT EXISTS (SELECT 1 FROM tasks t WHERE t.task_id = queued_events.task_id));
                    """
                )
                orphan_events = cur_orphan.rowcount

                inflight_rows = conn.execute(
                    """
                    SELECT ti.*, t.type AS task_type
                    FROM task_items ti
                    JOIN tasks t ON t.task_id = ti.task_id
                    WHERE ti.status IN ('inflight', 'pending', 'queued', 'running')
                    ORDER BY ti.rowid ASC;
                    """
                ).fetchall()

            if not inflight_rows:
                return {"orphan_events_reset": orphan_events, "recovered_items": 0}

            by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in inflight_rows:
                by_task[str(r["task_id"])].append(dict(r))

            for tid, t_items in by_task.items():
                ttype = str(t_items[0].get("task_type") or "broadcast")
                unknown_part = [
                    x
                    for x in t_items
                    if x["status"] in ("inflight", "running") and bool(x.get("receipt_unknown"))
                ]
                pending_part = [
                    x
                    for x in t_items
                    if not (x["status"] in ("inflight", "running") and bool(x.get("receipt_unknown")))
                ]

                to_exec = list(pending_part)
                if unknown_part:
                    to_exec.extend(self._reconcile_unknown_items(unknown_part, now_iso=now_iso))
                if to_exec:
                    self._prepare_and_write_items(to_exec, task_type=ttype, now_iso=now_iso)
                with self.db.immediate_tx() as conn:
                    self.db.recompute_task_summary(conn, tid)

            return {"orphan_events_reset": orphan_events, "recovered_items": len(inflight_rows)}


class RetryExhaustedGatewayError(Exception):
    """内部携带重试次数元数据的异常包装器。"""

    def __init__(self, inner: GatewayError, retried_count: int) -> None:
        super().__init__(str(inner))
        self.inner = inner
        self.retried_count = int(retried_count)
