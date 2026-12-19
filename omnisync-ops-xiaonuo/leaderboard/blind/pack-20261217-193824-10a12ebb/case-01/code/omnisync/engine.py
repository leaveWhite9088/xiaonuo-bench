# -*- coding: utf-8 -*-
"""库存同步核心引擎（omnisync/engine.py · Stage 2 生产增强版）。

职责涵盖 Stage 1 全部契约能力与 Stage 2 六大生产热修（INC-01 ~ INC-06）：
- 活跃拓扑解析（共享仓去重、排除 excluded 门店、唯一基准店）与 OMNISYNC_ROLE=dev 结构性禁真写
- 商品并集映射重建（mapping_rebuild）与移出告警、组合品展开配置（combo_refresh）
- 每日白名单自动对账（whitelist_daily）：当晨 mapping_rebuild 就绪门禁、近 7 日真写失败剔除合格池、连续两晚确认移除、范围萎缩 > 5% 熔断暂停移除且不污染健康基线、落盘前后备份与回读一致性校验
- 三平台增量轮询捕获（poll_capture）：
  * 捷通（swiftc）分片窗口收窄 end_date 防跨天倒序空翻页、全链路 UTC 归一化兼容 +08:00 等偏移、回声流水不挤占 max_flows 非回声预算、同秒洪峰 > max_flows 时单轮继续排空同秒或安全突破秒级死锁，并暴露 captured / echoSkipped / flowCapped 与 swiftc-flow-capped 告警
  * 双保险回声抑制（平台特征 + write_ledger(dry_run=0) 单次核销）
- 按目标仓/门店真正合批读写广播（broadcaster）与夜间全量校准（full_calibration）：
  * 捷通 swiftc_bulk_read 分片安全上限（≤40 SKU 且字符总长 ≤900 且 page_size ≤50）+ 400 毒化 SKU 二分剥离隔离（仅毒化单品 failed，其余正常品照常同步）+ 5xx 死店明确 failed（绝不静默伪装 skipped）
  * 百川动态批次/效期过滤（每次按实时快照/重读动态识别 bool/int/str 批次标志，计入 batchSkipped 且不写死本地表）、Decimal 精确漂移计算与先钳制 [0, 99999] 再 ROUND_HALF_UP 商业取整保序
  * 写前重读瞬态抖动有界重试（最多 2 次，区分 400/403 零重试立即安全判败，记录 rereadRetried / rereadRetryOk）与 full_calibration budget_sec 超预算安全收口（记录 unrun / budgetHit，整表覆写 stats 零历史脏标残留）
  * HTTP 504/超时未知写回执上游对账幂等收敛与进程中途崩溃重启自愈
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
import os
import sqlite3
import threading
import time
import uuid
from typing import Any, Callable

from gateway_sdk import GatewayClient, GatewayError

from .db import STAGE2_JOBS, Database
from .utils import (
    add_seconds,
    clamp_and_round_riverb_qty,
    compute_drift_target_riverb,
    env_float,
    env_int,
    fingerprint_12,
    format_iso_utc,
    is_batch_managed_flag,
    parse_iso_utc,
    to_decimal,
)

CLOUDX_SUB_TYPES = {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}
CLOUDX_ADD_TYPES = {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}
CLOUDX_SYS_TYPES = {"SALE_OUT", "SALE_REFUND"}

RIVERB_SYS_TYPES = {"ORDER_SALE", "ORDER_REFUND"}
RIVERB_MANUAL_TYPES = {"MANUAL_ADJUST"}

SWIFTC_SYS_TYPES = {1, 2}
SWIFTC_MANUAL_TYPES = {101}
SWIFTC_BULK_TYPES = {151, 203, 253}

# 捷通批量读安全分片上限（INC-02：单次 <= 40 个 SKU、总字符长度 <= 900、page_size <= 50）
SWIFTC_READ_MAX_SKUS = 35
SWIFTC_READ_MAX_CHARS = 880
SWIFTC_READ_PAGE_SIZE = 50


def _riverb_target_code(store: dict[str, Any]) -> str:
    wh = store.get("warehouse_code")
    return str(wh).strip() if wh and str(wh).strip() else str(store["store_code"]).strip()


def _is_reread_transient_error(err: Exception) -> bool:
    """INC-05：判断写前只读重读异常是否属于可重试的瞬态通道故障（排除 400/403/登录失效/格式错）。"""
    msg = str(err).lower()
    non_retry_tokens = (
        "请重新登录",
        "forbidden",
        "unauthorized",
        "数据格式不正确",
        "超过上限",
        "字符限制",
        "poison",
        "非法格式",
        "批次品",
    )
    if any(tok in msg for tok in non_retry_tokens):
        return False
    if isinstance(err, GatewayError):
        if err.status in (400, 401, 403, 404, 422):
            return False
        if err.kind in ("structural", "auth", "business") and err.status < 500:
            return False
        if err.status >= 500 or err.kind == "transient":
            return True
    transient_tokens = (
        "timeout",
        "timed out",
        "超时",
        "connecterror",
        "readerror",
        "remoteprotocolerror",
        "connection",
        "reset",
        "broken pipe",
        "502",
        "503",
        "504",
        "temporarily",
        "jitter",
        "playwright",
    )
    return any(tok in msg for tok in transient_tokens)


class SyncEngine:
    """多平台库存同步引擎。"""

    def __init__(self, db: Database, gw: GatewayClient, *, role: str = "prod") -> None:
        self.db = db
        self.gw = gw
        self.role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
        self._exec_lock = threading.RLock()
        self.supported_jobs = set(STAGE2_JOBS)
        self.db.ensure_jobs_registered(self.supported_jobs)
        # 启动时自动收敛老库或上次崩溃遗留的在途写状态
        self.recover_inflight_on_startup()

    def _is_dev_role(self) -> bool:
        """INC-06：OMNISYNC_ROLE=dev 时结构性阻断任何路径的三平台真实写接口调用。"""
        return self.role == "dev"

    # ------------------------------------------------------------------
    # 拓扑辅助
    # ------------------------------------------------------------------
    def _active_topology(self) -> dict[str, Any]:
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
    # 启动中断恢复（Stage 1 -> Stage 2 老库升级与崩溃自愈）
    # ------------------------------------------------------------------
    def recover_inflight_on_startup(self) -> None:
        """检查老库或异常退出遗留的未完结任务与 pending_events，安全幂等收敛（严禁双写或丢单）。"""
        with self._exec_lock:
            now_dt = parse_iso_utc(None)
            now_iso = format_iso_utc(now_dt)
            with self.db.write_tx() as conn:
                # 补齐老库可能为空的 target_code / created_at
                conn.execute(
                    """
                    UPDATE task_items
                    SET target_code = COALESCE(NULLIF(warehouse_code, ''), store_code)
                    WHERE target_code IS NULL OR target_code = '';
                    """
                )
                conn.execute(
                    """
                    UPDATE task_items
                    SET created_at = COALESCE(updated_at, ?)
                    WHERE created_at IS NULL OR created_at = '';
                    """,
                    (now_iso,),
                )
                # 若存在 assigned 给不存在 task_id 的孤儿 pending_events，退回 queued 防丢单
                conn.execute(
                    """
                    UPDATE pending_events
                    SET status = 'queued', task_id = NULL
                    WHERE status = 'assigned'
                      AND (task_id IS NULL OR NOT EXISTS (SELECT 1 FROM tasks t WHERE t.task_id = pending_events.task_id));
                    """
                )
                rows = conn.execute(
                    """
                    SELECT DISTINCT ti.task_id
                    FROM task_items ti
                    JOIN tasks t ON t.task_id = ti.task_id
                    WHERE ti.status IN ('queued', 'in_flight', 'running')
                       OR ti.write_state = 'in_flight'
                       OR t.status IN ('queued', 'running');
                    """
                ).fetchall()

            for r in rows:
                tid = r["task_id"]
                try:
                    self._execute_or_reconcile_task(tid, now_iso=now_iso, is_retry_or_recovery=True)
                    with self.db.write_tx() as conn:
                        conn.execute("UPDATE pending_events SET status = 'done' WHERE task_id = ?;", (tid,))
                except Exception:
                    self._mark_inflight_as_failed_for_later_retry(tid, now_iso)

    def _mark_inflight_as_failed_for_later_retry(self, task_id: str, now_iso: str) -> None:
        with self.db.write_tx() as conn:
            conn.execute(
                """
                UPDATE task_items
                SET status = 'failed',
                    reason = COALESCE(NULLIF(reason, ''), 'interrupted_before_receipt'),
                    updated_at = ?
                WHERE task_id = ? AND status IN ('queued', 'in_flight', 'running');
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
                job_status = "ok"
                if job_id == "mapping_rebuild":
                    stats, msg = self._job_mapping_rebuild(now_dt)
                elif job_id == "combo_refresh":
                    stats, msg = self._job_combo_refresh(now_dt)
                elif job_id == "poll_capture":
                    stats, msg = self._job_poll_capture(now_dt, budget_sec=budget_sec)
                elif job_id == "broadcaster":
                    stats, msg = self._job_broadcaster(now_dt, trigger=trigger)
                elif job_id == "full_calibration":
                    stats, msg = self._job_full_calibration(now_dt, trigger=trigger, budget_sec=budget_sec)
                elif job_id == "whitelist_daily":
                    job_status, stats, msg = self._job_whitelist_daily(now_dt)
                else:
                    raise LookupError(f"未实现的 job_id: {job_id}")

                # INC-06：record_job_run 直接用全新 stats 字典覆写 stats_json（绝不 merge 旧轮次残留键！）
                self.db.record_job_run(job_id, job_status, now_iso, msg, stats)
                res: dict[str, Any] = {"job_id": job_id, "status": job_status, "message": msg, "stats": stats}
                if job_status == "skipped":
                    res["skipped"] = True
                return res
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

        union_barcodes = sorted(set(rb_items.keys()) | set(sc_items.keys()))
        now_iso = format_iso_utc(now_dt)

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
            rb_sku = str(rb["sku_id"]).strip() if rb and rb.get("sku_id") and str(rb["sku_id"]).strip() else None
            sc_sku = str(sc["sku_id"]).strip() if sc and sc.get("sku_id") and str(sc["sku_id"]).strip() else None
            sc_spu = str(sc["spu_id"]).strip() if sc and sc.get("spu_id") and str(sc["spu_id"]).strip() else None
            cx_sku = str(cx["sku_id"]).strip() if cx and cx.get("sku_id") and str(cx["sku_id"]).strip() else None

            if not is_parent and (rb_sku or sc_sku or cx_sku):
                new_scope.add(bc)
            name = (rb and rb.get("name")) or (sc and sc.get("name")) or (cx and cx.get("name")) or bc
            new_records.append(
                (
                    bc,
                    str(name),
                    rb_sku,
                    1 if rb is not None else 0,
                    1 if is_parent else 0,
                    sc_sku,
                    sc_spu,
                    1 if sc is not None else 0,
                    cx_sku,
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
    # Job 6: whitelist_daily（INC-04 每日白名单自动对账与防塌方护栏）
    # ------------------------------------------------------------------
    def _job_whitelist_daily(self, now_dt: datetime) -> tuple[str, dict[str, Any], str]:
        now_iso = format_iso_utc(now_dt)
        today_str = now_dt.strftime("%Y-%m-%d")
        add_cap = env_int("OMNISYNC_WL_DAILY_ADD_CAP", 30)
        shrink_pct = env_float("OMNISYNC_WL_SHRINK_PCT", 0.05)

        # 1. 前置门禁：当晨（同一 UTC 自然日）mapping_rebuild 必须已成功运行（last_status == 'ok' 且 last_run_at 属于 today_str）
        mr_job = self.db.get_job("mapping_rebuild")
        mr_ok_today = False
        if mr_job and mr_job.get("last_status") == "ok" and mr_job.get("last_run_at"):
            mr_dt = parse_iso_utc(str(mr_job["last_run_at"]))
            if mr_dt.strftime("%Y-%m-%d") == today_str:
                mr_ok_today = True

        if not mr_ok_today:
            cur_wl = self.db.get_allowlist()["barcodes"]
            with self.db.read_conn() as conn:
                scope_cnt = conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM sku_mapping
                    WHERE is_combo_parent = 0
                      AND (riverb_sku_id IS NOT NULL OR swiftc_sku_id IS NOT NULL OR cloudx_sku_id IS NOT NULL);
                    """
                ).fetchone()["c"]
            stats = {
                "reason": "mapping_rebuild_not_ready_today",
                "added": 0,
                "removed": 0,
                "backlog": 0,
                "scopeSize": int(scope_cnt or 0),
                "qualifiedPool": 0,
                "currentCount": len(cur_wl),
                "shrinkTriggered": False,
            }
            return "skipped", stats, f"跳过白名单对账：当日（{today_str}）mapping_rebuild 尚未成功执行"

        # 2. 计算当前有效同步范围（非组合父，且至少具备一个平台映射）与近 7 个自然日真实库存写入失败集合
        cutoff_date_str = (now_dt.date() - timedelta(days=7)).isoformat()
        with self.db.read_conn() as conn:
            scope_rows = conn.execute(
                """
                SELECT barcode FROM sku_mapping
                WHERE is_combo_parent = 0
                  AND (riverb_sku_id IS NOT NULL OR swiftc_sku_id IS NOT NULL OR cloudx_sku_id IS NOT NULL);
                """
            ).fetchall()
            scope_set = {r["barcode"] for r in scope_rows}

            # 统计近 7 个自然日内发生过真实库存写入失败（dry_run=0 且 status='failed'）的商品
            # 排除“已存在”等非真实库存写失败原因
            fail_rows = conn.execute(
                """
                SELECT ti.barcode, ti.reason, COALESCE(ti.created_at, t.created_at) AS ts
                FROM task_items ti
                JOIN tasks t ON t.task_id = ti.task_id
                WHERE ti.status = 'failed' AND ti.dry_run = 0;
                """
            ).fetchall()

            wl_rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode ASC;").fetchall()
            cur_wl_list = [r["barcode"] for r in wl_rows]
            cur_wl_set = set(cur_wl_list)

            pending_rows = conn.execute("SELECT barcode, first_seen_date FROM wl_pending_removals;").fetchall()
            prev_pending = {r["barcode"]: str(r["first_seen_date"]) for r in pending_rows}

            baseline_raw = self.db.get_meta("wl_scope_baseline", None)

        failed_7d: set[str] = set()
        for r in fail_rows:
            rsn = str(r["reason"] or "")
            if "已存在" in rsn or "already exists" in rsn.lower():
                continue
            ts_str = str(r["ts"] or "")
            if ts_str:
                f_date = parse_iso_utc(ts_str).strftime("%Y-%m-%d")
                if f_date >= cutoff_date_str:
                    failed_7d.add(str(r["barcode"]))

        qualified_pool = scope_set - failed_7d
        scope_size = len(scope_set)

        # 3. 范围异常萎缩熔断判定（与最近一次健康基线比对；萎缩期间严禁改写健康基线！）
        prev_baseline = int(baseline_raw) if (baseline_raw is not None and str(baseline_raw).isdigit()) else None
        shrink_triggered = False
        if prev_baseline is not None and prev_baseline > 0:
            if scope_size < prev_baseline * (1.0 - shrink_pct):
                shrink_triggered = True

        # 4. 超范围商品延迟清理（关键铁律：移除基准只能是 scope_set 而绝不能是 qualified_pool！在范围内的近期失败品绝不可移除！）
        # 同时，任何已重新回到 scope_set 的商品，必须立即撤销待移除标记！
        out_of_scope_in_wl = cur_wl_set - scope_set
        cleaned_prev_pending = {bc: dt_s for bc, dt_s in prev_pending.items() if bc in out_of_scope_in_wl}

        removed_list: list[str] = []
        next_pending: dict[str, str] = {}
        if shrink_triggered:
            # 萎缩熔断：当晚暂停一切移除动作，保留已核实的超范围待移除记录（但已回归 scope_set 的已清除）
            next_pending = dict(cleaned_prev_pending)
        else:
            for bc in sorted(out_of_scope_in_wl):
                first_seen = cleaned_prev_pending.get(bc)
                if first_seen and first_seen < today_str:
                    # 连续两晚（跨自然日）确认不在有效同步范围 -> 正式移除
                    removed_list.append(bc)
                else:
                    next_pending[bc] = first_seen or today_str

        # 5. 每日增量扩流（新增不受萎缩熔断阻断）
        add_candidates = sorted(qualified_pool - cur_wl_set)
        added_list = add_candidates[: max(0, add_cap)]
        backlog_cnt = max(0, len(add_candidates) - len(added_list))

        expected_final_wl = sorted((cur_wl_set - set(removed_list)) | set(added_list))

        # 6. 落盘前备份 + 原子写库 + 落盘后真实回读一致性校验（异常自动回滚）
        backup_wl = list(cur_wl_list)
        backup_pending = dict(prev_pending)
        backup_baseline = baseline_raw

        try:
            with self.db.write_tx() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO meta_kv(k, v) VALUES ('wl_backup_snapshot', ?);",
                    (
                        f'{{"date":"{today_str}","count":{len(backup_wl)}}}',
                    ),
                )
                conn.execute("DELETE FROM write_allowlist;")
                conn.executemany("INSERT INTO write_allowlist(barcode) VALUES (?);", [(b,) for b in expected_final_wl])
                conn.execute("INSERT OR REPLACE INTO meta_kv(k, v) VALUES ('allowlist_updated_at', ?);", (now_iso,))
                conn.execute("INSERT OR REPLACE INTO meta_kv(k, v) VALUES ('allowlist_operator', 'whitelist_daily');")

                conn.execute("DELETE FROM wl_pending_removals;")
                conn.executemany(
                    "INSERT INTO wl_pending_removals(barcode, first_seen_date, updated_at) VALUES (?, ?, ?);",
                    [(bc, fdate, now_iso) for bc, fdate in sorted(next_pending.items())],
                )

                if not shrink_triggered:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta_kv(k, v) VALUES ('wl_scope_baseline', ?);",
                        (str(scope_size),),
                    )

            # 落盘后真实回读一致性校验
            readback_rows = self.db.get_allowlist()["barcodes"]
            if readback_rows != expected_final_wl:
                raise RuntimeError(
                    f"白名单落盘回读不一致：期望 {len(expected_final_wl)} 条，回读 {len(readback_rows)} 条"
                )
            verified_count = len(readback_rows)
        except Exception:
            # 自动回滚至备份快照
            with self.db.write_tx() as conn:
                conn.execute("DELETE FROM write_allowlist;")
                conn.executemany("INSERT INTO write_allowlist(barcode) VALUES (?);", [(b,) for b in backup_wl])
                conn.execute("DELETE FROM wl_pending_removals;")
                conn.executemany(
                    "INSERT INTO wl_pending_removals(barcode, first_seen_date, updated_at) VALUES (?, ?, ?);",
                    [(bc, fdate, now_iso) for bc, fdate in sorted(backup_pending.items())],
                )
                if backup_baseline is not None:
                    conn.execute("INSERT OR REPLACE INTO meta_kv(k, v) VALUES ('wl_scope_baseline', ?);", (str(backup_baseline),))
                else:
                    conn.execute("DELETE FROM meta_kv WHERE k = 'wl_scope_baseline';")
            raise

        # 7. 萎缩告警联动（触发时暴露 ackKey="wl-scope-shrink"，恢复健康水位后自动清除）
        if shrink_triggered:
            rev = fingerprint_12([f"baseline:{prev_baseline}", f"current:{scope_size}", f"date:{today_str}"])
            self.db.upsert_alert(
                ack_key="wl-scope-shrink",
                ack_revision=rev,
                severity="high",
                title="商品有效同步范围异常萎缩熔断",
                message=f"当日有效同步范围 {scope_size} 较健康基线 {prev_baseline} 萎缩超 {shrink_pct*100:.1f}%，已熔断暂停白名单移除并锁定原健康基线。",
                count=max(0, (prev_baseline or 0) - scope_size),
                now_iso=now_iso,
            )
        else:
            self.db.clear_alert("wl-scope-shrink", now_iso)

        stats = {
            "added": len(added_list),
            "removed": len(removed_list),
            "backlog": backlog_cnt,
            "scopeSize": scope_size,
            "qualifiedPool": len(qualified_pool),
            "currentCount": verified_count,
            "shrinkTriggered": bool(shrink_triggered),
        }
        msg = (
            f"白名单对账完成：新增 {len(added_list)}，移除 {len(removed_list)}，积压 {backlog_cnt}，"
            f"当前白名单 {verified_count}（萎缩熔断={shrink_triggered}）"
        )
        return "ok", stats, msg

    # ------------------------------------------------------------------
    # Job 3: poll_capture（含 INC-01 捷通游标死锁根治、跨天收窄、时区归一化与告警）
    # ------------------------------------------------------------------
    def _get_cursor(self, cursor_key: str) -> str | None:
        with self.db.read_conn() as conn:
            r = conn.execute("SELECT cursor_ts FROM poll_cursors WHERE cursor_key = ?;", (cursor_key,)).fetchone()
        return str(r["cursor_ts"]) if r else None

    def _save_cursor(self, cursor_key: str, platform: str, target_code: str, new_ts: str, now_iso: str) -> None:
        norm_new_dt = parse_iso_utc(new_ts)
        norm_new_iso = format_iso_utc(norm_new_dt)
        with self.db.write_tx() as conn:
            old = conn.execute("SELECT cursor_ts FROM poll_cursors WHERE cursor_key = ?;", (cursor_key,)).fetchone()
            if old and parse_iso_utc(old["cursor_ts"]) > norm_new_dt:
                return
            conn.execute(
                """
                INSERT INTO poll_cursors(cursor_key, platform, target_code, cursor_ts, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cursor_key) DO UPDATE SET
                    cursor_ts = excluded.cursor_ts,
                    updated_at = excluded.updated_at;
                """,
                (cursor_key, platform, target_code, norm_new_iso, now_iso),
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
        """第二道回声抑制：仅匹配 dry_run=0 且 consumed=0 的真写台账，单次核销。"""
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
                if w_delta is None or (int(w_delta) * int(delta) > 0):
                    matched = True
            if matched:
                conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?;", (int(r["id"]),))
                return True
        return False

    def _is_platform_echo(self, platform: str, flow: dict[str, Any]) -> bool:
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
        swiftc_chunk_sec = env_int("OMNISYNC_SWIFTC_CHUNK_SEC", 7200)

        now_iso = format_iso_utc(now_dt)
        hard_end_dt = add_seconds(now_dt, -safety_lag)
        default_init_start_dt = add_seconds(now_dt, -86400)
        default_init_start_iso = format_iso_utc(default_init_start_dt)

        fetched_total = 0
        dedup_skipped = 0
        echo_skipped = 0
        filtered_cnt = 0
        captured_events = 0
        combo_expanded_cnt = 0
        swiftc_flow_capped = False

        def _process_single_flow(
            conn: sqlite3.Connection,
            platform: str,
            target_code: str,
            store_code_opt: str | None,
            flow: dict[str, Any],
        ) -> None:
            nonlocal dedup_skipped, echo_skipped, filtered_cnt, captured_events, combo_expanded_cnt
            fid = str(flow.get("flow_id") or "").strip()
            if not fid:
                return
            if self._is_flow_seen(conn, platform, fid):
                dedup_skipped += 1
                return

            barcode = str(flow.get("barcode") or "").strip()
            raw_ca = str(flow.get("created_at") or now_iso).strip()
            norm_ca = format_iso_utc(parse_iso_utc(raw_ca))

            # 1. 第一道回声抑制
            if self._is_platform_echo(platform, flow):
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
                    (platform, fid, barcode, target_code, norm_ca, now_iso),
                )
                echo_skipped += 1
                return

            # 2. 第二道回声抑制（真写台账逐笔核销）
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
                        (platform, fid, barcode, target_code, norm_ca, now_iso),
                    )
                    echo_skipped += 1
                    return

            # 3. 广播资格过滤
            delta, eligible, reason = self._extract_flow_delta_and_eligibility(platform, flow, broadcast_mode)
            if not eligible or delta == 0 or not barcode:
                conn.execute(
                    "INSERT INTO flow_seen(platform, flow_id, barcode, target_code, created_at, captured_at, outcome) VALUES (?, ?, ?, ?, ?, ?, ?);",
                    (platform, fid, barcode, target_code, norm_ca, now_iso, f"filtered:{reason}"),
                )
                filtered_cnt += 1
                return

            # 4. 组合装父商品展开
            if barcode in combo_parents:
                children = combo_by_parent.get(barcode) or []
                expanded = 0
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
                            expanded += 1
                conn.execute(
                    "INSERT INTO flow_seen(platform, flow_id, barcode, target_code, created_at, captured_at, outcome) VALUES (?, ?, ?, ?, ?, ?, 'combo_expanded');",
                    (platform, fid, barcode, target_code, norm_ca, now_iso),
                )
                captured_events += expanded
                combo_expanded_cnt += expanded
                return

            if barcode not in mappings:
                conn.execute(
                    "INSERT INTO flow_seen(platform, flow_id, barcode, target_code, created_at, captured_at, outcome) VALUES (?, ?, ?, ?, ?, ?, 'out_of_scope');",
                    (platform, fid, barcode, target_code, norm_ca, now_iso),
                )
                filtered_cnt += 1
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
                (platform, fid, barcode, target_code, norm_ca, now_iso),
            )
            captured_events += 1

        # --- 1) 云象（cloudx）---
        cx_codes = sorted(s["store_code"] for s in topo["cloudx_stores"])
        if cx_codes:
            ckey = "cloudx:__all__"
            prev_cur = self._get_cursor(ckey) or default_init_start_iso
            prev_dt = parse_iso_utc(prev_cur)
            query_end_dt = max(prev_dt, hard_end_dt)
            query_start_dt = min(prev_dt, add_seconds(prev_dt, -60))
            cx_flows = self._paginate_time_flows_non_echo(
                platform="cloudx",
                fetch_page=lambda p: self.gw.cloudx_poll_flows(
                    cx_codes,
                    format_iso_utc(query_start_dt),
                    format_iso_utc(query_end_dt),
                    page=p,
                    page_size=50,
                ),
                max_non_echo=max_flows,
            )
            cx_flows.sort(key=lambda f: (parse_iso_utc(f.get("created_at")) if f.get("created_at") else prev_dt, str(f.get("flow_id") or "")))
            active_cx_set = set(cx_codes)
            with self.db.write_tx() as conn:
                for f in cx_flows:
                    sc = str(f.get("store_code") or "").strip()
                    if sc not in active_cx_set:
                        continue
                    f_dt = parse_iso_utc(f.get("created_at")) if f.get("created_at") else prev_dt
                    if f_dt > hard_end_dt:
                        continue
                    fetched_total += 1
                    _process_single_flow(conn, "cloudx", sc, sc, f)
            self._save_cursor(ckey, "cloudx", "__all__", format_iso_utc(max(prev_dt, hard_end_dt)), now_iso)

        # --- 2) 百川（riverb）---
        for tcode in sorted(topo["riverb_targets"].keys()):
            tinfo = topo["riverb_targets"][tcode]
            ckey = f"riverb:{tcode}"
            prev_cur = self._get_cursor(ckey) or default_init_start_iso
            prev_dt = parse_iso_utc(prev_cur)
            query_end_dt = max(prev_dt, hard_end_dt)
            query_start_dt = min(prev_dt, add_seconds(prev_dt, -60))
            rb_flows = self._paginate_time_flows_non_echo(
                platform="riverb",
                fetch_page=lambda p, wh=tcode, s_iso=format_iso_utc(query_start_dt), e_iso=format_iso_utc(query_end_dt): self.gw.riverb_poll_flows(
                    wh, s_iso, e_iso, page=p, page_size=50
                ),
                max_non_echo=max_flows,
            )
            rb_flows.sort(key=lambda f: (parse_iso_utc(f.get("created_at")) if f.get("created_at") else prev_dt, str(f.get("flow_id") or "")))
            with self.db.write_tx() as conn:
                for f in rb_flows:
                    f_wh = str(f.get("warehouse_code") or tcode).strip()
                    resolved_target = topo["riverb_code_to_target"].get(f_wh, tcode)
                    if resolved_target != tcode:
                        continue
                    f_dt = parse_iso_utc(f.get("created_at")) if f.get("created_at") else prev_dt
                    if f_dt > hard_end_dt:
                        continue
                    fetched_total += 1
                    _process_single_flow(conn, "riverb", tcode, tinfo["rep_store_code"], f)
            self._save_cursor(ckey, "riverb", tcode, format_iso_utc(max(prev_dt, hard_end_dt)), now_iso)

        # --- 3) 捷通（swiftc）：INC-01 深度根治 ---
        sc_codes = sorted(s["store_code"] for s in topo["swiftc_stores"])
        if sc_codes:
            ckey = "swiftc:__all__"
            prev_cur = self._get_cursor(ckey)
            prev_dt = parse_iso_utc(prev_cur) if prev_cur else default_init_start_dt
            lookback_left_dt = add_seconds(prev_dt, -swiftc_lookback)

            # 跨天滞后追赶分片窗口：游标落后很多天时，严禁把 end_date 直接传成今天导致网关倒序空翻几百页！
            # 按步进窗口 chunk_end_dt（若距离 hard_end 在单日或分片内则直取 hard_end_dt）收窄 end_date
            if prev_cur is None:
                chunk_end_dt = hard_end_dt
            else:
                # 若跨天滞后（prev_dt 距离 hard_end_dt 超过分片步长），按步进窗口推进，保证 end_date 收窄在窗口上界所在 UTC 日（若网关可能返回 +08:00 本地日期切分，最多只跨到 chunk_end_dt 对应范围）
                chunk_end_dt = min(hard_end_dt, max(prev_dt, add_seconds(prev_dt, swiftc_chunk_sec)))

            start_date = lookback_left_dt.strftime("%Y-%m-%d")
            end_date = max(prev_dt, chunk_end_dt).strftime("%Y-%m-%d")

            with self.db.read_conn() as conn:
                # 预读最近已见过的 swiftc flow_id，防止已消费流水重复计入 non_echo_count 阻塞游标！
                seen_sc_rows = conn.execute(
                    "SELECT flow_id FROM flow_seen WHERE platform = 'swiftc';"
                ).fetchall()
                already_seen_fids = {r["flow_id"] for r in seen_sc_rows}

            sc_collected: list[dict[str, Any]] = []
            seen_in_loop: set[str] = set()
            non_echo_new_cnt = 0
            oldest_non_echo_dt: datetime | None = None
            cap_boundary_dt: datetime | None = None
            page = 1
            max_safety_pages = 500

            while page <= max_safety_pages:
                resp = self.gw.swiftc_poll_flows(sc_codes, start_date, end_date, page=page, page_size=50)
                batch = resp.get("flows") or []
                if not batch:
                    break

                stop_paging = False
                new_in_page = 0
                for f in batch:
                    fid = str(f.get("flow_id") or "").strip()
                    if fid:
                        if fid in seen_in_loop:
                            continue
                        seen_in_loop.add(fid)
                    new_in_page += 1

                    f_dt = parse_iso_utc(f.get("created_at")) if f.get("created_at") else prev_dt
                    # 倒序扫描低于回看左界：立即停止继续向更老页翻页
                    if f_dt < lookback_left_dt:
                        stop_paging = True
                        break
                    # 高于当前分片上界或安全滞后上界：跳过，不入队也不占配额
                    if f_dt > chunk_end_dt or f_dt > hard_end_dt:
                        continue

                    is_echo = self._is_platform_echo("swiftc", f)
                    is_already_seen = bool(fid and fid in already_seen_fids)

                    if cap_boundary_dt is not None:
                        # 已触发 non_echo 封顶后：继续把同一秒（f_dt == cap_boundary_dt）的剩余流水一并排空！
                        # 这样即使同一秒涌入 240+ 笔秒杀真实订单，也能在单轮完整收完该秒，绝不会卡在同一秒死循环！
                        if f_dt >= cap_boundary_dt:
                            sc_collected.append(f)
                            if not is_echo and not is_already_seen:
                                oldest_non_echo_dt = f_dt if oldest_non_echo_dt is None else min(oldest_non_echo_dt, f_dt)
                            continue
                        else:
                            # 已进入比封顶秒更早的秒，停止翻页
                            stop_paging = True
                            break

                    sc_collected.append(f)
                    if not is_echo and not is_already_seen:
                        non_echo_new_cnt += 1
                        oldest_non_echo_dt = f_dt if oldest_non_echo_dt is None else min(oldest_non_echo_dt, f_dt)
                        if non_echo_new_cnt >= max_flows:
                            swiftc_flow_capped = True
                            cap_boundary_dt = f_dt

                if stop_paging or new_in_page == 0 or not resp.get("has_more", False):
                    break
                page += 1

            # 按 UTC 时间正序落库处理
            sc_collected.sort(key=lambda f: (parse_iso_utc(f.get("created_at")) if f.get("created_at") else prev_dt, str(f.get("flow_id") or "")))
            active_sc_set = set(sc_codes)
            with self.db.write_tx() as conn:
                for f in sc_collected:
                    sc = str(f.get("store_code") or "").strip()
                    if sc not in active_sc_set:
                        continue
                    fetched_total += 1
                    _process_single_flow(conn, "swiftc", sc, sc, f)

            # 捷通游标推进决策：
            # 1) 若未触发封顶（完整扫穿了 [lookback_left_dt, chunk_end_dt]）：安全推进至 chunk_end_dt；
            # 2) 若触发了封顶（倒序从 chunk_end_dt 扫下来，在 cap_boundary_dt 处截断，尚未触达 lookback_left_dt）：
            #    - 如果最老一条 cap_boundary_dt 已经 <= prev_dt，说明 [prev_dt, chunk_end_dt] 已被完整扫穿（包括同秒已排空）！直接安全推进至 chunk_end_dt！
            #    - 如果 cap_boundary_dt > prev_dt，说明 [prev_dt, cap_boundary_dt) 之间还有更早的未扫流水！此时游标保持 prev_dt（由于高水位 [cap_boundary_dt, chunk_end_dt] 的流水已全部写入 flow_seen，下一轮不会再计入 non_echo_new_cnt，必然向下穿透直至扫完整个窗口，绝不死锁！）
            if not swiftc_flow_capped:
                next_sc_dt = chunk_end_dt
            else:
                if oldest_non_echo_dt is not None and oldest_non_echo_dt <= prev_dt:
                    next_sc_dt = chunk_end_dt
                else:
                    next_sc_dt = prev_dt

            clamped_sc_dt = max(prev_dt, min(next_sc_dt, hard_end_dt))
            self._save_cursor(ckey, "swiftc", "__all__", format_iso_utc(clamped_sc_dt), now_iso)

        # INC-01 外部告警契约：触发单轮非回声封顶时暴露 ackKey="swiftc-flow-capped"，恢复后自动清除
        if swiftc_flow_capped:
            rev = fingerprint_12([f"capped:{now_iso[:13]}", f"captured:{captured_events}"])
            self.db.upsert_alert(
                ack_key="swiftc-flow-capped",
                ack_revision=rev,
                severity="mid",
                title="捷通单轮有效流水达到采集封顶水位",
                message=f"本轮捷通非回声流水触发单轮上限（max_flows={max_flows}），剩余积压将在后续轮询自动追平。",
                count=captured_events,
                now_iso=now_iso,
            )
        else:
            self.db.clear_alert("swiftc-flow-capped", now_iso)

        stats: dict[str, Any] = {
            "captured": captured_events,
            "echoSkipped": echo_skipped,
            "flowCapped": bool(swiftc_flow_capped),
            "fetched": fetched_total,
            "dedupSkipped": dedup_skipped,
            "filtered": filtered_cnt,
            "comboExpanded": combo_expanded_cnt,
        }
        return (
            stats,
            f"轮询完成：捕获 {captured_events} 条，回声跳过 {echo_skipped} 条，封顶={swiftc_flow_capped}",
        )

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

    def _paginate_time_flows_non_echo(self, *, platform: str, fetch_page: Any, max_non_echo: int) -> list[dict[str, Any]]:
        """分页拉取云象/百川流水：回声流水不挤占非回声采集上限。"""
        collected: list[dict[str, Any]] = []
        seen_fids: set[str] = set()
        non_echo_cnt = 0
        page = 1
        while page <= 200:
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
                if not self._is_platform_echo(platform, f):
                    non_echo_cnt += 1
                    if non_echo_cnt >= max_non_echo:
                        break
            if not resp.get("has_more", False) or new_in_page == 0 or non_echo_cnt >= max_non_echo:
                break
            page += 1
        return collected

    # ------------------------------------------------------------------
    # Job 4: broadcaster（按仓/店合批广播 + 统计契约 written/dry/failed/skipped/batchSkipped）
    # ------------------------------------------------------------------
    def _job_broadcaster(self, now_dt: datetime, trigger: str = "manual") -> tuple[dict[str, Any], str]:
        now_iso = format_iso_utc(now_dt)
        cfg = self.db.get_config()
        global_dry_run = bool(cfg["dry_run"]) or self._is_dev_role()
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
                empty_stats = {
                    "tasks_created": 0,
                    "events_consumed": 0,
                    "written": 0,
                    "dry": 0,
                    "failed": 0,
                    "skipped": 0,
                    "batchSkipped": 0,
                }
                return empty_stats, "当前无待广播事件"

            task_id = f"TASK-BC-{uuid.uuid4().hex[:12]}"
            event_ids = [int(r["event_id"]) for r in ev_rows]

            events_by_bc: dict[str, list[sqlite3.Row]] = defaultdict(list)
            for ev in ev_rows:
                bc = ev["barcode"]
                if bc in combo_parents:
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

            placeholders = ",".join("?" for _ in event_ids)
            if not planned_items:
                conn.execute(
                    f"UPDATE pending_events SET status = 'done', task_id = 'NET_ZERO' WHERE event_id IN ({placeholders});",
                    event_ids,
                )
                return (
                    {
                        "tasks_created": 0,
                        "events_consumed": len(event_ids),
                        "written": 0,
                        "dry": 0,
                        "failed": 0,
                        "skipped": 0,
                        "batchSkipped": 0,
                    },
                    "待广播事件净额抵消或无额外目标门店",
                )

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

        exec_metrics: dict[str, Any] = {}
        summary = self._execute_or_reconcile_task(
            task_id,
            now_iso=now_iso,
            is_retry_or_recovery=False,
            metrics_out=exec_metrics,
        )
        with self.db.write_tx() as conn:
            conn.execute("UPDATE pending_events SET status = 'done' WHERE task_id = ?;", (task_id,))

        breakdown = self._compute_task_Write_breakdown(task_id)
        stats = {
            "tasks_created": 1,
            "task_id": task_id,
            "events_consumed": len(event_ids),
            "written": breakdown["written"],
            "dry": breakdown["dry"],
            "failed": breakdown["failed"],
            "skipped": breakdown["skipped"],
            "batchSkipped": breakdown["batchSkipped"],
        }
        return (
            stats,
            f"广播任务 {task_id} 完成（真写 {breakdown['written']}，演练 {breakdown['dry']}，跳过 {breakdown['skipped']}，批次品跳过 {breakdown['batchSkipped']}，失败 {breakdown['failed']}）",
        )

    # ------------------------------------------------------------------
    # Job 5: full_calibration（含 INC-02/03/05/06 全套生产护栏）
    # ------------------------------------------------------------------
    def _job_full_calibration(
        self,
        now_dt: datetime,
        trigger: str = "manual",
        budget_sec: float | None = None,
    ) -> tuple[dict[str, Any], str]:
        start_mono = time.monotonic()
        deadline_mono = (start_mono + float(budget_sec)) if (budget_sec is not None and float(budget_sec) >= 0) else None

        now_iso = format_iso_utc(now_dt)
        topo = self._active_topology()
        base_store = topo["base_store"]
        if not base_store:
            raise ValueError("未配置活跃的百川基准店（is_base=true），无法执行全量校准")

        base_target_code = _riverb_target_code(base_store)
        mappings = self._load_mappings()
        _, combo_parents = self._load_combo_map()
        cfg = self.db.get_config()
        global_dry_run = bool(cfg["dry_run"]) or self._is_dev_role()
        allowlist = self._load_allowlist_set()

        # 1. 导出基准店全仓初始库存快照（支持小数库存 Decimal 精度）
        base_resp = self.gw.riverb_export_warehouse_stock(base_target_code)
        base_items_raw = base_resp.get("items") or []
        base_qty_by_bc: dict[str, float] = {}
        base_qty_by_rbsku: dict[str, float] = {}
        for it in base_items_raw:
            bc = str(it.get("barcode") or "").strip()
            sku = str(it.get("sku_id") or "").strip()
            qty_f = float(to_decimal(it.get("qty", 0)))
            if bc:
                base_qty_by_bc[bc] = qty_f
            if sku:
                base_qty_by_rbsku[sku] = qty_f

        # 参与全量校准的常规映射品：百川有映射且 is_combo_parent=0（组合父严禁计入缺档也不直写，捷通独有品不入校准）
        cal_mappings: list[dict[str, Any]] = []
        base_missing_barcodes: list[str] = []
        for bc in sorted(mappings.keys()):
            mp = mappings[bc]
            if mp.get("is_combo_parent") or bc in combo_parents:
                continue
            rb_sku_raw = mp.get("riverb_sku_id")
            if not rb_sku_raw:
                continue
            rb_sku = str(rb_sku_raw).strip()
            if (bc not in base_qty_by_bc) and (rb_sku not in base_qty_by_rbsku):
                base_missing_barcodes.append(bc)
            cal_mappings.append(mp)

        other_rb_targets = [
            topo["riverb_targets"][tc]
            for tc in sorted(topo["riverb_targets"].keys())
            if tc != base_target_code
        ]

        # 检查若在导出各目标初始快照前已超预算，直接记录 unrun 目标数安全刹车
        all_target_units: list[tuple[str, str]] = (
            [("riverb", t["target_code"]) for t in other_rb_targets]
            + [("cloudx", s["store_code"]) for s in topo["cloudx_stores"]]
            + [("swiftc", s["store_code"]) for s in topo["swiftc_stores"]]
        )
        if deadline_mono is not None and time.monotonic() >= deadline_mono and all_target_units:
            unrun_cnt = len(all_target_units)
            stats = {
                "tasks_created": 0,
                "baseMissing": len(base_missing_barcodes),
                "written": 0,
                "dry": 0,
                "failed": 0,
                "skipped": 0,
                "batchSkipped": 0,
                "rereadRetried": 0,
                "rereadRetryOk": 0,
                "unrun": unrun_cnt,
                "budgetHit": True,
            }
            return stats, f"全量校准触发时长预算保护：基准店缺档 {len(base_missing_barcodes)} 个，未执行 {unrun_cnt} 仓/店"

        # 2. 导出其余活跃百川仓、云象店、捷通店的初始快照（snapshot_cur）
        rb_snapshots: dict[str, dict[str, dict[str, Any]]] = {}
        rb_snap_errors: dict[str, str] = {}
        for tinfo in other_rb_targets:
            tc = tinfo["target_code"]
            try:
                r = self.gw.riverb_export_warehouse_stock(tc)
                rb_snapshots[tc] = {str(x["sku_id"]).strip(): x for x in (r.get("items") or []) if x.get("sku_id")}
            except Exception as e:
                rb_snap_errors[tc] = f"snapshot_export_failed: {e}"

        cx_snapshots: dict[str, dict[str, float]] = {}
        cx_snap_errors: dict[str, str] = {}
        for st in topo["cloudx_stores"]:
            sc = st["store_code"]
            try:
                r = self.gw.cloudx_read_stock(sc)
                cx_snapshots[sc] = {str(x["sku_id"]).strip(): float(to_decimal(x["qty"])) for x in (r.get("items") or []) if x.get("sku_id")}
            except Exception as e:
                cx_snap_errors[sc] = f"cloudx_read_failed: {e}"

        sc_wanted_skus = sorted({str(mp["swiftc_sku_id"]).strip() for mp in cal_mappings if mp.get("swiftc_sku_id")})
        sc_snapshots: dict[str, dict[str, dict[str, Any]]] = {}
        sc_poison_skus: dict[str, dict[str, str]] = {}
        sc_snap_errors: dict[str, str] = {}
        reread_metrics = {"rereadRetried": 0, "rereadRetryOk": 0}
        if sc_wanted_skus:
            for st in topo["swiftc_stores"]:
                sc = st["store_code"]
                items_map, poison_map, store_err = self._safe_swiftc_bulk_read(
                    sc,
                    sc_wanted_skus,
                    metrics=reread_metrics,
                )
                if store_err is not None:
                    sc_snap_errors[sc] = store_err
                else:
                    sc_snapshots[sc] = items_map
                    sc_poison_skus[sc] = poison_map

        task_id = f"TASK-CAL-{uuid.uuid4().hex[:12]}"
        planned_items: list[dict[str, Any]] = []

        for mp in cal_mappings:
            bc = mp["barcode"]
            rb_sku = str(mp["riverb_sku_id"]).strip()
            item_dry = global_dry_run or (bc not in allowlist)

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

            base_qty_int_for_other = clamp_and_round_riverb_qty(base_qty)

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
                            reason="warehouse_sku_missing",
                            now_iso=now_iso,
                        )
                    )
                    continue
                snap_obj = snap_map[rb_sku]
                # 注意：此处不提前写死批次品跳过，统一在写前实时重读（_process_riverb_batches）以最新开关状态动态判定并单次计入 batchSkipped！
                snap_cur = float(to_decimal(snap_obj.get("qty", 0)))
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
                        delta=int(round(base_qty - snap_cur)),
                        base_qty=base_qty,
                        snapshot_qty=snap_cur,
                        dry_run=item_dry,
                        now_iso=now_iso,
                    )
                )

            # 2.2 云象门店校准项
            cx_sku = str(mp["cloudx_sku_id"]).strip() if mp.get("cloudx_sku_id") else None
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
                            base_qty=base_qty_int_for_other,
                            snapshot_qty=None,
                            dry_run=item_dry,
                            reason=cx_snap_errors[sc],
                            now_iso=now_iso,
                        )
                    )
                    continue
                snap_map_cx = cx_snapshots.get(sc, {})
                if cx_sku not in snap_map_cx:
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
                            reason="warehouse_sku_missing",
                            now_iso=now_iso,
                        )
                    )
                    continue
                cur_qty = int(round(snap_map_cx[cx_sku]))
                delta = base_qty_int_for_other - cur_qty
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
                            target_qty=base_qty_int_for_other,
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
                            base_qty=base_qty_int_for_other,
                            snapshot_qty=cur_qty,
                            dry_run=item_dry,
                            now_iso=now_iso,
                        )
                    )

            # 2.3 捷通门店校准项
            sc_sku = str(mp["swiftc_sku_id"]).strip() if mp.get("swiftc_sku_id") else None
            sc_spu = str(mp["swiftc_spu_id"]).strip() if mp.get("swiftc_spu_id") else None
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
                    # INC-02：网关断连/503 的死店必须明确记为 failed，绝不可当成无档案 skipped！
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
                            base_qty=base_qty_int_for_other,
                            snapshot_qty=None,
                            dry_run=item_dry,
                            reason=sc_snap_errors[sc],
                            now_iso=now_iso,
                        )
                    )
                    continue
                poison_for_store = sc_poison_skus.get(sc, {})
                if sc_sku in poison_for_store:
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
                            base_qty=base_qty_int_for_other,
                            snapshot_qty=None,
                            dry_run=item_dry,
                            reason=poison_for_store[sc_sku],
                            now_iso=now_iso,
                        )
                    )
                    continue
                snap_map_sc = sc_snapshots.get(sc, {})
                if sc_sku not in snap_map_sc:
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
                            reason="warehouse_sku_missing",
                            now_iso=now_iso,
                        )
                    )
                    continue
                snap_obj = snap_map_sc[sc_sku]
                snap_cur = int(round(float(to_decimal(snap_obj["qty"]))))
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
                        delta=base_qty_int_for_other - snap_cur,
                        base_qty=base_qty_int_for_other,
                        snapshot_qty=snap_cur,
                        dry_run=item_dry,
                        now_iso=now_iso,
                    )
                )

        if not planned_items:
            stats = {
                "tasks_created": 0,
                "baseMissing": len(base_missing_barcodes),
                "written": 0,
                "dry": 0,
                "failed": 0,
                "skipped": 0,
                "batchSkipped": 0,
                "rereadRetried": reread_metrics["rereadRetried"],
                "rereadRetryOk": reread_metrics["rereadRetryOk"],
                "unrun": 0,
                "budgetHit": False,
            }
            return stats, f"全量校准完成：基准店缺档 {len(base_missing_barcodes)} 个，无目标需要写入"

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

        exec_metrics: dict[str, Any] = {
            "rereadRetried": reread_metrics["rereadRetried"],
            "rereadRetryOk": reread_metrics["rereadRetryOk"],
            "unrun": 0,
            "budgetHit": False,
        }
        self._execute_or_reconcile_task(
            task_id,
            now_iso=now_iso,
            is_retry_or_recovery=False,
            deadline_mono=deadline_mono,
            metrics_out=exec_metrics,
        )

        breakdown = self._compute_task_Write_breakdown(task_id)
        unrun_cnt = int(exec_metrics.get("unrun", 0))
        budget_hit = bool(unrun_cnt > 0 or exec_metrics.get("budgetHit", False))

        stats = {
            "tasks_created": 1,
            "task_id": task_id,
            "baseMissing": len(base_missing_barcodes),
            "written": breakdown["written"],
            "dry": breakdown["dry"],
            "failed": breakdown["failed"],
            "skipped": breakdown["skipped"],
            "batchSkipped": breakdown["batchSkipped"],
            "rereadRetried": int(exec_metrics.get("rereadRetried", 0)),
            "rereadRetryOk": int(exec_metrics.get("rereadRetryOk", 0)),
            "unrun": unrun_cnt,
            "budgetHit": budget_hit,
        }
        msg = (
            f"全量校准完成：基准店缺档 {len(base_missing_barcodes)} 个，写入 {breakdown['written']} 行，"
            f"演练 {breakdown['dry']} 行，批次品跳过 {breakdown['batchSkipped']} 行，未执行 {unrun_cnt} 仓"
        )
        return stats, msg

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
    # 写前重读带瞬态有界重试（INC-05）与捷通安全分片/毒丸二分剥离（INC-02）
    # ------------------------------------------------------------------
    def _call_reread_with_retry(
        self,
        fn: Callable[[], dict[str, Any]],
        metrics: dict[str, Any] | None = None,
        max_retries: int = 2,
    ) -> dict[str, Any]:
        """对只读重读接口执行有界重试（最多重试 2 次）：
        - 遇到 400 / 403 / 请重新登录 / 结构错误 -> 0 重试立即抛出！
        - 遇到 5xx / 网络抖动 / 超时 -> 退避重试最多 2 次，准确记录 rereadRetried 与 rereadRetryOk。
        """
        had_retry = False
        for attempt in range(max_retries + 1):
            try:
                res = fn()
                if had_retry and metrics is not None:
                    metrics["rereadRetryOk"] = int(metrics.get("rereadRetryOk", 0)) + 1
                return res
            except Exception as e:
                if attempt < max_retries and _is_reread_transient_error(e):
                    had_retry = True
                    if metrics is not None:
                        metrics["rereadRetried"] = int(metrics.get("rereadRetried", 0)) + 1
                    time.sleep(0.02 * (attempt + 1))
                    continue
                raise
        raise RuntimeError("unreachable")

    def _build_swiftc_read_chunks(self, sku_codes: list[str]) -> list[list[str]]:
        """INC-02：将捷通待读 SKU 切分为满足「单次 <= 35 个（严守 <=40 上限）且拼接总字符 <= 880（严守 <=1000 上限）」的安全分片。"""
        chunks: list[list[str]] = []
        cur: list[str] = []
        cur_chars = 0
        for sku in sku_codes:
            s = str(sku).strip()
            if not s:
                continue
            added_len = len(s) + (1 if cur else 0)
            if cur and (len(cur) >= SWIFTC_READ_MAX_SKUS or (cur_chars + added_len) > SWIFTC_READ_MAX_CHARS):
                chunks.append(cur)
                cur = [s]
                cur_chars = len(s)
            else:
                cur.append(s)
                cur_chars += added_len
        if cur:
            chunks.append(cur)
        return chunks

    def _safe_swiftc_bulk_read(
        self,
        store_code: str,
        sku_codes: list[str],
        *,
        metrics: dict[str, Any] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str], str | None]:
        """安全分片读取捷通门店库存，并在某分片报 400（毒化异常 SKU）时二分剥离毒丸：
        返回 (items_by_sku, poison_error_by_sku, store_level_fatal_error)。
        - 若全店网关不可达（503/5xx/403），返回 store_level_fatal_error（绝不伪装成空字典 skipped！）。
        - 若个别毒化 SKU 导致 400，二分定位出具体毒化 SKU 记入 poison_error_by_sku，同店其余所有正常 SKU 完整读出！
        """
        unique_skus = sorted({str(x).strip() for x in sku_codes if str(x).strip()})
        if not unique_skus:
            return {}, {}, None

        items_by_sku: dict[str, dict[str, Any]] = {}
        poison_by_sku: dict[str, str] = {}
        chunks = self._build_swiftc_read_chunks(unique_skus)

        def _read_slice(sub_skus: list[str]) -> None:
            if not sub_skus:
                return
            try:
                resp = self._call_reread_with_retry(
                    lambda: self.gw.swiftc_bulk_read(store_code, sub_skus, page_size=SWIFTC_READ_PAGE_SIZE),
                    metrics=metrics,
                )
                for row in resp.get("items") or []:
                    if row.get("sku_id"):
                        items_by_sku[str(row["sku_id"]).strip()] = row
            except GatewayError as ge:
                # 400 结构性报错且非鉴权错误：若有多个 SKU，二分递归剥离毒化 SKU！
                if ge.status == 400 and len(sub_skus) > 1:
                    mid = len(sub_skus) // 2
                    _read_slice(sub_skus[:mid])
                    _read_slice(sub_skus[mid:])
                elif ge.status == 400 and len(sub_skus) == 1:
                    poison_by_sku[sub_skus[0]] = f"poison_sku_400:{ge.message}"
                else:
                    raise

        try:
            for ch in chunks:
                _read_slice(ch)
        except Exception as e:
            return {}, {}, f"swiftc_store_read_failed:{e}"

        return items_by_sku, poison_by_sku, None

    # ------------------------------------------------------------------
    # 核心合批执行器 + HTTP 504 未知回执对账幂等引擎 + 超时预算刹车
    # ------------------------------------------------------------------
    def _execute_or_reconcile_task(
        self,
        task_id: str,
        *,
        now_iso: str,
        is_retry_or_recovery: bool,
        deadline_mono: float | None = None,
        metrics_out: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.db.read_conn() as conn:
            t_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?;", (task_id,)).fetchone()
            if not t_row:
                raise LookupError(f"未找到任务 {task_id}")
            task_type = str(t_row["type"])

            if is_retry_or_recovery:
                target_statuses = ("failed", "queued", "in_flight", "running")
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

        cfg = self.db.get_config()
        global_dry_run = bool(cfg["dry_run"]) or self._is_dev_role()
        allowlist = self._load_allowlist_set()

        by_pf: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            if it["write_state"] != "in_flight":
                it["dry_run"] = int(global_dry_run or (it["barcode"] not in allowlist))
            elif self._is_dev_role():
                # dev 模式下绝不触发任何真实写
                it["dry_run"] = 1
                it["write_state"] = "pending"
            by_pf[it["platform"]].append(it)

        if "riverb" in by_pf:
            self._process_riverb_batches(
                task_id,
                task_type,
                by_pf["riverb"],
                now_iso,
                deadline_mono=deadline_mono,
                metrics=metrics_out,
            )
        if "swiftc" in by_pf:
            self._process_swiftc_batches(
                task_id,
                task_type,
                by_pf["swiftc"],
                now_iso,
                deadline_mono=deadline_mono,
                metrics=metrics_out,
            )
        if "cloudx" in by_pf:
            self._process_cloudx_batches(
                task_id,
                task_type,
                by_pf["cloudx"],
                now_iso,
                deadline_mono=deadline_mono,
                metrics=metrics_out,
            )

        with self.db.write_tx() as conn:
            self._recompute_task_summary_conn(conn, task_id, now_iso)
        return self.db.get_task(task_id) or {}

    # --- 1) 云象（cloudx）合批写入与 504 未知回执对账 ---
    def _process_cloudx_batches(
        self,
        task_id: str,
        task_type: str,
        items: list[dict[str, Any]],
        now_iso: str,
        *,
        deadline_mono: float | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            by_store[it["target_code"]].append(it)

        to_write_real: list[dict[str, Any]] = []

        for scode in sorted(by_store.keys()):
            s_items = by_store[scode]
            if deadline_mono is not None and time.monotonic() >= deadline_mono:
                if metrics is not None:
                    metrics["unrun"] = int(metrics.get("unrun", 0)) + 1
                    metrics["budgetHit"] = True
                for x in s_items:
                    self._finalize_item_skipped(x, reason="budget_exceeded_deferred", now_iso=now_iso)
                continue

            inflight_items = [x for x in s_items if x["write_state"] == "in_flight" and not x["dry_run"]]
            if inflight_items:
                applied_ids = self._verify_cloudx_inflight(scode, inflight_items, now_iso)
                for x in inflight_items:
                    if x["item_id"] in applied_ids:
                        self._finalize_item_success(
                            x,
                            target_qty=int(round(float(x["target_qty"]))) if x.get("target_qty") is not None else None,
                            delta=int(x["delta"] or 0),
                            dry_run=False,
                            now_iso=now_iso,
                            note="reconciled_upstream_applied",
                        )
                    else:
                        x["write_state"] = "pending"

            remaining = [x for x in s_items if not (x["status"] == "success" and x["write_state"] == "done")]
            if not remaining:
                continue

            real_candidates: list[dict[str, Any]] = []
            for x in remaining:
                if x["dry_run"] or self._is_dev_role():
                    delta_val = int(x["delta"] or 0)
                    if task_type == "calibration" and x.get("base_qty") is not None and x.get("snapshot_qty") is not None:
                        delta_val = int(round(float(x["base_qty"]) - float(x["snapshot_qty"])))
                    t_qty = int(round(float(x["base_qty"]))) if x.get("base_qty") is not None else None
                    self._finalize_item_success(x, target_qty=t_qty, delta=delta_val, dry_run=True, now_iso=now_iso, note="dry_run")
                else:
                    real_candidates.append(x)

            if not real_candidates:
                continue

            cur_map: dict[str, int] | None = None
            try:
                r = self._call_reread_with_retry(lambda sc=scode: self.gw.cloudx_read_stock(sc), metrics=metrics)
                cur_map = {str(row["sku_id"]).strip(): int(round(float(row["qty"]))) for row in (r.get("items") or []) if row.get("sku_id")}
            except Exception as e:
                if task_type == "calibration":
                    for x in real_candidates:
                        self._finalize_item_failed(x, reason=f"cloudx_read_failed: {e}", write_state="pending", now_iso=now_iso)
                    continue

            for x in real_candidates:
                sku = str(x["sku_id"]).strip()
                if cur_map is not None and sku not in cur_map:
                    self._finalize_item_skipped(x, reason="warehouse_sku_missing", now_iso=now_iso)
                    continue
                pre_q = cur_map[sku] if (cur_map is not None and sku in cur_map) else None
                if task_type == "calibration" and x.get("base_qty") is not None and pre_q is not None:
                    delta_val = int(round(float(x["base_qty"]))) - pre_q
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

        if not to_write_real or self._is_dev_role():
            return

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
                unknown_receipt = ge.status >= 500 or ge.kind == "uncertain_receipt"
                st_flag = "in_flight" if unknown_receipt else "pending"
                for x in chunk:
                    self._finalize_item_failed(x, reason=f"HTTP_{ge.status}:{ge.message}", write_state=st_flag, now_iso=now_iso)

    def _verify_cloudx_inflight(self, store_code: str, inflight_items: list[dict[str, Any]], now_iso: str) -> set[int]:
        applied: set[int] = set()
        tokens = {str(x["intent_token"]) for x in inflight_items if x.get("intent_token")}
        if tokens:
            try:
                now_dt = parse_iso_utc(now_iso)
                start_iso = format_iso_utc(add_seconds(now_dt, -86400))
                end_iso = format_iso_utc(add_seconds(now_dt, 3600))
                f_resp = self.gw.cloudx_poll_flows([store_code], start_iso, end_iso, page=1, page_size=200)
                seen_token_skus: set[tuple[str, str]] = set()
                seen_token_bcs: set[tuple[str, str]] = set()
                for f in f_resp.get("flows") or []:
                    rem = str(f.get("remark") or "")
                    sku = str(f.get("sku_id") or "")
                    bc = str(f.get("barcode") or "")
                    for tk in tokens:
                        if tk and tk in rem:
                            if sku:
                                seen_token_skus.add((tk, sku))
                            if bc:
                                seen_token_bcs.add((tk, bc))
                for x in inflight_items:
                    tk = str(x.get("intent_token") or "")
                    if tk and ((tk, str(x["sku_id"])) in seen_token_skus or (tk, str(x["barcode"])) in seen_token_bcs):
                        applied.add(int(x["item_id"]))
            except Exception:
                pass

        unresolved = [x for x in inflight_items if int(x["item_id"]) not in applied and x.get("target_qty") is not None]
        if unresolved:
            try:
                s_resp = self.gw.cloudx_read_stock(store_code)
                cur_map = {str(r["sku_id"]): int(round(float(r["qty"]))) for r in (s_resp.get("items") or []) if r.get("sku_id")}
                for x in unresolved:
                    sku = str(x["sku_id"])
                    if sku in cur_map and cur_map[sku] == int(round(float(x["target_qty"]))):
                        applied.add(int(x["item_id"]))
            except Exception:
                pass
        return applied

    # --- 2) 百川（riverb）合批重读 + 动态效期/批次过滤 + Decimal 钳制商业舍入 + 合批写（≤500）---
    def _process_riverb_batches(
        self,
        task_id: str,
        task_type: str,
        items: list[dict[str, Any]],
        now_iso: str,
        *,
        deadline_mono: float | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        by_wh: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            by_wh[it["target_code"]].append(it)

        to_write_real: list[dict[str, Any]] = []

        for wh_code in sorted(by_wh.keys()):
            w_items = by_wh[wh_code]
            if deadline_mono is not None and time.monotonic() >= deadline_mono:
                if metrics is not None:
                    metrics["unrun"] = int(metrics.get("unrun", 0)) + 1
                    metrics["budgetHit"] = True
                for x in w_items:
                    self._finalize_item_skipped(x, reason="budget_exceeded_deferred", now_iso=now_iso)
                continue

            inflight_items = [x for x in w_items if x["write_state"] == "in_flight" and not x["dry_run"]]
            if inflight_items:
                applied_ids = self._verify_riverb_inflight(wh_code, inflight_items, now_iso)
                for x in inflight_items:
                    if x["item_id"] in applied_ids:
                        self._finalize_item_success(
                            x,
                            target_qty=int(x["target_qty"]) if x.get("target_qty") is not None else None,
                            delta=int(x["delta"] or 0),
                            dry_run=False,
                            now_iso=now_iso,
                            note="reconciled_upstream_applied",
                        )
                    else:
                        x["write_state"] = "pending"

            remaining = [x for x in w_items if not (x["status"] == "success" and x["write_state"] == "done")]
            if not remaining:
                continue

            # 按仓一次性批量实时重读（带 INC-05 瞬态重试，400/403 零重试安全判败）
            sku_ids = sorted({str(x["sku_id"]).strip() for x in remaining if x.get("sku_id")})
            try:
                read_resp = self._call_reread_with_retry(
                    lambda wh=wh_code, skus=sku_ids: self.gw.riverb_read_stock(wh, skus),
                    metrics=metrics,
                )
                cur_map = {str(r["sku_id"]).strip(): r for r in (read_resp.get("items") or []) if r.get("sku_id")}
            except Exception as e:
                for x in remaining:
                    self._finalize_item_failed(x, reason=f"riverb_reread_failed: {e}", write_state="pending", now_iso=now_iso)
                continue

            for x in remaining:
                sku = str(x["sku_id"]).strip()
                if sku not in cur_map:
                    self._finalize_item_skipped(x, reason="warehouse_sku_missing", now_iso=now_iso)
                    continue

                row_obj = cur_map[sku]
                # INC-03 护栏 1：首先动态检查目标仓该商品当前是否开启批次/效期管理（严禁写死进本地映射表，次日关掉 "0" 立即自动恢复同步！）
                # 且开启效期的商品直接标 skipped(reason='batch_managed_skipped')，绝不提前进入越界/取整统计！
                if is_batch_managed_flag(row_obj.get("is_batch_managed"), row_obj.get("shelf_life_days")):
                    self._finalize_item_skipped(x, reason="batch_managed_skipped", now_iso=now_iso)
                    continue

                reread_dec = to_decimal(row_obj.get("qty", 0))
                if task_type == "calibration" and x.get("base_qty") is not None and x.get("snapshot_qty") is not None:
                    # INC-03 护栏 2：Decimal 精确漂移计算 + 先钳制 [0, 99999] 再 ROUND_HALF_UP 商业取整
                    target_q = compute_drift_target_riverb(x["base_qty"], reread_dec, x["snapshot_qty"])
                else:
                    delta_dec = to_decimal(x.get("delta") or 0)
                    target_q = clamp_and_round_riverb_qty(reread_dec + delta_dec)

                reread_rounded = clamp_and_round_riverb_qty(reread_dec)
                eff_delta = int(target_q - reread_rounded)

                x["pre_qty"] = float(reread_dec)
                x["target_qty"] = int(target_q)
                x["delta"] = eff_delta

                if x["dry_run"] or self._is_dev_role():
                    self._finalize_item_success(x, target_qty=int(target_q), delta=eff_delta, dry_run=True, now_iso=now_iso, note="dry_run")
                elif task_type == "calibration" and Decimal(int(target_q)) == reread_dec:
                    self._finalize_item_skipped(x, reason="already_aligned", target_qty=int(target_q), now_iso=now_iso)
                else:
                    to_write_real.append(x)

        if not to_write_real or self._is_dev_role():
            return

        # INC-03 护栏 3：单批严格 <= 500 行合批调用 riverb_abs_write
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
                unknown_receipt = ge.status >= 500 or ge.kind == "uncertain_receipt"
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
                seen_token_bcs: set[tuple[str, str]] = set()
                for f in f_resp.get("flows") or []:
                    rsn = str(f.get("reason") or "")
                    sku = str(f.get("sku_id") or "")
                    bc = str(f.get("barcode") or "")
                    for tk in tokens:
                        if tk and tk in rsn:
                            if sku:
                                seen_token_skus.add((tk, sku))
                            if bc:
                                seen_token_bcs.add((tk, bc))
                for x in inflight_items:
                    tk = str(x.get("intent_token") or "")
                    if tk and ((tk, str(x["sku_id"])) in seen_token_skus or (tk, str(x["barcode"])) in seen_token_bcs):
                        applied.add(int(x["item_id"]))
            except Exception:
                pass

        unresolved = [x for x in inflight_items if int(x["item_id"]) not in applied and x.get("target_qty") is not None]
        if unresolved:
            try:
                sku_ids = sorted({str(x["sku_id"]) for x in unresolved})
                r_resp = self.gw.riverb_read_stock(wh_code, sku_ids)
                cur_map = {str(r["sku_id"]): clamp_and_round_riverb_qty(r["qty"]) for r in (r_resp.get("items") or []) if r.get("sku_id")}
                for x in unresolved:
                    sku = str(x["sku_id"])
                    if sku in cur_map and cur_map[sku] == int(x["target_qty"]):
                        applied.add(int(x["item_id"]))
            except Exception:
                pass
        return applied

    # --- 3) 捷通（swiftc）安全分片合批读 + 毒丸二分剥离 + 合批写 + 未知回执对账 ---
    def _process_swiftc_batches(
        self,
        task_id: str,
        task_type: str,
        items: list[dict[str, Any]],
        now_iso: str,
        *,
        deadline_mono: float | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            by_store[it["target_code"]].append(it)

        for scode in sorted(by_store.keys()):
            s_items = by_store[scode]
            if deadline_mono is not None and time.monotonic() >= deadline_mono:
                if metrics is not None:
                    metrics["unrun"] = int(metrics.get("unrun", 0)) + 1
                    metrics["budgetHit"] = True
                for x in s_items:
                    self._finalize_item_skipped(x, reason="budget_exceeded_deferred", now_iso=now_iso)
                continue

            inflight_items = [x for x in s_items if x["write_state"] == "in_flight" and not x["dry_run"]]
            if inflight_items:
                applied_ids = self._verify_swiftc_inflight(scode, inflight_items, now_iso, metrics=metrics)
                for x in inflight_items:
                    if x["item_id"] in applied_ids:
                        self._finalize_item_success(
                            x,
                            target_qty=int(x["target_qty"]) if x.get("target_qty") is not None else None,
                            delta=int(x["delta"] or 0),
                            dry_run=False,
                            now_iso=now_iso,
                            note="reconciled_upstream_applied",
                        )
                    else:
                        x["write_state"] = "pending"

            remaining = [x for x in s_items if not (x["status"] == "success" and x["write_state"] == "done")]
            if not remaining:
                continue

            sku_codes = sorted({str(x["sku_id"]).strip() for x in remaining if x.get("sku_id")})
            cur_map, poison_map, store_err = self._safe_swiftc_bulk_read(scode, sku_codes, metrics=metrics)
            if store_err is not None:
                # 整店 503/断连：全部标为 failed，绝不静默伪装 skipped！
                for x in remaining:
                    self._finalize_item_failed(x, reason=store_err, write_state="pending", now_iso=now_iso)
                continue

            store_to_write: list[dict[str, Any]] = []
            for x in remaining:
                sku = str(x["sku_id"]).strip()
                if sku in poison_map:
                    # 仅被隔离出的毒化 SKU 标 failed，同店其余几十个正常商品继续正常写！
                    self._finalize_item_failed(x, reason=poison_map[sku], write_state="pending", now_iso=now_iso)
                    continue
                if sku not in cur_map:
                    self._finalize_item_skipped(x, reason="warehouse_sku_missing", now_iso=now_iso)
                    continue

                item_obj = cur_map[sku]
                reread_cur = int(round(float(to_decimal(item_obj["qty"]))))
                if not x.get("spu_id") and item_obj.get("spu_id"):
                    x["spu_id"] = str(item_obj["spu_id"])

                if task_type == "calibration" and x.get("base_qty") is not None and x.get("snapshot_qty") is not None:
                    target_q = compute_drift_target_riverb(x["base_qty"], reread_cur, x["snapshot_qty"])
                    eff_delta = target_q - reread_cur
                else:
                    eff_delta = int(x["delta"] or 0)
                    target_q = max(0, reread_cur + eff_delta)
                    eff_delta = target_q - reread_cur

                x["pre_qty"] = reread_cur
                x["target_qty"] = int(target_q)
                x["delta"] = eff_delta

                if x["dry_run"] or self._is_dev_role():
                    self._finalize_item_success(x, target_qty=int(target_q), delta=eff_delta, dry_run=True, now_iso=now_iso, note="dry_run")
                elif task_type == "calibration" and eff_delta == 0:
                    self._finalize_item_skipped(x, reason="already_aligned", target_qty=int(target_q), now_iso=now_iso)
                else:
                    store_to_write.append(x)

            if not store_to_write or self._is_dev_role():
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
                    unknown_receipt = ge.status >= 500 or ge.kind == "uncertain_receipt"
                    st_flag = "in_flight" if unknown_receipt else "pending"
                    for x in chunk:
                        self._finalize_item_failed(x, reason=f"HTTP_{ge.status}:{ge.message}", write_state=st_flag, now_iso=now_iso)

    def _verify_swiftc_inflight(
        self,
        store_code: str,
        inflight_items: list[dict[str, Any]],
        now_iso: str,
        *,
        metrics: dict[str, Any] | None = None,
    ) -> set[int]:
        applied: set[int] = set()
        sku_codes = sorted({str(x["sku_id"]).strip() for x in inflight_items if x.get("sku_id")})
        cur_map_raw, _, store_err = self._safe_swiftc_bulk_read(store_code, sku_codes, metrics=metrics)
        cur_map = {k: int(round(float(to_decimal(v["qty"])))) for k, v in cur_map_raw.items()} if store_err is None else {}

        for x in inflight_items:
            sku = str(x["sku_id"]).strip()
            if x.get("target_qty") is not None and sku in cur_map and cur_map[sku] == int(x["target_qty"]):
                applied.add(int(x["item_id"]))

        unresolved = [x for x in inflight_items if int(x["item_id"]) not in applied]
        if unresolved:
            try:
                now_dt = parse_iso_utc(now_iso)
                d_start = add_seconds(now_dt, -86400).strftime("%Y-%m-%d")
                d_end = now_dt.strftime("%Y-%m-%d")
                f_resp = self.gw.swiftc_poll_flows([store_code], d_start, d_end, page=1, page_size=50)
                bot_flows = [
                    f
                    for f in (f_resp.get("flows") or [])
                    if (str(f.get("operator") or "") == "omnisync_bot" or int(f.get("operator_uid") or 0) == 90001)
                    and int(f.get("flow_type") or 0) in SWIFTC_BULK_TYPES
                ]
                with self.db.read_conn() as conn:
                    for x in unresolved:
                        sku = str(x["sku_id"]).strip()
                        exp_delta = int(x["delta"] or 0)
                        for bf in bot_flows:
                            fid = str(bf.get("flow_id") or "")
                            if str(bf.get("sku_id") or "") == sku and int(bf.get("change_num") or 0) == exp_delta:
                                if not self._is_flow_seen(conn, "swiftc", fid):
                                    applied.add(int(x["item_id"]))
                                    break
            except Exception:
                pass
        return applied

    # ------------------------------------------------------------------
    # 明细状态持久化与统计拆解辅助
    # ------------------------------------------------------------------
    def _compute_task_Write_breakdown(self, task_id: str) -> dict[str, int]:
        """INC-03 统计契约：从 task_items 真实状态精确汇总 written / dry / failed / skipped / batchSkipped（互不重计）。"""
        with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT status, dry_run, reason FROM task_items WHERE task_id = ?;",
                (task_id,),
            ).fetchall()
        written = 0
        dry = 0
        failed = 0
        skipped = 0
        batch_skipped = 0
        for r in rows:
            st = r["status"]
            is_dry = bool(r["dry_run"])
            rsn = str(r["reason"] or "")
            if st == "success":
                if is_dry:
                    dry += 1
                else:
                    written += 1
            elif st == "skipped":
                if rsn == "batch_managed_skipped":
                    batch_skipped += 1
                else:
                    skipped += 1
            elif st in ("failed", "in_flight"):
                failed += 1
        return {
            "written": written,
            "dry": dry,
            "failed": failed,
            "skipped": skipped,
            "batchSkipped": batch_skipped,
        }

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
        base_qty: float | int | None = None,
        snapshot_qty: float | int | None = None,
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
            "created_at": now_iso,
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
            "created_at": now_iso,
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
        base_qty: float | int | None,
        snapshot_qty: float | int | None,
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
            "created_at": now_iso,
            "updated_at": now_iso,
        }

    def _insert_task_items_conn(self, conn: sqlite3.Connection, items: list[dict[str, Any]]) -> None:
        conn.executemany(
            """
            INSERT INTO task_items(
                task_id, platform, store_code, warehouse_code, target_code,
                barcode, sku_id, spu_id, delta, pre_qty, target_qty,
                base_qty, snapshot_qty, status, reason, dry_run,
                write_state, intent_token, ledger_recorded, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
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
                    it.get("created_at") or it["updated_at"],
                    it["updated_at"],
                )
                for it in items
            ],
        )

    def _mark_chunk_inflight(self, chunk: list[dict[str, Any]], batch_token: str, now_iso: str) -> None:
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
                self._finalize_item_failed(x, reason="missing_row_result_from_gateway", write_state="pending", now_iso=now_iso)
            elif r.get("ok", False):
                self._finalize_item_success(
                    x,
                    target_qty=int(x["target_qty"]) if x.get("target_qty") is not None else None,
                    delta=int(x["delta"]) if x.get("delta") is not None else None,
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
        fail = sum(1 for r in rows if r["status"] in ("failed", "in_flight", "running"))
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
