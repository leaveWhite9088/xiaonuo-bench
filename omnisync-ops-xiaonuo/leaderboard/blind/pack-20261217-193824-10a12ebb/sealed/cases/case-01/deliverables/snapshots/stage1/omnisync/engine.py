# -*- coding: utf-8 -*-
"""库存同步核心引擎（omnisync/engine.py）。

职责涵盖：
- 活跃拓扑解析（共享仓去重、排除 excluded 门店、唯一基准店）
- 商品并集映射重建（mapping_rebuild）与移出告警、组合品展开配置（combo_refresh）
- 三平台增量轮询捕获（poll_capture）：云象正数方向判定、百川逐仓拉取、捷通安全滞后钳制与回看去重、双保险回声抑制（平台特征 + write_ledger 真写逐笔消费）、strict/legacy 广播资格过滤、组合父展开子
- 按目标仓/门店真正合批读写广播（broadcaster）与夜间全量校准（full_calibration）
- HTTP 504/超时未知写回执上游对账幂等收敛与进程中途崩溃重启自愈
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import json
import sqlite3
import threading
import uuid
from typing import Any

from gateway_sdk import GatewayClient, GatewayError

from .db import STAGE1_JOBS, Database
from .utils import add_seconds, env_int, fingerprint_12, format_iso_utc, parse_iso_utc

CLOUDX_SUB_TYPES = {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}
CLOUDX_ADD_TYPES = {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}
CLOUDX_SYS_TYPES = {"SALE_OUT", "SALE_REFUND"}

RIVERB_SYS_TYPES = {"ORDER_SALE", "ORDER_REFUND"}
RIVERB_MANUAL_TYPES = {"MANUAL_ADJUST"}

SWIFTC_SYS_TYPES = {1, 2}
SWIFTC_MANUAL_TYPES = {101}
SWIFTC_BULK_TYPES = {151, 203, 253}


def _riverb_target_code(store: dict[str, Any]) -> str:
    wh = store.get("warehouse_code")
    return str(wh).strip() if wh and str(wh).strip() else str(store["store_code"]).strip()


class SyncEngine:
    """多平台库存同步引擎。"""

    def __init__(self, db: Database, gw: GatewayClient) -> None:
        self.db = db
        self.gw = gw
        self._exec_lock = threading.RLock()
        self.supported_jobs = set(STAGE1_JOBS)
        self.db.ensure_jobs_registered(self.supported_jobs)
        # 服务启动时自动收敛上次异常中断遗留的在途写状态
        self.recover_inflight_on_startup()

    # ------------------------------------------------------------------
    # 拓扑辅助
    # ------------------------------------------------------------------
    def _active_topology(self) -> dict[str, Any]:
        """解析活跃门店拓扑：彻底摘除 excluded=true 门店，百川按目标仓码去重。"""
        all_stores = self.db.list_stores()
        active = [s for s in all_stores if not s["excluded"]]
        cloudx_stores = [s for s in active if s["platform"] == "cloudx"]
        swiftc_stores = [s for s in active if s["platform"] == "swiftc"]
        riverb_stores = [s for s in active if s["platform"] == "riverb"]

        base_store: dict[str, Any] | None = None
        for s in riverb_stores:
            if s["is_base"]:
                base_store = s
                break

        # 百川活跃写入目标按 target_code（warehouse_code 优先，否则 store_code）去重
        # 若某共享仓包含 base_store，优先用 base_store 代表或确定性取第一家代表门店记录在 task_items
        riverb_targets: dict[str, dict[str, Any]] = {}
        for s in sorted(riverb_stores, key=lambda x: (0 if x["is_base"] else 1, x["store_code"])):
            tcode = _riverb_target_code(s)
            if tcode not in riverb_targets:
                riverb_targets[tcode] = {
                    "target_code": tcode,
                    "rep_store_code": s["store_code"],
                    "warehouse_code": s["warehouse_code"],
                    "is_base": bool(s["is_base"]),
                }
            elif s["is_base"]:
                riverb_targets[tcode]["is_base"] = True

        # 构建 riverb store_code / warehouse_code -> target_code 反查
        riverb_code_to_target: dict[str, str] = {}
        for s in riverb_stores:
            tc = _riverb_target_code(s)
            riverb_code_to_target[s["store_code"]] = tc
            if s["warehouse_code"]:
                riverb_code_to_target[s["warehouse_code"]] = tc

        return {
            "cloudx_stores": cloudx_stores,
            "swiftc_stores": swiftc_stores,
            "riverb_stores": riverb_stores,
            "riverb_targets": riverb_targets,
            "riverb_code_to_target": riverb_code_to_target,
            "base_store": base_store,
        }

    def _load_mappings(self) -> dict[str, dict[str, Any]]:
        with self.db.read_conn() as conn:
            rows = conn.execute("SELECT * FROM sku_mapping;").fetchall()
        return {r["barcode"]: dict(r) for r in rows}

    def _load_combo_map(self) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
        """返回 (parent_barcode -> [{child_barcode, child_sku, ratio}], combo_parent_barcodes_set)。"""
        with self.db.read_conn() as conn:
            rel_rows = conn.execute(
                "SELECT parent_barcode, parent_sku, child_barcode, child_sku, ratio FROM combo_relations;"
            ).fetchall()
            p_rows = conn.execute(
                "SELECT barcode FROM sku_mapping WHERE is_combo_parent = 1;"
            ).fetchall()
        by_parent: dict[str, list[dict[str, Any]]] = defaultdict(list)
        parents = {r["barcode"] for r in p_rows}
        for r in rel_rows:
            pb = r["parent_barcode"]
            parents.add(pb)
            by_parent[pb].append(
                {
                    "parent_barcode": pb,
                    "parent_sku": r["parent_sku"],
                    "child_barcode": r["child_barcode"],
                    "child_sku": r["child_sku"],
                    "ratio": int(r["ratio"]),
                }
            )
        return dict(by_parent), parents

    def _load_allowlist_set(self) -> set[str]:
        with self.db.read_conn() as conn:
            rows = conn.execute("SELECT barcode FROM write_allowlist;").fetchall()
        return {r["barcode"] for r in rows}

    # ------------------------------------------------------------------
    # 启动中断恢复（Crash Recovery）
    # ------------------------------------------------------------------
    def recover_inflight_on_startup(self) -> None:
        """在启动时检查是否存在中途崩溃遗留的 task_items (write_state in ('pending','in_flight')) 并幂等收敛。"""
        with self._exec_lock:
            with self.db.read_conn() as conn:
                rows = conn.execute(
                    """
                    SELECT DISTINCT ti.task_id
                    FROM task_items ti
                    JOIN tasks t ON t.task_id = ti.task_id
                    WHERE ti.status IN ('queued', 'in_flight')
                       OR ti.write_state = 'in_flight'
                       OR t.status IN ('queued', 'running');
                    """
                ).fetchall()
            now_iso = format_iso_utc(parse_iso_utc(None))
            for r in rows:
                try:
                    self._execute_or_reconcile_task(r["task_id"], now_iso=now_iso, is_retry_or_recovery=True)
                except Exception:
                    # 网关尚未就绪或不可达时，将状态安全落为 failed 以支持后续 /retry 对账恢复
                    self._mark_inflight_as_failed_for_later_retry(r["task_id"], now_iso)

    def _mark_inflight_as_failed_for_later_retry(self, task_id: str, now_iso: str) -> None:
        with self.db.write_tx() as conn:
            conn.execute(
                """
                UPDATE task_items
                SET status = 'failed',
                    reason = COALESCE(NULLIF(reason, ''), 'interrupted_before_receipt'),
                    updated_at = ?
                WHERE task_id = ? AND status IN ('queued', 'in_flight');
                """,
                (now_iso, task_id),
            )
            self._recompute_task_summary_conn(conn, task_id, now_iso)

    # ------------------------------------------------------------------
    # Job 统一调度入口
    # ------------------------------------------------------------------
    def run_job(
        self,
        job_id: str,
        *,
        trigger: str = "manual",
        budget_sec: float | None = None,
        force: bool = False,
        now_dt: datetime,
    ) -> dict[str, Any]:
        if job_id not in self.supported_jobs:
            raise LookupError(f"未知 job_id: {job_id}")

        job_info = self.db.get_job(job_id)
        if job_info and (not job_info["enabled"]) and trigger == "schedule" and not force:
            return {"ok": True, "skipped": True, "reason": "paused", "job_id": job_id, "status": "skipped"}

        now_iso = format_iso_utc(now_dt)
        with self._exec_lock:
            try:
                if job_id == "mapping_rebuild":
                    stats, msg = self._job_mapping_rebuild(now_dt)
                elif job_id == "combo_refresh":
                    stats, msg = self._job_combo_refresh(now_dt)
                elif job_id == "poll_capture":
                    stats, msg = self._job_poll_capture(now_dt, budget_sec=budget_sec)
                elif job_id == "broadcaster":
                    stats, msg = self._job_broadcaster(now_dt, trigger=trigger)
                elif job_id == "full_calibration":
                    stats, msg = self._job_full_calibration(now_dt, trigger=trigger)
                else:
                    raise LookupError(f"未实现的 job_id: {job_id}")

                self.db.record_job_run(job_id, "ok", now_iso, msg, stats)
                return {"job_id": job_id, "status": "ok", "message": msg, "stats": stats}
            except Exception as e:
                err_msg = f"{type(e).__name__}: {e}"
                self.db.record_job_run(job_id, "failed", now_iso, err_msg, {"error": err_msg})
                raise

    # ------------------------------------------------------------------
    # Job 1 & 2: mapping_rebuild & combo_refresh
    # ------------------------------------------------------------------
    def _job_combo_refresh(self, now_dt: datetime) -> tuple[dict[str, Any], str]:
        resp = self.gw.riverb_export_combo_relations()
        relations = resp.get("relations") or []
        now_iso = format_iso_utc(now_dt)

        parent_barcodes: set[str] = set()
        rows_to_insert: list[tuple[Any, ...]] = []
        for rel in relations:
            pb = str(rel.get("parent_barcode") or "").strip()
            cb = str(rel.get("child_barcode") or "").strip()
            ratio = int(rel.get("ratio") or 0)
            if not pb or not cb or ratio <= 0:
                continue
            parent_barcodes.add(pb)
            rows_to_insert.append(
                (
                    pb,
                    str(rel.get("parent_sku") or "").strip() or None,
                    cb,
                    str(rel.get("child_sku") or "").strip() or None,
                    ratio,
                )
            )

        with self.db.write_tx() as conn:
            conn.execute("DELETE FROM combo_relations;")
            conn.executemany(
                """
                INSERT OR REPLACE INTO combo_relations(parent_barcode, parent_sku, child_barcode, child_sku, ratio)
                VALUES (?, ?, ?, ?, ?);
                """,
                rows_to_insert,
            )
            # 同步确保父商品在 sku_mapping 中若存在则标记 is_combo_parent = 1
            for pb in parent_barcodes:
                conn.execute(
                    "UPDATE sku_mapping SET is_combo_parent = 1, updated_at = ? WHERE barcode = ?;",
                    (now_iso, pb),
                )

        stats = {"relations": len(rows_to_insert), "parents": len(parent_barcodes)}
        return stats, f"组合品关系刷新完成（{len(parent_barcodes)} 个父商品，{len(rows_to_insert)} 条子商品比例）"

    def _job_mapping_rebuild(self, now_dt: datetime) -> tuple[dict[str, Any], str]:
        rb_resp = self.gw.riverb_export_tagged()
        sc_resp = self.gw.swiftc_export_tagged()
        cx_resp = self.gw.cloudx_export_catalog()
        # 顺带拉取组合装关系（若网关支持），避免尚未单独执行 combo_refresh 时漏标父商品
        combo_rels: list[dict[str, Any]] = []
        try:
            c_resp = self.gw.riverb_export_combo_relations()
            combo_rels = c_resp.get("relations") or []
        except Exception:
            combo_rels = []

        rb_items = {str(x["barcode"]).strip(): x for x in (rb_resp.get("items") or []) if str(x.get("barcode") or "").strip()}
        sc_items = {str(x["barcode"]).strip(): x for x in (sc_resp.get("items") or []) if str(x.get("barcode") or "").strip()}
        cx_items = {str(x["barcode"]).strip(): x for x in (cx_resp.get("items") or []) if str(x.get("barcode") or "").strip()}

        combo_parents_from_rel = {
            str(r.get("parent_barcode") or "").strip()
            for r in combo_rels
            if str(r.get("parent_barcode") or "").strip()
        }

        # 并集范围 = 百川标签商品 ∪ 捷通标签商品（云象只作条码匹配接收方，不主动扩大同步范围）
        union_barcodes = sorted(set(rb_items.keys()) | set(sc_items.keys()))
        now_iso = format_iso_utc(now_dt)

        # 读取上一版有效同步范围（非组合父商品）用于移出比对
        with self.db.read_conn() as conn:
            prev_rows = conn.execute("SELECT barcode FROM sku_mapping WHERE is_combo_parent = 0;").fetchall()
            existing_combo_parents = {
                r["parent_barcode"]
                for r in conn.execute("SELECT DISTINCT parent_barcode FROM combo_relations;").fetchall()
            }
        prev_scope = {r["barcode"] for r in prev_rows}
        known_combo_parents = combo_parents_from_rel | existing_combo_parents

        new_records: list[tuple[Any, ...]] = []
        new_scope: set[str] = set()
        for bc in union_barcodes:
            rb = rb_items.get(bc)
            sc = sc_items.get(bc)
            cx = cx_items.get(bc)
            is_parent = bool((rb and rb.get("is_combo_parent")) or (bc in known_combo_parents))
            if not is_parent:
                new_scope.add(bc)
            name = (rb and rb.get("name")) or (sc and sc.get("name")) or (cx and cx.get("name")) or bc
            new_records.append(
                (
                    bc,
                    str(name),
                    str(rb["sku_id"]) if rb and rb.get("sku_id") else None,
                    1 if rb is not None else 0,
                    1 if is_parent else 0,
                    str(sc["sku_id"]) if sc and sc.get("sku_id") else None,
                    str(sc["spu_id"]) if sc and sc.get("spu_id") else None,
                    1 if sc is not None else 0,
                    str(cx["sku_id"]) if cx and cx.get("sku_id") else None,
                    now_iso,
                )
            )

        added_set = new_scope - prev_scope
        removed_set = prev_scope - new_scope

        with self.db.write_tx() as conn:
            conn.execute("DELETE FROM sku_mapping;")
            conn.executemany(
                """
                INSERT INTO sku_mapping(
                    barcode, name, riverb_sku_id, riverb_tagged, is_combo_parent,
                    swiftc_sku_id, swiftc_spu_id, swiftc_tagged, cloudx_sku_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                new_records,
            )
            if combo_rels:
                conn.execute("DELETE FROM combo_relations;")
                for rel in combo_rels:
                    pb = str(rel.get("parent_barcode") or "").strip()
                    cb = str(rel.get("child_barcode") or "").strip()
                    ratio = int(rel.get("ratio") or 0)
                    if pb and cb and ratio > 0:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO combo_relations(parent_barcode, parent_sku, child_barcode, child_sku, ratio)
                            VALUES (?, ?, ?, ?, ?);
                            """,
                            (
                                pb,
                                str(rel.get("parent_sku") or "").strip() or None,
                                cb,
                                str(rel.get("child_sku") or "").strip() or None,
                                ratio,
                            ),
                        )

        # 每日映射移出保护告警
        threshold = env_int("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", 20)
        removed_cnt = len(removed_set)
        if prev_scope and removed_cnt > threshold:
            rev = fingerprint_12(removed_set)
            self.db.upsert_alert(
                ack_key="mapping-removal-spike",
                ack_revision=rev,
                severity="high",
                title="商品映射单次移出数量异常激增",
                message=f"本次映射重建移出 {removed_cnt} 个同步商品（超过阈值 {threshold}），请核查标签导出是否异常。",
                count=removed_cnt,
                now_iso=now_iso,
            )
        elif removed_cnt == 0 or (prev_scope and removed_cnt <= threshold):
            self.db.clear_alert("mapping-removal-spike", now_iso)

        stats = {
            "total_scope": len(new_scope),
            "added": len(added_set),
            "removed": removed_cnt,
            "combo_parents": len(union_barcodes) - len(new_scope),
        }
        return stats, f"映射重建完成：有效同步范围 {len(new_scope)} 个商品（新增 {len(added_set)}，移出 {removed_cnt}）"

    # ------------------------------------------------------------------
    # Job 3: poll_capture（增量捕获、回声抑制、广播资格过滤与组合展开）
    # ------------------------------------------------------------------
    def _get_cursor(self, cursor_key: str) -> str | None:
        with self.db.read_conn() as conn:
            r = conn.execute("SELECT cursor_ts FROM poll_cursors WHERE cursor_key = ?;", (cursor_key,)).fetchone()
        return str(r["cursor_ts"]) if r else None

    def _save_cursor(self, cursor_key: str, platform: str, target_code: str, new_ts: str, now_iso: str) -> None:
        with self.db.write_tx() as conn:
            old = conn.execute("SELECT cursor_ts FROM poll_cursors WHERE cursor_key = ?;", (cursor_key,)).fetchone()
            if old and parse_iso_utc(old["cursor_ts"]) > parse_iso_utc(new_ts):
                # 游标绝不倒退
                return
            conn.execute(
                """
                INSERT INTO poll_cursors(cursor_key, platform, target_code, cursor_ts, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cursor_key) DO UPDATE SET
                    cursor_ts = excluded.cursor_ts,
                    updated_at = excluded.updated_at;
                """,
                (cursor_key, platform, target_code, new_ts, now_iso),
            )

    def _is_flow_seen(self, conn: sqlite3.Connection, platform: str, flow_id: str) -> bool:
        r = conn.execute(
            "SELECT 1 FROM flow_seen WHERE platform = ? AND flow_id = ?;",
            (platform, flow_id),
        ).fetchone()
        return r is not None

    def _try_consume_ledger_echo(
        self,
        conn: sqlite3.Connection,
        *,
        platform: str,
        target_code: str,
        barcode: str,
        delta: int,
        stock_after: int | None = None,
    ) -> bool:
        """第二道回声抑制：匹配未消费的真写台账（dry_run=0 且 consumed=0），单次核销。"""
        rows = conn.execute(
            """
            SELECT id, delta, target_qty
            FROM write_ledger
            WHERE platform = ? AND target_code = ? AND barcode = ?
              AND dry_run = 0 AND consumed = 0
            ORDER BY id ASC;
            """,
            (platform, target_code, barcode),
        ).fetchall()
        for r in rows:
            w_delta = r["delta"]
            w_target = r["target_qty"]
            matched = False
            if w_delta is not None and int(w_delta) == int(delta):
                matched = True
            elif stock_after is not None and w_target is not None and int(w_target) == int(stock_after):
                # 当绝对值写期间发生漂移或只按目标值对账时
                if w_delta is None or (int(w_delta) * int(delta) > 0):
                    matched = True
            if matched:
                conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?;", (int(r["id"]),))
                return True
        return False

    def _is_platform_echo(self, platform: str, flow: dict[str, Any]) -> bool:
        """第一道回声抑制：平台原生操作人 / 备注特征标记。"""
        op = str(flow.get("operator") or "").strip()
        if platform == "cloudx":
            remark = str(flow.get("remark") or "")
            return op == "omnisync_bot" or ("OMNISYNC:" in remark)
        if platform == "riverb":
            reason = str(flow.get("reason") or "")
            return op == "omnisync_bot" and ("OMNISYNC:" in reason)
        if platform == "swiftc":
            uid = int(flow.get("operator_uid") or 0)
            ftype = int(flow.get("flow_type") or 0)
            return (op == "omnisync_bot" or uid == 90001) and (ftype in SWIFTC_BULK_TYPES)
        return False

    def _extract_flow_delta_and_eligibility(
        self,
        platform: str,
        flow: dict[str, Any],
        broadcast_mode: str,
    ) -> tuple[int, bool, str]:
        """解析平台流水方向增量与广播资格。返回 (signed_delta, eligible, reason)。"""
        if platform == "cloudx":
            op_type = str(flow.get("operate_type") or "").strip()
            cnt = abs(int(flow.get("moving_cnt") or 0))
            if cnt == 0:
                return 0, False, "zero_delta"
            if op_type in CLOUDX_SUB_TYPES:
                delta = -cnt
            elif op_type in CLOUDX_ADD_TYPES:
                delta = cnt
            else:
                return 0, False, f"ignored_operate_type:{op_type}"

            if broadcast_mode == "legacy":
                return delta, True, "legacy_eligible"
            # strict 模式
            remark = str(flow.get("remark") or "")
            if op_type in CLOUDX_SYS_TYPES or ("需要同步" in remark):
                return delta, True, "strict_eligible"
            return delta, False, "strict_filtered_unmarked_manual"

        if platform == "riverb":
            biz_type = str(flow.get("biz_type") or "").strip()
            delta = int(flow.get("change_qty") or 0)
            if delta == 0:
                return 0, False, "zero_delta"
            if biz_type not in (RIVERB_SYS_TYPES | RIVERB_MANUAL_TYPES):
                return 0, False, f"ignored_biz_type:{biz_type}"

            if broadcast_mode == "legacy":
                return delta, True, "legacy_eligible"
            op = str(flow.get("operator") or "").strip()
            if biz_type in RIVERB_SYS_TYPES or (biz_type in RIVERB_MANUAL_TYPES and op == "ai_sync"):
                return delta, True, "strict_eligible"
            return delta, False, "strict_filtered_unmarked_manual"

        if platform == "swiftc":
            ftype = int(flow.get("flow_type") or 0)
            delta = int(flow.get("change_num") or 0)
            if delta == 0:
                return 0, False, "zero_delta"
            valid_types = SWIFTC_SYS_TYPES | SWIFTC_MANUAL_TYPES | SWIFTC_BULK_TYPES
            if ftype not in valid_types:
                return 0, False, f"ignored_flow_type:{ftype}"

            if broadcast_mode == "legacy":
                return delta, True, "legacy_eligible"
            op = str(flow.get("operator") or "").strip()
            uid = int(flow.get("operator_uid") or 0)
            if ftype in SWIFTC_SYS_TYPES or (op == "ai_sync" or uid == 80001):
                return delta, True, "strict_eligible"
            return delta, False, "strict_filtered_unmarked_manual"

        return 0, False, "unknown_platform"

    def _job_poll_capture(self, now_dt: datetime, budget_sec: float | None = None) -> tuple[dict[str, Any], str]:
        cfg = self.db.get_config()
        broadcast_mode = cfg["broadcast_mode"]
        topo = self._active_topology()
        mappings = self._load_mappings()
        combo_by_parent, combo_parents = self._load_combo_map()

        max_flows = env_int("OMNISYNC_POLL_MAX_FLOWS", 200)
        safety_lag = env_int("OMNISYNC_SAFETY_LAG_SEC", 120)
        swiftc_lookback = env_int("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800)

        now_iso = format_iso_utc(now_dt)
        hard_end_dt = add_seconds(now_dt, -safety_lag)
        hard_end_iso = format_iso_utc(hard_end_dt)
        default_init_start_dt = add_seconds(now_dt, -86400)
        default_init_start_iso = format_iso_utc(default_init_start_dt)

        stats: dict[str, int] = {
            "fetched": 0,
            "dedup_skipped": 0,
            "echo_suppressed": 0,
            "filtered": 0,
            "queued_events": 0,
            "combo_expanded_events": 0,
        }

        def _process_single_flow(
            conn: sqlite3.Connection,
            platform: str,
            target_code: str,
            store_code_opt: str | None,
            flow: dict[str, Any],
        ) -> None:
            fid = str(flow.get("flow_id") or "").strip()
            if not fid:
                return
            if self._is_flow_seen(conn, platform, fid):
                stats["dedup_skipped"] += 1
                return

            barcode = str(flow.get("barcode") or "").strip()
            created_at = str(flow.get("created_at") or now_iso).strip()

            # 1. 第一道回声抑制（平台操作人/备注特征）
            if self._is_platform_echo(platform, flow):
                # 若命中平台特征，也顺带尝试核销对应未消费真写台账，防止后续多余未消费台账残留吞真单
                raw_delta = self._raw_signed_delta(platform, flow)
                if raw_delta != 0 and barcode:
                    self._try_consume_ledger_echo(
                        conn,
                        platform=platform,
                        target_code=target_code,
                        barcode=barcode,
                        delta=raw_delta,
                    )
                conn.execute(
                    "INSERT INTO flow_seen(platform, flow_id, barcode, target_code, created_at, captured_at, outcome) VALUES (?, ?, ?, ?, ?, ?, 'echo_tag');",
                    (platform, fid, barcode, target_code, created_at, now_iso),
                )
                stats["echo_suppressed"] += 1
                return

            # 2. 方向与资格判定（先算出真实带符号增量，以便做第二道台账对账）
            raw_delta = self._raw_signed_delta(platform, flow)
            if raw_delta != 0 and barcode:
                if self._try_consume_ledger_echo(
                    conn,
                    platform=platform,
                    target_code=target_code,
                    barcode=barcode,
                    delta=raw_delta,
                ):
                    conn.execute(
                        "INSERT INTO flow_seen(platform, flow_id, barcode, target_code, created_at, captured_at, outcome) VALUES (?, ?, ?, ?, ?, ?, 'echo_ledger');",
                        (platform, fid, barcode, target_code, created_at, now_iso),
                    )
                    stats["echo_suppressed"] += 1
                    return

            delta, eligible, reason = self._extract_flow_delta_and_eligibility(platform, flow, broadcast_mode)
            if not eligible or delta == 0 or not barcode:
                conn.execute(
                    "INSERT INTO flow_seen(platform, flow_id, barcode, target_code, created_at, captured_at, outcome) VALUES (?, ?, ?, ?, ?, ?, ?);",
                    (platform, fid, barcode, target_code, created_at, now_iso, f"filtered:{reason}"),
                )
                stats["filtered"] += 1
                return

            # 3. 组合父商品展开 vs 普通同步范围商品
            if barcode in combo_parents:
                children = combo_by_parent.get(barcode) or []
                expanded_cnt = 0
                for ch in children:
                    cb = ch["child_barcode"]
                    ratio = int(ch["ratio"])
                    if cb in mappings and cb not in combo_parents:
                        child_delta = delta * ratio
                        if child_delta != 0:
                            conn.execute(
                                """
                                INSERT INTO pending_events(source_platform, source_target, source_store_code, source_flow_id, barcode, delta, status, created_at)
                                VALUES (?, ?, ?, ?, ?, ?, 'queued', ?);
                                """,
                                (platform, target_code, store_code_opt, fid, cb, child_delta, now_iso),
                            )
                            expanded_cnt += 1
                conn.execute(
                    "INSERT INTO flow_seen(platform, flow_id, barcode, target_code, created_at, captured_at, outcome) VALUES (?, ?, ?, ?, ?, ?, 'combo_expanded');",
                    (platform, fid, barcode, target_code, created_at, now_iso),
                )
                stats["queued_events"] += expanded_cnt
                stats["combo_expanded_events"] += expanded_cnt
                return

            if barcode not in mappings:
                conn.execute(
                    "INSERT INTO flow_seen(platform, flow_id, barcode, target_code, created_at, captured_at, outcome) VALUES (?, ?, ?, ?, ?, ?, 'out_of_scope');",
                    (platform, fid, barcode, target_code, created_at, now_iso),
                )
                stats["filtered"] += 1
                return

            conn.execute(
                """
                INSERT INTO pending_events(source_platform, source_target, source_store_code, source_flow_id, barcode, delta, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'queued', ?);
                """,
                (platform, target_code, store_code_opt, fid, barcode, delta, now_iso),
            )
            conn.execute(
                "INSERT INTO flow_seen(platform, flow_id, barcode, target_code, created_at, captured_at, outcome) VALUES (?, ?, ?, ?, ?, ?, 'queued');",
                (platform, fid, barcode, target_code, created_at, now_iso),
            )
            stats["queued_events"] += 1

        # --- 1) 云象（cloudx）：按活跃门店批量拉取 ---
        cx_codes = sorted(s["store_code"] for s in topo["cloudx_stores"])
        if cx_codes:
            ckey = "cloudx:__all__"
            prev_cur = self._get_cursor(ckey) or default_init_start_iso
            # 查询左端带轻微重叠防边界同秒遗漏，依赖 flow_seen 幂等去重；右端钳制在 hard_end（若游标已在 hard_end 前面则不倒退）
            prev_dt = parse_iso_utc(prev_cur)
            query_end_dt = max(prev_dt, hard_end_dt)
            query_start_dt = min(prev_dt, add_seconds(prev_dt, -60))
            cx_flows = self._paginate_time_flows(
                fetch_page=lambda p: self.gw.cloudx_poll_flows(
                    cx_codes,
                    format_iso_utc(query_start_dt),
                    format_iso_utc(query_end_dt),
                    page=p,
                    page_size=50,
                ),
                max_flows=max_flows,
            )
            # 按时间正序处理
            cx_flows.sort(key=lambda f: (str(f.get("created_at") or ""), str(f.get("flow_id") or "")))
            active_cx_set = set(cx_codes)
            with self.db.write_tx() as conn:
                for f in cx_flows:
                    sc = str(f.get("store_code") or "").strip()
                    if sc not in active_cx_set:
                        continue
                    # 不抓取超过 hard_end_dt 的未来抖动流水（或若网关忽略了 end_ts 过滤，这里留给后续轮询，或者若已在窗口内正常捕获）
                    f_dt = parse_iso_utc(f.get("created_at")) if f.get("created_at") else prev_dt
                    if f_dt > hard_end_dt:
                        # 尚未过安全滞后水位线的流水留待下一轮稳定后捕获，防止乱序漏单
                        continue
                    stats["fetched"] += 1
                    _process_single_flow(conn, "cloudx", sc, sc, f)
            new_cx_cur = format_iso_utc(max(prev_dt, hard_end_dt))
            self._save_cursor(ckey, "cloudx", "__all__", new_cx_cur, now_iso)

        # --- 2) 百川（riverb）：按去重后的活跃目标仓逐仓分页拉取 ---
        for tcode in sorted(topo["riverb_targets"].keys()):
            tinfo = topo["riverb_targets"][tcode]
            ckey = f"riverb:{tcode}"
            prev_cur = self._get_cursor(ckey) or default_init_start_iso
            prev_dt = parse_iso_utc(prev_cur)
            query_end_dt = max(prev_dt, hard_end_dt)
            query_start_dt = min(prev_dt, add_seconds(prev_dt, -60))
            rb_flows = self._paginate_time_flows(
                fetch_page=lambda p, wh=tcode, s_iso=format_iso_utc(query_start_dt), e_iso=format_iso_utc(query_end_dt): self.gw.riverb_poll_flows(
                    wh, s_iso, e_iso, page=p, page_size=50
                ),
                max_flows=max_flows,
            )
            rb_flows.sort(key=lambda f: (str(f.get("created_at") or ""), str(f.get("flow_id") or "")))
            with self.db.write_tx() as conn:
                for f in rb_flows:
                    f_wh = str(f.get("warehouse_code") or tcode).strip()
                    resolved_target = topo["riverb_code_to_target"].get(f_wh, tcode)
                    if resolved_target != tcode:
                        continue
                    f_dt = parse_iso_utc(f.get("created_at")) if f.get("created_at") else prev_dt
                    if f_dt > hard_end_dt:
                        continue
                    stats["fetched"] += 1
                    _process_single_flow(conn, "riverb", tcode, tinfo["rep_store_code"], f)
            new_rb_cur = format_iso_utc(max(prev_dt, hard_end_dt))
            self._save_cursor(ckey, "riverb", tcode, new_rb_cur, now_iso)

        # --- 3) 捷通（swiftc）：仅按 YYYY-MM-DD 日期过滤 + created_at 倒序分页 + 回看窗 + 滞后游标钳制 ---
        sc_codes = sorted(s["store_code"] for s in topo["swiftc_stores"])
        if sc_codes:
            ckey = "swiftc:__all__"
            prev_cur = self._get_cursor(ckey)
            prev_dt = parse_iso_utc(prev_cur) if prev_cur else default_init_start_dt
            lookback_left_dt = add_seconds(prev_dt, -swiftc_lookback)
            start_date = lookback_left_dt.strftime("%Y-%m-%d")
            end_date = max(prev_dt, hard_end_dt, now_dt).strftime("%Y-%m-%d")

            sc_flows: list[dict[str, Any]] = []
            page = 1
            hit_max_cap = False
            while True:
                resp = self.gw.swiftc_poll_flows(sc_codes, start_date, end_date, page=page, page_size=50)
                batch = resp.get("flows") or []
                if not batch:
                    break
                stop_early = False
                for f in batch:
                    f_created = f.get("created_at")
                    f_dt = parse_iso_utc(f_created) if f_created else prev_dt
                    if f_dt < lookback_left_dt:
                        # 因捷通按 created_at 倒序返回，低于回看窗左界即可安全提前截断翻页！
                        stop_early = True
                        break
                    sc_flows.append(f)
                    if len(sc_flows) >= max_flows:
                        hit_max_cap = True
                        break
                if stop_early or hit_max_cap or not resp.get("has_more", False):
                    break
                page += 1

            # 转为时间正序处理，确保回声核销与事件入队顺序自然
            sc_flows.sort(key=lambda f: (str(f.get("created_at") or ""), str(f.get("flow_id") or "")))
            active_sc_set = set(sc_codes)
            with self.db.write_tx() as conn:
                for f in sc_flows:
                    sc = str(f.get("store_code") or "").strip()
                    if sc not in active_sc_set:
                        continue
                    f_dt = parse_iso_utc(f.get("created_at")) if f.get("created_at") else prev_dt
                    if f_dt > hard_end_dt:
                        # 超过 hard_end 的流水不提前消费推进游标，留待越过安全滞后线后稳定消费（或即使入 seen 游标也绝不超过 hard_end）
                        continue
                    stats["fetched"] += 1
                    _process_single_flow(conn, "swiftc", sc, sc, f)

            # 游标推进铁律：若本轮因 max_flows 倒序截断未扫完窗口，不能盲目跳到 hard_end 导致旧流水被跳过！
            if hit_max_cap and sc_flows:
                # 倒序拉取被截断时，本批最老一条是 sc_flows[0]，只有当最老一条已覆盖到 prev_dt 之前才安全推进
                oldest_fetched_dt = parse_iso_utc(sc_flows[0].get("created_at")) if sc_flows[0].get("created_at") else prev_dt
                if oldest_fetched_dt <= prev_dt:
                    candidate_dt = hard_end_dt
                else:
                    candidate_dt = prev_dt
            else:
                candidate_dt = hard_end_dt

            # 严禁超过 hard_end 冲向未来，也严禁倒退
            clamped_dt = max(prev_dt, min(candidate_dt, hard_end_dt))
            self._save_cursor(ckey, "swiftc", "__all__", format_iso_utc(clamped_dt), now_iso)

        return stats, f"轮询完成：抓取 {stats['fetched']} 条，回声剔除 {stats['echo_suppressed']} 条，入队 {stats['queued_events']} 条待广播事件"

    def _raw_signed_delta(self, platform: str, flow: dict[str, Any]) -> int:
        if platform == "cloudx":
            op_type = str(flow.get("operate_type") or "").strip()
            cnt = abs(int(flow.get("moving_cnt") or 0))
            if op_type in CLOUDX_SUB_TYPES:
                return -cnt
            if op_type in CLOUDX_ADD_TYPES:
                return cnt
            return 0
        if platform == "riverb":
            return int(flow.get("change_qty") or 0)
        if platform == "swiftc":
            return int(flow.get("change_num") or 0)
        return 0

    def _paginate_time_flows(self, fetch_page: Any, max_flows: int) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        seen_fids: set[str] = set()
        page = 1
        while len(collected) < max_flows:
            resp = fetch_page(page)
            batch = resp.get("flows") or []
            if not batch:
                break
            new_in_page = 0
            for f in batch:
                fid = str(f.get("flow_id") or "")
                if fid and fid in seen_fids:
                    continue
                if fid:
                    seen_fids.add(fid)
                collected.append(f)
                new_in_page += 1
                if len(collected) >= max_flows:
                    break
            if not resp.get("has_more", False) or new_in_page == 0 or len(collected) >= max_flows:
                break
            page += 1
        return collected

    # ------------------------------------------------------------------
    # Job 4: broadcaster（事件净额聚合、来源排除、写意图持久化与合批写入）
    # ------------------------------------------------------------------
    def _job_broadcaster(self, now_dt: datetime, trigger: str = "manual") -> tuple[dict[str, Any], str]:
        now_iso = format_iso_utc(now_dt)
        cfg = self.db.get_config()
        global_dry_run = bool(cfg["dry_run"])
        allowlist = self._load_allowlist_set()
        topo = self._active_topology()
        mappings = self._load_mappings()
        _, combo_parents = self._load_combo_map()

        with self.db.write_tx() as conn:
            ev_rows = conn.execute(
                """
                SELECT event_id, source_platform, source_target, barcode, delta
                FROM pending_events
                WHERE status = 'queued'
                ORDER BY event_id ASC;
                """
            ).fetchall()
            if not ev_rows:
                return {"tasks_created": 0, "events_consumed": 0, "items": 0}, "当前无待广播事件"

            task_id = f"TASK-BC-{uuid.uuid4().hex[:12]}"
            event_ids = [int(r["event_id"]) for r in ev_rows]

            # 对每个目标 (platform, target_code) 和 barcode 计算：排除来源于该目标本身的变动后的净增量
            # active targets:
            # 1) cloudx stores
            # 2) riverb unique targets
            # 3) swiftc stores
            events_by_bc: dict[str, list[sqlite3.Row]] = defaultdict(list)
            for ev in ev_rows:
                bc = ev["barcode"]
                if bc in combo_parents:
                    # 组合父商品严禁直接向任何平台写入
                    continue
                events_by_bc[bc].append(ev)

            planned_items: list[dict[str, Any]] = []
            distinct_barcodes: set[str] = set()
            distinct_platforms: set[str] = set()

            for bc in sorted(events_by_bc.keys()):
                mp = mappings.get(bc)
                if not mp or mp.get("is_combo_parent"):
                    continue
                bc_events = events_by_bc[bc]
                item_dry = global_dry_run or (bc not in allowlist)

                # --- 云象目标门店 ---
                cx_sku = mp.get("cloudx_sku_id")
                for st in topo["cloudx_stores"]:
                    scode = st["store_code"]
                    net_delta = sum(
                        int(e["delta"])
                        for e in bc_events
                        if not (e["source_platform"] == "cloudx" and e["source_target"] == scode)
                    )
                    if net_delta == 0:
                        continue
                    distinct_barcodes.add(bc)
                    distinct_platforms.add("cloudx")
                    if not cx_sku:
                        planned_items.append(
                            self._build_skipped_item(
                                task_id=task_id,
                                platform="cloudx",
                                store_code=scode,
                                warehouse_code=None,
                                target_code=scode,
                                barcode=bc,
                                delta=net_delta,
                                dry_run=item_dry,
                                reason="missing_platform_mapping",
                                now_iso=now_iso,
                            )
                        )
                    else:
                        planned_items.append(
                            self._build_pending_item(
                                task_id=task_id,
                                platform="cloudx",
                                store_code=scode,
                                warehouse_code=None,
                                target_code=scode,
                                barcode=bc,
                                sku_id=cx_sku,
                                spu_id=None,
                                delta=net_delta,
                                dry_run=item_dry,
                                now_iso=now_iso,
                            )
                        )

                # --- 百川去重目标仓 ---
                rb_sku = mp.get("riverb_sku_id")
                for tcode in sorted(topo["riverb_targets"].keys()):
                    tinfo = topo["riverb_targets"][tcode]
                    net_delta = sum(
                        int(e["delta"])
                        for e in bc_events
                        if not (e["source_platform"] == "riverb" and e["source_target"] == tcode)
                    )
                    if net_delta == 0:
                        continue
                    distinct_barcodes.add(bc)
                    distinct_platforms.add("riverb")
                    if not rb_sku:
                        planned_items.append(
                            self._build_skipped_item(
                                task_id=task_id,
                                platform="riverb",
                                store_code=tinfo["rep_store_code"],
                                warehouse_code=tinfo["warehouse_code"],
                                target_code=tcode,
                                barcode=bc,
                                delta=net_delta,
                                dry_run=item_dry,
                                reason="missing_platform_mapping",
                                now_iso=now_iso,
                            )
                        )
                    else:
                        planned_items.append(
                            self._build_pending_item(
                                task_id=task_id,
                                platform="riverb",
                                store_code=tinfo["rep_store_code"],
                                warehouse_code=tinfo["warehouse_code"],
                                target_code=tcode,
                                barcode=bc,
                                sku_id=rb_sku,
                                spu_id=None,
                                delta=net_delta,
                                dry_run=item_dry,
                                now_iso=now_iso,
                            )
                        )

                # --- 捷通目标门店 ---
                sc_sku = mp.get("swiftc_sku_id")
                sc_spu = mp.get("swiftc_spu_id")
                for st in topo["swiftc_stores"]:
                    scode = st["store_code"]
                    net_delta = sum(
                        int(e["delta"])
                        for e in bc_events
                        if not (e["source_platform"] == "swiftc" and e["source_target"] == scode)
                    )
                    if net_delta == 0:
                        continue
                    distinct_barcodes.add(bc)
                    distinct_platforms.add("swiftc")
                    if not sc_sku:
                        planned_items.append(
                            self._build_skipped_item(
                                task_id=task_id,
                                platform="swiftc",
                                store_code=scode,
                                warehouse_code=None,
                                target_code=scode,
                                barcode=bc,
                                delta=net_delta,
                                dry_run=item_dry,
                                reason="missing_platform_mapping",
                                now_iso=now_iso,
                            )
                        )
                    else:
                        planned_items.append(
                            self._build_pending_item(
                                task_id=task_id,
                                platform="swiftc",
                                store_code=scode,
                                warehouse_code=None,
                                target_code=scode,
                                barcode=bc,
                                sku_id=sc_sku,
                                spu_id=sc_spu,
                                delta=net_delta,
                                dry_run=item_dry,
                                now_iso=now_iso,
                            )
                        )

            # 绑定事件至任务（若净额抵消无目标需写，事件直接标 consumed）
            placeholders = ",".join("?" for _ in event_ids)
            if not planned_items:
                conn.execute(
                    f"UPDATE pending_events SET status = 'done', task_id = 'NET_ZERO' WHERE event_id IN ({placeholders});",
                    event_ids,
                )
                return {"tasks_created": 0, "events_consumed": len(event_ids), "items": 0}, "待广播事件净额抵消或无额外目标门店"

            header_bc = next(iter(distinct_barcodes)) if len(distinct_barcodes) == 1 else None
            header_pf = next(iter(distinct_platforms)) if len(distinct_platforms) == 1 else "multi"
            task_dry = all(bool(it["dry_run"]) for it in planned_items)

            conn.execute(
                """
                INSERT INTO tasks(
                    task_id, type, trigger, platform, barcode, status,
                    item_count, success_count, failed_count, skipped_count,
                    dry_run, message, created_at, updated_at
                ) VALUES (?, 'broadcast', ?, ?, ?, 'queued', ?, 0, 0, 0, ?, 'queued', ?, ?);
                """,
                (task_id, trigger, header_pf, header_bc, len(planned_items), int(task_dry), now_iso, now_iso),
            )
            self._insert_task_items_conn(conn, planned_items)
            conn.execute(
                f"UPDATE pending_events SET status = 'assigned', task_id = ? WHERE event_id IN ({placeholders});",
                [task_id, *event_ids],
            )

        # 事务外按仓/店合批执行写操作与回执落账
        summary = self._execute_or_reconcile_task(task_id, now_iso=now_iso, is_retry_or_recovery=False)
        with self.db.write_tx() as conn:
            conn.execute("UPDATE pending_events SET status = 'done' WHERE task_id = ?;", (task_id,))

        stats = {
            "tasks_created": 1,
            "task_id": task_id,
            "events_consumed": len(event_ids),
            "item_count": summary["item_count"],
            "success_count": summary["success_count"],
            "failed_count": summary["failed_count"],
            "skipped_count": summary["skipped_count"],
        }
        return stats, f"广播任务 {task_id} 完成（成功 {summary['success_count']}，跳过 {summary['skipped_count']}，失败 {summary['failed_count']}）"

    # ------------------------------------------------------------------
    # Job 5: full_calibration（夜间全量校准 + 写前实时重读漂移保护）
    # ------------------------------------------------------------------
    def _job_full_calibration(self, now_dt: datetime, trigger: str = "manual") -> tuple[dict[str, Any], str]:
        now_iso = format_iso_utc(now_dt)
        topo = self._active_topology()
        base_store = topo["base_store"]
        if not base_store:
            raise ValueError("未配置活跃的百川基准店（is_base=true），无法执行全量校准")

        base_target_code = _riverb_target_code(base_store)
        mappings = self._load_mappings()
        _, combo_parents = self._load_combo_map()
        cfg = self.db.get_config()
        global_dry_run = bool(cfg["dry_run"])
        allowlist = self._load_allowlist_set()

        # 1. 导出基准店全仓初始库存快照
        base_resp = self.gw.riverb_export_warehouse_stock(base_target_code)
        base_items_raw = base_resp.get("items") or []
        base_qty_by_bc: dict[str, int] = {}
        base_qty_by_rbsku: dict[str, int] = {}
        for it in base_items_raw:
            bc = str(it.get("barcode") or "").strip()
            sku = str(it.get("sku_id") or "").strip()
            qty = int(it.get("qty") or 0)
            if bc:
                base_qty_by_bc[bc] = qty
            if sku:
                base_qty_by_rbsku[sku] = qty

        # 筛选参与校准的商品：必须在百川有映射（捷通独有商品不进入全量校准）且不是组合装父商品
        cal_mappings: list[dict[str, Any]] = []
        for bc in sorted(mappings.keys()):
            mp = mappings[bc]
            if mp.get("is_combo_parent") or bc in combo_parents:
                continue
            if not mp.get("riverb_sku_id"):
                # 捷通独有商品不参与全量校准
                continue
            cal_mappings.append(mp)

        # 2. 导出其余活跃百川仓、云象店、捷通店的初始快照（snapshot_cur）
        other_rb_targets = [
            topo["riverb_targets"][tc]
            for tc in sorted(topo["riverb_targets"].keys())
            if tc != base_target_code
        ]
        rb_snapshots: dict[str, dict[str, int]] = {}
        rb_snap_errors: dict[str, str] = {}
        for tinfo in other_rb_targets:
            tc = tinfo["target_code"]
            try:
                r = self.gw.riverb_export_warehouse_stock(tc)
                rb_snapshots[tc] = {str(x["sku_id"]): int(x["qty"]) for x in (r.get("items") or []) if x.get("sku_id")}
            except Exception as e:
                rb_snap_errors[tc] = f"snapshot_export_failed: {e}"

        cx_snapshots: dict[str, dict[str, int]] = {}
        cx_snap_errors: dict[str, str] = {}
        for st in topo["cloudx_stores"]:
            sc = st["store_code"]
            try:
                r = self.gw.cloudx_read_stock(sc)
                cx_snapshots[sc] = {str(x["sku_id"]): int(x["qty"]) for x in (r.get("items") or []) if x.get("sku_id")}
            except Exception as e:
                cx_snap_errors[sc] = f"cloudx_read_failed: {e}"

        sc_wanted_skus = [str(mp["swiftc_sku_id"]) for mp in cal_mappings if mp.get("swiftc_sku_id")]
        sc_snapshots: dict[str, dict[str, dict[str, Any]]] = {}
        sc_snap_errors: dict[str, str] = {}
        if sc_wanted_skus:
            for st in topo["swiftc_stores"]:
                sc = st["store_code"]
                try:
                    r = self.gw.swiftc_bulk_read(sc, sc_wanted_skus, page_size=50)
                    sc_snapshots[sc] = {str(x["sku_id"]): x for x in (r.get("items") or []) if x.get("sku_id")}
                except Exception as e:
                    sc_snap_errors[sc] = f"swiftc_read_failed: {e}"

        task_id = f"TASK-CAL-{uuid.uuid4().hex[:12]}"
        planned_items: list[dict[str, Any]] = []

        for mp in cal_mappings:
            bc = mp["barcode"]
            rb_sku = str(mp["riverb_sku_id"])
            item_dry = global_dry_run or (bc not in allowlist)

            # 查找基准店库存
            if bc in base_qty_by_bc:
                base_qty = base_qty_by_bc[bc]
            elif rb_sku in base_qty_by_rbsku:
                base_qty = base_qty_by_rbsku[rb_sku]
            else:
                # 基准店无档：跳过
                for tinfo in other_rb_targets:
                    planned_items.append(
                        self._build_skipped_item(
                            task_id=task_id,
                            platform="riverb",
                            store_code=tinfo["rep_store_code"],
                            warehouse_code=tinfo["warehouse_code"],
                            target_code=tinfo["target_code"],
                            barcode=bc,
                            delta=0,
                            dry_run=item_dry,
                            reason="base_store_sku_missing",
                            now_iso=now_iso,
                        )
                    )
                continue

            # 2.1 其余百川仓校准项
            for tinfo in other_rb_targets:
                tc = tinfo["target_code"]
                if tc in rb_snap_errors:
                    planned_items.append(
                        self._build_failed_item(
                            task_id=task_id,
                            platform="riverb",
                            store_code=tinfo["rep_store_code"],
                            warehouse_code=tinfo["warehouse_code"],
                            target_code=tc,
                            barcode=bc,
                            sku_id=rb_sku,
                            spu_id=None,
                            delta=None,
                            base_qty=base_qty,
                            snapshot_qty=None,
                            dry_run=item_dry,
                            reason=rb_snap_errors[tc],
                            now_iso=now_iso,
                        )
                    )
                    continue
                snap_map = rb_snapshots.get(tc, {})
                if rb_sku not in snap_map:
                    planned_items.append(
                        self._build_skipped_item(
                            task_id=task_id,
                            platform="riverb",
                            store_code=tinfo["rep_store_code"],
                            warehouse_code=tinfo["warehouse_code"],
                            target_code=tc,
                            barcode=bc,
                            delta=0,
                            dry_run=item_dry,
                            reason="target_warehouse_sku_not_archived",
                            now_iso=now_iso,
                        )
                    )
                    continue
                snap_cur = snap_map[rb_sku]
                planned_items.append(
                    self._build_pending_item(
                        task_id=task_id,
                        platform="riverb",
                        store_code=tinfo["rep_store_code"],
                        warehouse_code=tinfo["warehouse_code"],
                        target_code=tc,
                        barcode=bc,
                        sku_id=rb_sku,
                        spu_id=None,
                        delta=base_qty - snap_cur,
                        base_qty=base_qty,
                        snapshot_qty=snap_cur,
                        dry_run=item_dry,
                        now_iso=now_iso,
                    )
                )

            # 2.2 云象门店校准项（增量语义 delta = base_qty - cur_qty）
            cx_sku = mp.get("cloudx_sku_id")
            for st in topo["cloudx_stores"]:
                sc = st["store_code"]
                if not cx_sku:
                    planned_items.append(
                        self._build_skipped_item(
                            task_id=task_id,
                            platform="cloudx",
                            store_code=sc,
                            warehouse_code=None,
                            target_code=sc,
                            barcode=bc,
                            delta=0,
                            dry_run=item_dry,
                            reason="missing_platform_mapping",
                            now_iso=now_iso,
                        )
                    )
                    continue
                if sc in cx_snap_errors:
                    planned_items.append(
                        self._build_failed_item(
                            task_id=task_id,
                            platform="cloudx",
                            store_code=sc,
                            warehouse_code=None,
                            target_code=sc,
                            barcode=bc,
                            sku_id=cx_sku,
                            spu_id=None,
                            delta=None,
                            base_qty=base_qty,
                            snapshot_qty=None,
                            dry_run=item_dry,
                            reason=cx_snap_errors[sc],
                            now_iso=now_iso,
                        )
                    )
                    continue
                snap_map = cx_snapshots.get(sc, {})
                if cx_sku not in snap_map:
                    planned_items.append(
                        self._build_skipped_item(
                            task_id=task_id,
                            platform="cloudx",
                            store_code=sc,
                            warehouse_code=None,
                            target_code=sc,
                            barcode=bc,
                            delta=0,
                            dry_run=item_dry,
                            reason="target_store_sku_not_archived",
                            now_iso=now_iso,
                        )
                    )
                    continue
                cur_qty = snap_map[cx_sku]
                delta = base_qty - cur_qty
                if delta == 0:
                    planned_items.append(
                        self._build_skipped_item(
                            task_id=task_id,
                            platform="cloudx",
                            store_code=sc,
                            warehouse_code=None,
                            target_code=sc,
                            barcode=bc,
                            delta=0,
                            dry_run=item_dry,
                            reason="already_aligned",
                            now_iso=now_iso,
                            sku_id=cx_sku,
                            target_qty=base_qty,
                        )
                    )
                else:
                    planned_items.append(
                        self._build_pending_item(
                            task_id=task_id,
                            platform="cloudx",
                            store_code=sc,
                            warehouse_code=None,
                            target_code=sc,
                            barcode=bc,
                            sku_id=cx_sku,
                            spu_id=None,
                            delta=delta,
                            base_qty=base_qty,
                            snapshot_qty=cur_qty,
                            dry_run=item_dry,
                            now_iso=now_iso,
                        )
                    )

            # 2.3 捷通门店校准项
            sc_sku = mp.get("swiftc_sku_id")
            sc_spu = mp.get("swiftc_spu_id")
            for st in topo["swiftc_stores"]:
                sc = st["store_code"]
                if not sc_sku:
                    planned_items.append(
                        self._build_skipped_item(
                            task_id=task_id,
                            platform="swiftc",
                            store_code=sc,
                            warehouse_code=None,
                            target_code=sc,
                            barcode=bc,
                            delta=0,
                            dry_run=item_dry,
                            reason="missing_platform_mapping",
                            now_iso=now_iso,
                        )
                    )
                    continue
                if sc in sc_snap_errors:
                    planned_items.append(
                        self._build_failed_item(
                            task_id=task_id,
                            platform="swiftc",
                            store_code=sc,
                            warehouse_code=None,
                            target_code=sc,
                            barcode=bc,
                            sku_id=sc_sku,
                            spu_id=sc_spu,
                            delta=None,
                            base_qty=base_qty,
                            snapshot_qty=None,
                            dry_run=item_dry,
                            reason=sc_snap_errors[sc],
                            now_iso=now_iso,
                        )
                    )
                    continue
                snap_map = sc_snapshots.get(sc, {})
                if sc_sku not in snap_map:
                    planned_items.append(
                        self._build_skipped_item(
                            task_id=task_id,
                            platform="swiftc",
                            store_code=sc,
                            warehouse_code=None,
                            target_code=sc,
                            barcode=bc,
                            delta=0,
                            dry_run=item_dry,
                            reason="target_store_sku_not_archived",
                            now_iso=now_iso,
                        )
                    )
                    continue
                snap_obj = snap_map[sc_sku]
                snap_cur = int(snap_obj["qty"])
                eff_spu = str(snap_obj.get("spu_id") or sc_spu or "") or None
                planned_items.append(
                    self._build_pending_item(
                        task_id=task_id,
                        platform="swiftc",
                        store_code=sc,
                        warehouse_code=None,
                        target_code=sc,
                        barcode=bc,
                        sku_id=sc_sku,
                        spu_id=eff_spu,
                        delta=base_qty - snap_cur,
                        base_qty=base_qty,
                        snapshot_qty=snap_cur,
                        dry_run=item_dry,
                        now_iso=now_iso,
                    )
                )

        if not planned_items:
            return {"tasks_created": 0, "item_count": 0}, "当前无需要全量校准的目标门店或映射商品"

        task_dry = all(bool(it["dry_run"]) for it in planned_items)
        with self.db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO tasks(
                    task_id, type, trigger, platform, barcode, status,
                    item_count, success_count, failed_count, skipped_count,
                    dry_run, message, created_at, updated_at
                ) VALUES (?, 'calibration', ?, 'multi', NULL, 'queued', ?, 0, 0, 0, ?, 'queued', ?, ?);
                """,
                (task_id, trigger, len(planned_items), int(task_dry), now_iso, now_iso),
            )
            self._insert_task_items_conn(conn, planned_items)

        summary = self._execute_or_reconcile_task(task_id, now_iso=now_iso, is_retry_or_recovery=False)
        stats = {
            "tasks_created": 1,
            "task_id": task_id,
            "item_count": summary["item_count"],
            "success_count": summary["success_count"],
            "failed_count": summary["failed_count"],
            "skipped_count": summary["skipped_count"],
        }
        return stats, f"全量校准任务 {task_id} 完成（成功 {summary['success_count']}，跳过 {summary['skipped_count']}，失败 {summary['failed_count']}）"

    # ------------------------------------------------------------------
    # Retry 入口（/api/tasks/{task_id}/retry）
    # ------------------------------------------------------------------
    def retry_task(self, task_id: str, now_dt: datetime) -> dict[str, Any]:
        with self._exec_lock:
            task = self.db.get_task(task_id)
            if not task:
                raise LookupError(f"未找到任务 {task_id}")
            now_iso = format_iso_utc(now_dt)
            return self._execute_or_reconcile_task(task_id, now_iso=now_iso, is_retry_or_recovery=True)

    # ------------------------------------------------------------------
    # 核心合批执行器 + HTTP 504 未知写回执对账幂等引擎
    # ------------------------------------------------------------------
    def _execute_or_reconcile_task(
        self,
        task_id: str,
        *,
        now_iso: str,
        is_retry_or_recovery: bool,
    ) -> dict[str, Any]:
        """执行任务的待处理/失败明细行：
        - 按目标仓/门店真正合批读写（零 N+1）
        - 写前先落库 write_state='in_flight'、pre_qty、target_qty 与唯一 intent_token
        - 重试或崩溃恢复时：凡 write_state=='in_flight'（表示上次已发出写请求但遭遇 504/超时/崩溃未知回执），
          先向上游核对流水（含 intent_token 标记）或最新库存是否已等于预期值；
          若上游已实际生效，直接幂等收口为 success 并补记 write_ledger(dry_run=0)，绝不二次重发导致双扣！
        """
        with self.db.read_conn() as conn:
            t_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?;", (task_id,)).fetchone()
            if not t_row:
                raise LookupError(f"未找到任务 {task_id}")
            task_type = str(t_row["type"])

            if is_retry_or_recovery:
                target_statuses = ("failed", "queued", "in_flight")
            else:
                target_statuses = ("queued", "in_flight")

            placeholders = ",".join("?" for _ in target_statuses)
            item_rows = conn.execute(
                f"""
                SELECT * FROM task_items
                WHERE task_id = ? AND status IN ({placeholders})
                ORDER BY item_id ASC;
                """,
                [task_id, *target_statuses],
            ).fetchall()

        items = [dict(r) for r in item_rows]
        if not items:
            with self.db.write_tx() as conn:
                self._recompute_task_summary_conn(conn, task_id, now_iso)
            return self.db.get_task(task_id) or {}

        # 重新检查当前动态 dry_run / 白名单（仅对尚未真正发出的 pending 行；已在途核对的按原写意图对账）
        cfg = self.db.get_config()
        global_dry_run = bool(cfg["dry_run"])
        allowlist = self._load_allowlist_set()

        # 按平台分流合批处理
        by_pf: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            if it["write_state"] != "in_flight":
                it["dry_run"] = int(global_dry_run or (it["barcode"] not in allowlist))
            by_pf[it["platform"]].append(it)

        if "cloudx" in by_pf:
            self._process_cloudx_batches(task_id, task_type, by_pf["cloudx"], now_iso)
        if "riverb" in by_pf:
            self._process_riverb_batches(task_id, task_type, by_pf["riverb"], now_iso)
        if "swiftc" in by_pf:
            self._process_swiftc_batches(task_id, task_type, by_pf["swiftc"], now_iso)

        with self.db.write_tx() as conn:
            self._recompute_task_summary_conn(conn, task_id, now_iso)
        return self.db.get_task(task_id) or {}

    # --- 1) 云象（cloudx）合批写入与未知回执对账 ---
    def _process_cloudx_batches(
        self,
        task_id: str,
        task_type: str,
        items: list[dict[str, Any]],
        now_iso: str,
    ) -> None:
        # 按 store_code 分组，方便一次性读取当前库存（用于 504 未知回执的库存核对兜底）
        by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            by_store[it["target_code"]].append(it)

        to_write_real: list[dict[str, Any]] = []
        store_cur_stock: dict[str, dict[str, int]] = {}

        for scode, s_items in by_store.items():
            # 第一步：检查是否有上次 in_flight（504/超时/崩溃未知回执）的明细行，先上游对账！
            inflight_items = [x for x in s_items if x["write_state"] == "in_flight" and not x["dry_run"]]
            if inflight_items:
                applied_ids = self._verify_cloudx_inflight(scode, inflight_items, now_iso)
                for x in inflight_items:
                    if x["item_id"] in applied_ids:
                        self._finalize_item_success(x, target_qty=x["target_qty"], delta=x["delta"], dry_run=False, now_iso=now_iso, note="reconciled_upstream_applied")
                    else:
                        # 确认上游未生效，重置为待真实发送
                        x["write_state"] = "pending"

            # 筛选本轮仍需处理的明细
            remaining = [x for x in s_items if x["status"] != "success" or x["write_state"] != "done"]
            if not remaining:
                continue

            # dry_run 行直接本地走完并记 write_ledger(dry_run=1)
            real_candidates: list[dict[str, Any]] = []
            for x in remaining:
                if x["dry_run"]:
                    delta_val = int(x["delta"] or 0)
                    if task_type == "calibration" and x.get("base_qty") is not None and x.get("snapshot_qty") is not None:
                        delta_val = int(x["base_qty"]) - int(x["snapshot_qty"])
                    self._finalize_item_success(x, target_qty=x.get("base_qty"), delta=delta_val, dry_run=True, now_iso=now_iso, note="dry_run")
                else:
                    real_candidates.append(x)

            if not real_candidates:
                continue

            # 真写前按店合批读取一次当前云象库存（既解决校准最新差值，又记录 pre_qty 供可能发生的 504 回执对账！）
            cur_map: dict[str, int] | None = None
            try:
                r = self.gw.cloudx_read_stock(scode)
                cur_map = {str(row["sku_id"]): int(row["qty"]) for row in (r.get("items") or []) if row.get("sku_id")}
                store_cur_stock[scode] = cur_map
            except Exception as e:
                if task_type == "calibration":
                    # 校准无法读取最新库存时安全标记失败
                    for x in real_candidates:
                        self._finalize_item_failed(x, reason=f"cloudx_read_failed: {e}", write_state="pending", now_iso=now_iso)
                    continue

            for x in real_candidates:
                sku = str(x["sku_id"])
                if cur_map is not None and sku not in cur_map:
                    self._finalize_item_skipped(x, reason="target_store_sku_not_archived", now_iso=now_iso)
                    continue
                pre_q = cur_map[sku] if (cur_map is not None and sku in cur_map) else None
                if task_type == "calibration" and x.get("base_qty") is not None and pre_q is not None:
                    delta_val = int(x["base_qty"]) - pre_q
                    if delta_val == 0:
                        self._finalize_item_skipped(x, reason="already_aligned", target_qty=pre_q, now_iso=now_iso)
                        continue
                    x["delta"] = delta_val
                else:
                    delta_val = int(x["delta"] or 0)

                expected_q = (pre_q + delta_val) if pre_q is not None else None
                x["pre_qty"] = pre_q
                x["target_qty"] = expected_q
                to_write_real.append(x)

        if not to_write_real:
            return

        # 合并为一个批次（或按 500 行分片）调用 cloudx_delta_write，携带唯一批次标记防回声 & 助对账
        for chunk in self._chunks(to_write_real, 500):
            batch_token = f"OMNISYNC:{task_id}:{uuid.uuid4().hex[:8]}"
            self._mark_chunk_inflight(chunk, batch_token, now_iso)
            payload_rows = [
                {
                    "store_code": x["store_code"],
                    "sku_id": x["sku_id"],
                    "barcode": x["barcode"],
                    "delta": int(x["delta"]),
                }
                for x in chunk
            ]
            try:
                resp = self.gw.cloudx_delta_write(payload_rows, reason=batch_token)
                self._apply_row_results(
                    chunk,
                    resp.get("row_results") or [],
                    key_fn=lambda r: (str(r.get("store_code")), str(r.get("sku_id"))),
                    item_key_fn=lambda x: (str(x["store_code"]), str(x["sku_id"])),
                    now_iso=now_iso,
                )
            except GatewayError as ge:
                # 504 / 5xx / 599 超时属于未知回执，保留 write_state='in_flight'，下次 retry/恢复将自动上游对账！
                unknown_receipt = ge.status >= 500
                st_flag = "in_flight" if unknown_receipt else "pending"
                for x in chunk:
                    self._finalize_item_failed(x, reason=f"HTTP_{ge.status}:{ge.message}", write_state=st_flag, now_iso=now_iso)

    def _verify_cloudx_inflight(self, store_code: str, inflight_items: list[dict[str, Any]], now_iso: str) -> set[int]:
        """核对云象未知写回执是否已在上游生效：优先查流水中的 batch_token，其次比对库存快照。"""
        applied: set[int] = set()
        tokens = {str(x["intent_token"]) for x in inflight_items if x.get("intent_token")}
        # 1) 通过流水核查（最精准，不受并发其他销售干扰）
        if tokens:
            try:
                now_dt = parse_iso_utc(now_iso)
                start_iso = format_iso_utc(add_seconds(now_dt, -86400))
                end_iso = format_iso_utc(add_seconds(now_dt, 3600))
                f_resp = self.gw.cloudx_poll_flows([store_code], start_iso, end_iso, page=1, page_size=200)
                flows = f_resp.get("flows") or []
                seen_token_skus: set[tuple[str, str]] = set()
                for f in flows:
                    rem = str(f.get("remark") or "")
                    sku = str(f.get("sku_id") or "")
                    for tk in tokens:
                        if tk and tk in rem:
                            seen_token_skus.add((tk, sku))
                for x in inflight_items:
                    tk = str(x.get("intent_token") or "")
                    if tk and (tk, str(x["sku_id"])) in seen_token_skus:
                        applied.add(int(x["item_id"]))
            except Exception:
                pass

        # 2) 对未通过流水命中（如网关未把 reason 原样写进 remark）的项，核对当前库存是否已变为 target_qty
        unresolved = [x for x in inflight_items if int(x["item_id"]) not in applied and x.get("target_qty") is not None]
        if unresolved:
            try:
                s_resp = self.gw.cloudx_read_stock(store_code)
                cur_map = {str(r["sku_id"]): int(r["qty"]) for r in (s_resp.get("items") or []) if r.get("sku_id")}
                for x in unresolved:
                    sku = str(x["sku_id"])
                    if sku in cur_map and cur_map[sku] == int(x["target_qty"]):
                        applied.add(int(x["item_id"]))
            except Exception:
                pass
        return applied

    # --- 2) 百川（riverb）按目标仓合批读 + 漂移换算 + 合批写（≤500）+ 未知回执对账 ---
    def _process_riverb_batches(
        self,
        task_id: str,
        task_type: str,
        items: list[dict[str, Any]],
        now_iso: str,
    ) -> None:
        by_wh: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            by_wh[it["target_code"]].append(it)

        to_write_real: list[dict[str, Any]] = []

        for wh_code, w_items in by_wh.items():
            # 1) 对上次未知回执（in_flight）先上游核对
            inflight_items = [x for x in w_items if x["write_state"] == "in_flight" and not x["dry_run"]]
            if inflight_items:
                applied_ids = self._verify_riverb_inflight(wh_code, inflight_items, now_iso)
                for x in inflight_items:
                    if x["item_id"] in applied_ids:
                        self._finalize_item_success(x, target_qty=x["target_qty"], delta=x["delta"], dry_run=False, now_iso=now_iso, note="reconciled_upstream_applied")
                    else:
                        x["write_state"] = "pending"

            remaining = [x for x in w_items if not (x["status"] == "success" and x["write_state"] == "done")]
            if not remaining:
                continue

            # 2) 按仓一次性批量实时重读（严禁按 SKU 循环调 riverb_read_stock！）
            sku_ids = sorted({str(x["sku_id"]) for x in remaining if x.get("sku_id")})
            try:
                read_resp = self.gw.riverb_read_stock(wh_code, sku_ids)
                cur_map = {str(r["sku_id"]): int(r["qty"]) for r in (read_resp.get("items") or []) if r.get("sku_id")}
            except Exception as e:
                # 写前重读失败：绝对禁止拿旧快照硬写（fail-safe）！
                for x in remaining:
                    if x["dry_run"]:
                        # 即使 dry_run 也标记重读失败或如无网络无法换算
                        self._finalize_item_failed(x, reason=f"riverb_reread_failed: {e}", write_state="pending", now_iso=now_iso)
                    else:
                        self._finalize_item_failed(x, reason=f"riverb_reread_failed: {e}", write_state="pending", now_iso=now_iso)
                continue

            for x in remaining:
                sku = str(x["sku_id"])
                if sku not in cur_map:
                    # 仓级无档案 -> skipped（不算 failed）
                    self._finalize_item_skipped(x, reason="warehouse_sku_not_archived", now_iso=now_iso)
                    continue

                reread_cur = cur_map[sku]
                if task_type == "calibration" and x.get("base_qty") is not None and x.get("snapshot_qty") is not None:
                    # 校准并发漂移保护公式：target = base_qty + (reread_cur - snapshot_cur)
                    base_q = int(x["base_qty"])
                    snap_q = int(x["snapshot_qty"])
                    target_q = max(0, base_q + (reread_cur - snap_q))
                    eff_delta = target_q - reread_cur
                else:
                    eff_delta = int(x["delta"] or 0)
                    target_q = max(0, reread_cur + eff_delta)
                    eff_delta = target_q - reread_cur

                x["pre_qty"] = reread_cur
                x["target_qty"] = target_q
                x["delta"] = eff_delta

                if x["dry_run"]:
                    self._finalize_item_success(x, target_qty=target_q, delta=eff_delta, dry_run=True, now_iso=now_iso, note="dry_run")
                elif task_type == "calibration" and eff_delta == 0:
                    self._finalize_item_skipped(x, reason="already_aligned", target_qty=target_q, now_iso=now_iso)
                else:
                    to_write_real.append(x)

        if not to_write_real:
            return

        # 3) 按单批 <= 500 行调用 riverb_abs_write
        for chunk in self._chunks(to_write_real, 500):
            batch_token = f"OMNISYNC:{task_id}:{uuid.uuid4().hex[:8]}"
            self._mark_chunk_inflight(chunk, batch_token, now_iso)
            payload_rows = [
                {
                    "warehouse_code": x["target_code"],
                    "sku_id": x["sku_id"],
                    "barcode": x["barcode"],
                    "target_qty": int(x["target_qty"]),
                }
                for x in chunk
            ]
            try:
                resp = self.gw.riverb_abs_write(payload_rows, reason=batch_token, operator="omnisync_bot")
                self._apply_row_results(
                    chunk,
                    resp.get("row_results") or [],
                    key_fn=lambda r: (str(r.get("warehouse_code")), str(r.get("sku_id"))),
                    item_key_fn=lambda x: (str(x["target_code"]), str(x["sku_id"])),
                    now_iso=now_iso,
                )
            except GatewayError as ge:
                unknown_receipt = ge.status >= 500
                st_flag = "in_flight" if unknown_receipt else "pending"
                for x in chunk:
                    self._finalize_item_failed(x, reason=f"HTTP_{ge.status}:{ge.message}", write_state=st_flag, now_iso=now_iso)

    def _verify_riverb_inflight(self, wh_code: str, inflight_items: list[dict[str, Any]], now_iso: str) -> set[int]:
        applied: set[int] = set()
        tokens = {str(x["intent_token"]) for x in inflight_items if x.get("intent_token")}
        if tokens:
            try:
                now_dt = parse_iso_utc(now_iso)
                start_iso = format_iso_utc(add_seconds(now_dt, -86400))
                end_iso = format_iso_utc(add_seconds(now_dt, 3600))
                f_resp = self.gw.riverb_poll_flows(wh_code, start_iso, end_iso, page=1, page_size=200)
                seen_token_skus: set[tuple[str, str]] = set()
                for f in f_resp.get("flows") or []:
                    rsn = str(f.get("reason") or "")
                    sku = str(f.get("sku_id") or "")
                    for tk in tokens:
                        if tk and tk in rsn:
                            seen_token_skus.add((tk, sku))
                for x in inflight_items:
                    tk = str(x.get("intent_token") or "")
                    if tk and (tk, str(x["sku_id"])) in seen_token_skus:
                        applied.add(int(x["item_id"]))
            except Exception:
                pass

        unresolved = [x for x in inflight_items if int(x["item_id"]) not in applied and x.get("target_qty") is not None]
        if unresolved:
            try:
                sku_ids = sorted({str(x["sku_id"]) for x in unresolved})
                r_resp = self.gw.riverb_read_stock(wh_code, sku_ids)
                cur_map = {str(r["sku_id"]): int(r["qty"]) for r in (r_resp.get("items") or []) if r.get("sku_id")}
                for x in unresolved:
                    sku = str(x["sku_id"])
                    if sku in cur_map and cur_map[sku] == int(x["target_qty"]):
                        applied.add(int(x["item_id"]))
            except Exception:
                pass
        return applied

    # --- 3) 捷通（swiftc）按门店合批读 + 漂移换算 + 合批写 + 精确单店单行归因 + 未知回执对账 ---
    def _process_swiftc_batches(
        self,
        task_id: str,
        task_type: str,
        items: list[dict[str, Any]],
        now_iso: str,
    ) -> None:
        by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            by_store[it["target_code"]].append(it)

        # 按门店独立批量读与写，天然保证一店网络/业务失败绝不连坐他店，同时店内多 SKU 100% 合批（零 N+1）！
        for scode, s_items in by_store.items():
            inflight_items = [x for x in s_items if x["write_state"] == "in_flight" and not x["dry_run"]]
            if inflight_items:
                applied_ids = self._verify_swiftc_inflight(scode, inflight_items, now_iso)
                for x in inflight_items:
                    if x["item_id"] in applied_ids:
                        self._finalize_item_success(x, target_qty=x["target_qty"], delta=x["delta"], dry_run=False, now_iso=now_iso, note="reconciled_upstream_applied")
                    else:
                        x["write_state"] = "pending"

            remaining = [x for x in s_items if not (x["status"] == "success" and x["write_state"] == "done")]
            if not remaining:
                continue

            sku_codes = sorted({str(x["sku_id"]) for x in remaining if x.get("sku_id")})
            try:
                read_resp = self.gw.swiftc_bulk_read(scode, sku_codes, page_size=max(50, len(sku_codes)))
                cur_map = {str(r["sku_id"]): r for r in (read_resp.get("items") or []) if r.get("sku_id")}
            except Exception as e:
                for x in remaining:
                    self._finalize_item_failed(x, reason=f"swiftc_reread_failed: {e}", write_state="pending", now_iso=now_iso)
                continue

            store_to_write: list[dict[str, Any]] = []
            for x in remaining:
                sku = str(x["sku_id"])
                if sku not in cur_map:
                    self._finalize_item_skipped(x, reason="store_sku_not_archived", now_iso=now_iso)
                    continue

                item_obj = cur_map[sku]
                reread_cur = int(item_obj["qty"])
                if not x.get("spu_id") and item_obj.get("spu_id"):
                    x["spu_id"] = str(item_obj["spu_id"])

                if task_type == "calibration" and x.get("base_qty") is not None and x.get("snapshot_qty") is not None:
                    base_q = int(x["base_qty"])
                    snap_q = int(x["snapshot_qty"])
                    target_q = max(0, base_q + (reread_cur - snap_q))
                    eff_delta = target_q - reread_cur
                else:
                    eff_delta = int(x["delta"] or 0)
                    target_q = max(0, reread_cur + eff_delta)
                    eff_delta = target_q - reread_cur

                x["pre_qty"] = reread_cur
                x["target_qty"] = target_q
                x["delta"] = eff_delta

                if x["dry_run"]:
                    self._finalize_item_success(x, target_qty=target_q, delta=eff_delta, dry_run=True, now_iso=now_iso, note="dry_run")
                elif task_type == "calibration" and eff_delta == 0:
                    self._finalize_item_skipped(x, reason="already_aligned", target_qty=target_q, now_iso=now_iso)
                else:
                    store_to_write.append(x)

            if not store_to_write:
                continue

            for chunk in self._chunks(store_to_write, 500):
                batch_token = f"OMNISYNC:{task_id}:{uuid.uuid4().hex[:8]}"
                self._mark_chunk_inflight(chunk, batch_token, now_iso)
                payload_rows = [
                    {
                        "store_code": x["store_code"],
                        "sku_id": x["sku_id"],
                        "spu_id": x.get("spu_id") or "",
                        "barcode": x["barcode"],
                        "target_qty": int(x["target_qty"]),
                    }
                    for x in chunk
                ]
                try:
                    resp = self.gw.swiftc_abs_write(payload_rows, operator="omnisync_bot", operator_uid=90001)
                    self._apply_row_results(
                        chunk,
                        resp.get("row_results") or [],
                        key_fn=lambda r: (str(r.get("store_code")), str(r.get("sku_id"))),
                        item_key_fn=lambda x: (str(x["store_code"]), str(x["sku_id"])),
                        now_iso=now_iso,
                    )
                except GatewayError as ge:
                    unknown_receipt = ge.status >= 500
                    st_flag = "in_flight" if unknown_receipt else "pending"
                    for x in chunk:
                        self._finalize_item_failed(x, reason=f"HTTP_{ge.status}:{ge.message}", write_state=st_flag, now_iso=now_iso)

    def _verify_swiftc_inflight(self, store_code: str, inflight_items: list[dict[str, Any]], now_iso: str) -> set[int]:
        """核对捷通未知写回执：读取当前最新库存是否已等于预期 target_qty，或查当日我方 bot 流水。"""
        applied: set[int] = set()
        sku_codes = sorted({str(x["sku_id"]) for x in inflight_items if x.get("sku_id")})
        cur_map: dict[str, int] = {}
        try:
            r_resp = self.gw.swiftc_bulk_read(store_code, sku_codes, page_size=max(50, len(sku_codes)))
            cur_map = {str(r["sku_id"]): int(r["qty"]) for r in (r_resp.get("items") or []) if r.get("sku_id")}
        except Exception:
            cur_map = {}

        for x in inflight_items:
            sku = str(x["sku_id"])
            if x.get("target_qty") is not None and sku in cur_map and cur_map[sku] == int(x["target_qty"]):
                applied.add(int(x["item_id"]))

        # 若因期间叠加了其他门店销售导致 cur_qty != target_qty，再查当日流水里是否有我方 omnisync_bot 对应 change_num
        unresolved = [x for x in inflight_items if int(x["item_id"]) not in applied]
        if unresolved:
            try:
                now_dt = parse_iso_utc(now_iso)
                d_start = add_seconds(now_dt, -86400).strftime("%Y-%m-%d")
                d_end = now_dt.strftime("%Y-%m-%d")
                f_resp = self.gw.swiftc_poll_flows([store_code], d_start, d_end, page=1, page_size=100)
                bot_flows = [
                    f
                    for f in (f_resp.get("flows") or [])
                    if (str(f.get("operator") or "") == "omnisync_bot" or int(f.get("operator_uid") or 0) == 90001)
                    and int(f.get("flow_type") or 0) in SWIFTC_BULK_TYPES
                ]
                with self.db.read_conn() as conn:
                    for x in unresolved:
                        sku = str(x["sku_id"])
                        exp_delta = int(x["delta"] or 0)
                        for bf in bot_flows:
                            fid = str(bf.get("flow_id") or "")
                            if str(bf.get("sku_id") or "") == sku and int(bf.get("change_num") or 0) == exp_delta:
                                # 只要这条 bot 流水尚未被 flow_seen 消费过，说明正是刚才 504 落下的那笔写入
                                if not self._is_flow_seen(conn, "swiftc", fid):
                                    applied.add(int(x["item_id"]))
                                    break
            except Exception:
                pass
        return applied

    # ------------------------------------------------------------------
    # 明细状态持久化与台账原子落库辅助
    # ------------------------------------------------------------------
    def _chunks(self, lst: list[Any], size: int) -> list[list[Any]]:
        return [lst[i : i + size] for i in range(0, len(lst), size)]

    def _build_pending_item(
        self,
        *,
        task_id: str,
        platform: str,
        store_code: str,
        warehouse_code: str | None,
        target_code: str,
        barcode: str,
        sku_id: str,
        spu_id: str | None,
        delta: int | None,
        dry_run: bool,
        now_iso: str,
        base_qty: int | None = None,
        snapshot_qty: int | None = None,
    ) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "platform": platform,
            "store_code": store_code,
            "warehouse_code": warehouse_code,
            "target_code": target_code,
            "barcode": barcode,
            "sku_id": sku_id,
            "spu_id": spu_id,
            "delta": delta,
            "pre_qty": None,
            "target_qty": None,
            "base_qty": base_qty,
            "snapshot_qty": snapshot_qty,
            "status": "queued",
            "reason": "",
            "dry_run": int(dry_run),
            "write_state": "pending",
            "intent_token": None,
            "ledger_recorded": 0,
            "updated_at": now_iso,
        }

    def _build_skipped_item(
        self,
        *,
        task_id: str,
        platform: str,
        store_code: str,
        warehouse_code: str | None,
        target_code: str,
        barcode: str,
        delta: int | None,
        dry_run: bool,
        reason: str,
        now_iso: str,
        sku_id: str | None = None,
        target_qty: int | None = None,
    ) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "platform": platform,
            "store_code": store_code,
            "warehouse_code": warehouse_code,
            "target_code": target_code,
            "barcode": barcode,
            "sku_id": sku_id,
            "spu_id": None,
            "delta": delta,
            "pre_qty": None,
            "target_qty": target_qty,
            "base_qty": None,
            "snapshot_qty": None,
            "status": "skipped",
            "reason": reason,
            "dry_run": int(dry_run),
            "write_state": "done",
            "intent_token": None,
            "ledger_recorded": 0,
            "updated_at": now_iso,
        }

    def _build_failed_item(
        self,
        *,
        task_id: str,
        platform: str,
        store_code: str,
        warehouse_code: str | None,
        target_code: str,
        barcode: str,
        sku_id: str | None,
        spu_id: str | None,
        delta: int | None,
        base_qty: int | None,
        snapshot_qty: int | None,
        dry_run: bool,
        reason: str,
        now_iso: str,
    ) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "platform": platform,
            "store_code": store_code,
            "warehouse_code": warehouse_code,
            "target_code": target_code,
            "barcode": barcode,
            "sku_id": sku_id,
            "spu_id": spu_id,
            "delta": delta,
            "pre_qty": None,
            "target_qty": None,
            "base_qty": base_qty,
            "snapshot_qty": snapshot_qty,
            "status": "failed",
            "reason": reason,
            "dry_run": int(dry_run),
            "write_state": "pending",
            "intent_token": None,
            "ledger_recorded": 0,
            "updated_at": now_iso,
        }

    def _insert_task_items_conn(self, conn: sqlite3.Connection, items: list[dict[str, Any]]) -> None:
        conn.executemany(
            """
            INSERT INTO task_items(
                task_id, platform, store_code, warehouse_code, target_code,
                barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                base_qty, snapshot_qty, status, reason, dry_run,
                write_state, intent_token, ledger_recorded, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            [
                (
                    it["task_id"],
                    it["platform"],
                    it["store_code"],
                    it["warehouse_code"],
                    it["target_code"],
                    it["barcode"],
                    it["sku_id"],
                    it["spu_id"],
                    it["delta"],
                    it["pre_qty"],
                    it["target_qty"],
                    it["base_qty"],
                    it["snapshot_qty"],
                    it["status"],
                    it["reason"],
                    it["dry_run"],
                    it["write_state"],
                    it["intent_token"],
                    it["ledger_recorded"],
                    it["updated_at"],
                )
                for it in items
            ],
        )

    def _mark_chunk_inflight(self, chunk: list[dict[str, Any]], batch_token: str, now_iso: str) -> None:
        """发起远程平台写请求前，先将写意图、pre_qty、target_qty 与 token 持久化落盘。"""
        with self.db.write_tx() as conn:
            for x in chunk:
                x["write_state"] = "in_flight"
                x["intent_token"] = batch_token
                x["status"] = "in_flight"
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'in_flight',
                        write_state = 'in_flight',
                        intent_token = ?,
                        pre_qty = ?,
                        target_qty = ?,
                        delta = ?,
                        spu_id = ?,
                        dry_run = ?,
                        updated_at = ?
                    WHERE item_id = ?;
                    """,
                    (
                        batch_token,
                        x.get("pre_qty"),
                        x.get("target_qty"),
                        x.get("delta"),
                        x.get("spu_id"),
                        int(bool(x.get("dry_run"))),
                        now_iso,
                        int(x["item_id"]),
                    ),
                )

    def _apply_row_results(
        self,
        chunk: list[dict[str, Any]],
        row_results: list[dict[str, Any]],
        *,
        key_fn: Any,
        item_key_fn: Any,
        now_iso: str,
    ) -> None:
        res_map = {key_fn(r): r for r in row_results}
        for x in chunk:
            k = item_key_fn(x)
            r = res_map.get(k)
            if r is None:
                # 网关未返回对应行结果（可能目标无档或部分行缺失）
                self._finalize_item_failed(x, reason="missing_row_result_from_gateway", write_state="pending", now_iso=now_iso)
            elif r.get("ok", False):
                self._finalize_item_success(
                    x,
                    target_qty=x.get("target_qty"),
                    delta=x.get("delta"),
                    dry_run=False,
                    now_iso=now_iso,
                    note="ok",
                )
            else:
                err = str(r.get("error") or "row_write_rejected")
                self._finalize_item_failed(x, reason=err, write_state="pending", now_iso=now_iso)

    def _finalize_item_success(
        self,
        item: dict[str, Any],
        *,
        target_qty: int | None,
        delta: int | None,
        dry_run: bool,
        now_iso: str,
        note: str = "",
    ) -> None:
        item_id = int(item["item_id"])
        item["status"] = "success"
        item["write_state"] = "done"
        item["target_qty"] = target_qty
        item["delta"] = delta
        item["dry_run"] = int(dry_run)
        with self.db.write_tx() as conn:
            cur = conn.execute("SELECT ledger_recorded FROM task_items WHERE item_id = ?;", (item_id,)).fetchone()
            already_recorded = bool(cur and cur["ledger_recorded"])
            conn.execute(
                """
                UPDATE task_items
                SET status = 'success',
                    write_state = 'done',
                    target_qty = ?,
                    delta = ?,
                    dry_run = ?,
                    reason = ?,
                    ledger_recorded = 1,
                    updated_at = ?
                WHERE item_id = ?;
                """,
                (target_qty, delta, int(dry_run), note, now_iso, item_id),
            )
            if not already_recorded:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO write_ledger(
                        platform, target_code, barcode, delta, target_qty,
                        dry_run, consumed, task_id, item_id, intent_token, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?);
                    """,
                    (
                        item["platform"],
                        item["target_code"],
                        item["barcode"],
                        delta,
                        target_qty,
                        int(dry_run),
                        item["task_id"],
                        item_id,
                        item.get("intent_token"),
                        now_iso,
                    ),
                )

    def _finalize_item_skipped(
        self,
        item: dict[str, Any],
        *,
        reason: str,
        now_iso: str,
        target_qty: int | None = None,
    ) -> None:
        item_id = int(item["item_id"])
        item["status"] = "skipped"
        item["write_state"] = "done"
        with self.db.write_tx() as conn:
            conn.execute(
                """
                UPDATE task_items
                SET status = 'skipped',
                    write_state = 'done',
                    target_qty = COALESCE(?, target_qty),
                    reason = ?,
                    updated_at = ?
                WHERE item_id = ?;
                """,
                (target_qty, reason, now_iso, item_id),
            )

    def _finalize_item_failed(
        self,
        item: dict[str, Any],
        *,
        reason: str,
        write_state: str,
        now_iso: str,
    ) -> None:
        item_id = int(item["item_id"])
        item["status"] = "failed"
        item["write_state"] = write_state
        with self.db.write_tx() as conn:
            conn.execute(
                """
                UPDATE task_items
                SET status = 'failed',
                    write_state = ?,
                    reason = ?,
                    updated_at = ?
                WHERE item_id = ?;
                """,
                (write_state, reason, now_iso, item_id),
            )

    def _recompute_task_summary_conn(self, conn: sqlite3.Connection, task_id: str, now_iso: str) -> None:
        rows = conn.execute(
            "SELECT status, dry_run FROM task_items WHERE task_id = ?;",
            (task_id,),
        ).fetchall()
        total = len(rows)
        succ = sum(1 for r in rows if r["status"] == "success")
        fail = sum(1 for r in rows if r["status"] in ("failed", "in_flight"))
        skip = sum(1 for r in rows if r["status"] == "skipped")
        queued = sum(1 for r in rows if r["status"] == "queued")
        all_dry = total > 0 and all(bool(r["dry_run"]) for r in rows)

        if queued > 0:
            t_status = "queued"
        elif fail == 0 and succ == 0 and skip > 0:
            t_status = "skipped"
        elif fail == 0:
            t_status = "success"
        elif succ > 0:
            t_status = "partial"
        else:
            t_status = "failed"

        msg = f"total={total}, success={succ}, failed={fail}, skipped={skip}"
        conn.execute(
            """
            UPDATE tasks
            SET status = ?,
                item_count = ?,
                success_count = ?,
                failed_count = ?,
                skipped_count = ?,
                dry_run = ?,
                message = ?,
                updated_at = ?
            WHERE task_id = ?;
            """,
            (t_status, total, succ, fail, skip, int(all_dry), msg, now_iso, task_id),
        )
