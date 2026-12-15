# -*- coding: utf-8 -*-
"""三平台合批读写、毒化分片隔离、百川十进制商业规整与动态效期过滤、重读有界重试、预算刹车与 504 自愈（omnisync/writer.py）。"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import sqlite3
import time
from typing import Any
import uuid

from gateway_sdk import GatewayError

from .clock import format_iso_utc, parse_iso_utc
from .db import Database
from .guards import (
    SWIFTC_MAX_PAGE_SIZE,
    chunk_swiftc_skus,
    clamp_and_round_qty,
    compute_drift_target_decimal,
    is_batch_managed_flag,
    is_reread_transient_error,
    round_delta_int,
    to_decimal_strict,
)
from .mapping import MappingManager
from .poller import build_broadcast_plan
from .topology import TopologyManager, ValidationError

RIVERB_WRITE_BATCH_LIMIT = 500
MAX_REREAD_RETRIES = 2
REASON_BATCH_SKIPPED = "batch_managed_skipped"


def compute_task_status(item_count: int, success_count: int, failed_count: int, skipped_count: int) -> str:
    """根据明细行统计汇总任务头状态（缺映射/无档/效期跳过均计 skipped 不算 failed）。"""
    if item_count == 0 or (success_count == 0 and failed_count == 0 and skipped_count >= 0):
        return "skipped"
    if failed_count == 0 and success_count > 0:
        return "success"
    if failed_count > 0 and success_count > 0:
        return "partial"
    return "failed"


class WriteExecutionService:
    """负责 broadcaster、full_calibration、任务失败重试与异常中断重启自愈。"""

    def __init__(self, db: Database, topology: TopologyManager, mapping: MappingManager) -> None:
        self.db = db
        self.topology = topology
        self.mapping = mapping

    # --- 批量读与有界重试 / 毒化 SKU 二分剥离（INC-02 & INC-05） ---
    def _read_riverb_batch(
        self,
        gw: Any,
        warehouse_code: str,
        sku_ids: list[str],
        *,
        allow_retry: bool = False,
        retry_stats: dict[str, int] | None = None,
    ) -> dict[str, dict[str, Any]]:
        unique_skus = sorted({s for s in sku_ids if s})
        if not unique_skus:
            return {}

        attempt = 0
        while True:
            try:
                resp = gw.riverb_read_stock(warehouse_code, unique_skus)
                if attempt > 0 and retry_stats is not None:
                    retry_stats["rereadRetryOk"] = retry_stats.get("rereadRetryOk", 0) + 1
                out: dict[str, dict[str, Any]] = {}
                for it in resp.get("items") or []:
                    sid = str(it.get("sku_id") or "").strip()
                    if sid:
                        out[sid] = it
                return out
            except GatewayError as err:
                if allow_retry and attempt < MAX_REREAD_RETRIES and is_reread_transient_error(err):
                    attempt += 1
                    if attempt == 1 and retry_stats is not None:
                        retry_stats["rereadRetried"] = retry_stats.get("rereadRetried", 0) + 1
                    continue
                raise

    def _call_swiftc_chunk_with_retry(
        self,
        gw: Any,
        store_code: str,
        chunk: list[str],
        *,
        allow_retry: bool,
        retry_stats: dict[str, int] | None,
    ) -> list[dict[str, Any]]:
        page_size = min(SWIFTC_MAX_PAGE_SIZE, max(len(chunk), 1))
        attempt = 0
        while True:
            try:
                resp = gw.swiftc_bulk_read(store_code, chunk, page_size=page_size)
                if attempt > 0 and retry_stats is not None:
                    retry_stats["rereadRetryOk"] = retry_stats.get("rereadRetryOk", 0) + 1
                return resp.get("items") or []
            except GatewayError as err:
                if allow_retry and attempt < MAX_REREAD_RETRIES and is_reread_transient_error(err):
                    attempt += 1
                    if attempt == 1 and retry_stats is not None:
                        retry_stats["rereadRetried"] = retry_stats.get("rereadRetried", 0) + 1
                    continue
                raise

    def _read_swiftc_resilient(
        self,
        gw: Any,
        store_code: str,
        sku_ids: list[str],
        *,
        allow_retry: bool = False,
        retry_stats: dict[str, int] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str], str | None]:
        """捷通弹性批量读（INC-02 & INC-05）：
        - 严守 <= 40 SKU、<= 900 字符、page_size <= 50；
        - 遇单分片 400 毒化编码时自动二分剥离毒化单品（单品记 per_sku_errors -> failed），保全同店其余正常商品；
        - 遇 5xx/断连/403 门店级故障时返回 store_fatal_error，绝不将死店静默标为 skipped。
        """
        unique_skus = sorted({s for s in sku_ids if s})
        if not unique_skus:
            return {}, {}, None

        stock_map: dict[str, dict[str, Any]] = {}
        per_sku_errors: dict[str, str] = {}
        chunks = chunk_swiftc_skus(unique_skus)

        def _fetch_subchunk(sub: list[str]) -> str | None:
            try:
                items = self._call_swiftc_chunk_with_retry(
                    gw, store_code, sub, allow_retry=allow_retry, retry_stats=retry_stats
                )
                for it in items:
                    sid = str(it.get("sku_id") or "").strip()
                    if sid:
                        stock_map[sid] = it
                return None
            except GatewayError as err:
                msg_low = err.message.lower()
                is_auth_err = (err.status in (401, 403)) or ("请重新登录" in msg_low) or ("forbidden" in msg_low)
                if err.status == 400 and not is_auth_err:
                    if len(sub) == 1:
                        per_sku_errors[sub[0]] = f"HTTP 400: {err.message}"
                        return None
                    mid = len(sub) // 2
                    fatal_l = _fetch_subchunk(sub[:mid])
                    if fatal_l:
                        return fatal_l
                    return _fetch_subchunk(sub[mid:])
                return f"HTTP {err.status}: {err.message}"

        for ch in chunks:
            fatal = _fetch_subchunk(ch)
            if fatal is not None:
                return {}, {}, fatal

        return stock_map, per_sku_errors, None

    def _read_cloudx_store(
        self,
        gw: Any,
        store_code: str,
        *,
        allow_retry: bool = False,
        retry_stats: dict[str, int] | None = None,
    ) -> dict[str, dict[str, Any]]:
        attempt = 0
        while True:
            try:
                resp = gw.cloudx_read_stock(store_code)
                if attempt > 0 and retry_stats is not None:
                    retry_stats["rereadRetryOk"] = retry_stats.get("rereadRetryOk", 0) + 1
                out: dict[str, dict[str, Any]] = {}
                for it in resp.get("items") or []:
                    sid = str(it.get("sku_id") or "").strip()
                    if sid:
                        out[sid] = it
                return out
            except GatewayError as err:
                if allow_retry and attempt < MAX_REREAD_RETRIES and is_reread_transient_error(err):
                    attempt += 1
                    if attempt == 1 and retry_stats is not None:
                        retry_stats["rereadRetried"] = retry_stats.get("rereadRetried", 0) + 1
                    continue
                raise

    # --- 台账与任务头收口辅助 ---
    def _insert_ledger_idempotent(
        self,
        conn: sqlite3.Connection,
        *,
        item_id: int,
        platform: str,
        target_code: str,
        barcode: str,
        delta: int,
        target_qty: int | None,
        dry_run: bool,
        task_id: str,
        now_iso: str,
    ) -> None:
        conn.execute(
            """
            INSERT OR IGNORE INTO write_ledger(
                item_id, platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?);
            """,
            (item_id, platform, target_code, barcode, int(delta), target_qty, 1 if dry_run else 0, task_id, now_iso),
        )

    def _finalize_task_header(self, conn: sqlite3.Connection, task_id: str, now_iso: str) -> dict[str, Any]:
        counts = conn.execute(
            """
            SELECT
                COUNT(*) AS total_cnt,
                SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS succ_cnt,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS fail_cnt,
                SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skip_cnt,
                SUM(CASE WHEN status IN ('pending', 'running') THEN 1 ELSE 0 END) AS inflight_cnt
            FROM task_items WHERE task_id = ?;
            """,
            (task_id,),
        ).fetchone()
        total_cnt = int(counts["total_cnt"] or 0)
        succ_cnt = int(counts["succ_cnt"] or 0)
        fail_cnt = int(counts["fail_cnt"] or 0)
        skip_cnt = int(counts["skip_cnt"] or 0)
        inflight_cnt = int(counts["inflight_cnt"] or 0)

        if inflight_cnt > 0:
            status = "running"
            msg = f"in_flight={inflight_cnt}"
        else:
            status = compute_task_status(total_cnt, succ_cnt, fail_cnt, skip_cnt)
            msg = f"success={succ_cnt}, failed={fail_cnt}, skipped={skip_cnt}"

        conn.execute(
            """
            UPDATE tasks
            SET status = ?, item_count = ?, success_count = ?, failed_count = ?, skipped_count = ?,
                message = ?, updated_at = ?
            WHERE task_id = ?;
            """,
            (status, total_cnt, succ_cnt, fail_cnt, skip_cnt, msg, now_iso, task_id),
        )
        if status != "running":
            conn.execute("DELETE FROM queued_events WHERE task_id = ?;", (task_id,))

        t_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?;", (task_id,)).fetchone()
        return self._task_row_to_dict(t_row)

    def _aggregate_mutually_exclusive_stats(self, task_ids: list[str]) -> dict[str, int]:
        """按 INC-03 统计契约精确计算互不重计的五项明细计数：written / dry / failed / skipped / batchSkipped。"""
        if not task_ids:
            return {"written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}
        placeholders = ",".join("?" for _ in task_ids)
        with self.db.read_conn() as conn:
            row = conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN status = 'success' AND dry_run = 0 THEN 1 ELSE 0 END) AS written_cnt,
                    SUM(CASE WHEN status = 'success' AND dry_run = 1 THEN 1 ELSE 0 END) AS dry_cnt,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_cnt,
                    SUM(CASE WHEN status = 'skipped' AND reason = ? THEN 1 ELSE 0 END) AS batch_skip_cnt,
                    SUM(CASE WHEN status = 'skipped' AND reason != ? THEN 1 ELSE 0 END) AS other_skip_cnt
                FROM task_items
                WHERE task_id IN ({placeholders});
                """,
                [REASON_BATCH_SKIPPED, REASON_BATCH_SKIPPED, *task_ids],
            ).fetchone()
        return {
            "written": int(row["written_cnt"] or 0),
            "dry": int(row["dry_cnt"] or 0),
            "failed": int(row["failed_cnt"] or 0),
            "skipped": int(row["other_skip_cnt"] or 0),
            "batchSkipped": int(row["batch_skip_cnt"] or 0),
        }

    @staticmethod
    def _task_row_to_dict(row: Any) -> dict[str, Any]:
        return {
            "task_id": str(row["task_id"]),
            "type": str(row["type"]),
            "trigger": str(row["trigger"]),
            "platform": str(row["platform"]),
            "barcode": row["barcode"] if row["barcode"] else None,
            "status": str(row["status"]),
            "item_count": int(row["item_count"]),
            "success_count": int(row["success_count"]),
            "failed_count": int(row["failed_count"]),
            "skipped_count": int(row["skipped_count"]),
            "dry_run": bool(row["dry_run"]),
            "message": str(row["message"] or ""),
            "created_at": str(row["created_at"]),
        }

    # --- 未知写回执（HTTP 504 / 超时 / 崩溃在途）上游幂等对账 ---
    def _reconcile_unknown_intents(
        self,
        gw: Any,
        intents: list[dict[str, Any]],
        now_dt: datetime,
    ) -> tuple[set[int], set[int]]:
        if not intents:
            return set(), set()

        now_iso = format_iso_utc(now_dt)
        applied_ids: set[int] = set()
        error_ids: set[int] = set()

        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for it in intents:
            grouped.setdefault((str(it["platform"]), str(it["target_code"])), []).append(it)

        for (plat, t_code), group in grouped.items():
            real_now = datetime.now(now_dt.tzinfo)
            min_created = min(parse_iso_utc(str(g["created_at"])) for g in group)
            start_dt = min(min_created, now_dt, real_now) - timedelta(days=2)
            end_dt = max(min_created, now_dt, real_now) + timedelta(days=2)

            try:
                flow_hits: set[int] = set()
                stock_map: dict[str, dict[str, Any]] = {}

                if plat == "cloudx":
                    f_resp = gw.cloudx_poll_flows(
                        [t_code], format_iso_utc(start_dt), format_iso_utc(end_dt), page=1, page_size=100
                    )
                    flows = f_resp.get("flows") or []
                    stock_map = self._read_cloudx_store(gw, t_code)
                    for g in group:
                        iid = int(g["item_id"])
                        tag = str(g["reason_tag"])
                        for fl in flows:
                            if str(fl.get("sku_id") or "") == str(g["sku_id"]) or str(fl.get("barcode") or "") == str(g["barcode"]):
                                remark = str(fl.get("remark") or "")
                                if tag and tag in remark:
                                    flow_hits.add(iid)
                                    break

                elif plat == "riverb":
                    f_resp = gw.riverb_poll_flows(
                        t_code, format_iso_utc(start_dt), format_iso_utc(end_dt), page=1, page_size=100
                    )
                    flows = f_resp.get("flows") or []
                    sku_ids = [str(g["sku_id"]) for g in group]
                    stock_map = self._read_riverb_batch(gw, t_code, sku_ids)
                    for g in group:
                        iid = int(g["item_id"])
                        tag = str(g["reason_tag"])
                        for fl in flows:
                            if str(fl.get("sku_id") or "") == str(g["sku_id"]) or str(fl.get("barcode") or "") == str(g["barcode"]):
                                reason = str(fl.get("reason") or "")
                                if tag and tag in reason:
                                    flow_hits.add(iid)
                                    break

                elif plat == "swiftc":
                    f_resp = gw.swiftc_poll_flows(
                        [t_code], start_dt.strftime("%Y-%m-%d"), end_dt.strftime("%Y-%m-%d"), page=1, page_size=100
                    )
                    flows = f_resp.get("flows") or []
                    sku_ids = [str(g["sku_id"]) for g in group]
                    s_map, _, fatal_err = self._read_swiftc_resilient(gw, t_code, sku_ids)
                    if fatal_err is not None:
                        raise GatewayError(503, fatal_err, kind="transient")
                    stock_map = s_map
                    with self.db.read_conn() as rconn:
                        seen_fids = {
                            str(r["flow_id"])
                            for r in rconn.execute("SELECT flow_id FROM flow_seen WHERE platform = 'swiftc';").fetchall()
                        }
                    used_fids: set[str] = set()
                    for g in group:
                        iid = int(g["item_id"])
                        for fl in flows:
                            fid = str(fl.get("flow_id") or "")
                            if not fid or fid in seen_fids or fid in used_fids:
                                continue
                            if str(fl.get("sku_id") or "") != str(g["sku_id"]) and str(fl.get("barcode") or "") != str(g["barcode"]):
                                continue
                            f_op = str(fl.get("operator") or "")
                            f_uid = int(fl.get("operator_uid") or 0)
                            if f_op == "omnisync_bot" or f_uid == 90001:
                                if int(fl.get("change_num") or 0) == int(g["delta"]):
                                    flow_hits.add(iid)
                                    used_fids.add(fid)
                                    break

                with self.db.write_tx() as conn:
                    for g in group:
                        iid = int(g["item_id"])
                        is_applied = iid in flow_hits
                        if not is_applied and g["expected_qty"] is not None:
                            s_row = stock_map.get(str(g["sku_id"]))
                            if s_row is not None:
                                cur_dec = to_decimal_strict(s_row.get("qty", 0))
                                exp_dec = Decimal(int(g["expected_qty"]))
                                if g["pre_qty"] is not None and cur_dec == exp_dec:
                                    is_applied = True

                        if is_applied:
                            applied_ids.add(iid)
                            conn.execute(
                                "UPDATE write_intents SET state = 'applied', error = '', updated_at = ? WHERE item_id = ?;",
                                (now_iso, iid),
                            )
                            conn.execute(
                                "UPDATE task_items SET status = 'success', target_qty = COALESCE(?, target_qty), "
                                "reason = 'reconciled_upstream_applied', updated_at = ? WHERE item_id = ?;",
                                (g["expected_qty"], now_iso, iid),
                            )
                            self._insert_ledger_idempotent(
                                conn,
                                item_id=iid,
                                platform=plat,
                                target_code=t_code,
                                barcode=str(g["barcode"]),
                                delta=int(g["delta"]),
                                target_qty=int(g["expected_qty"]) if g["expected_qty"] is not None else None,
                                dry_run=False,
                                task_id=str(g["task_id"]),
                                now_iso=now_iso,
                            )
                        else:
                            conn.execute(
                                "UPDATE write_intents SET state = 'not_applied', updated_at = ? WHERE item_id = ?;",
                                (now_iso, iid),
                            )

            except GatewayError as err:
                with self.db.write_tx() as conn:
                    for g in group:
                        iid = int(g["item_id"])
                        error_ids.add(iid)
                        conn.execute(
                            "UPDATE write_intents SET state = 'unknown', error = ?, updated_at = ? WHERE item_id = ?;",
                            (f"reconcile_failed: {err.message}", now_iso, iid),
                        )
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                            (f"reconcile_read_failed: HTTP {err.status} {err.message}", now_iso, iid),
                        )

        return applied_ids, error_ids

    # --- 核心按仓/店合批执行器 ---
    def _execute_items_batch(
        self,
        gw: Any,
        items: list[dict[str, Any]],
        task_types: dict[str, str],
        now_dt: datetime,
        *,
        force_dry_run: bool = False,
        allow_reread_retry: bool = False,
        retry_stats: dict[str, int] | None = None,
        budget_sec: float | None = None,
        started_mono: float | None = None,
    ) -> tuple[bool, int]:
        """返回 (budget_hit, unrun_target_count)。"""
        if not items:
            return False, 0
        now_iso = format_iso_utc(now_dt)
        t0 = started_mono if started_mono is not None else time.monotonic()

        by_target: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for it in items:
            if it["status"] in ("success", "skipped"):
                continue
            by_target.setdefault((str(it["platform"]), str(it["target_code"])), []).append(it)

        sorted_targets = sorted(by_target.items())
        budget_hit = False
        unrun_targets = 0

        for idx, ((plat, t_code), group) in enumerate(sorted_targets):
            if budget_sec is not None and (time.monotonic() - t0) >= float(budget_sec):
                budget_hit = True
                remaining_groups = sorted_targets[idx:]
                unrun_targets = len(remaining_groups)
                with self.db.write_tx() as conn:
                    for _, rem_group in remaining_groups:
                        for rem_it in rem_group:
                            conn.execute(
                                "UPDATE task_items SET status = 'skipped', reason = 'deferred_budget_hit', updated_at = ? WHERE item_id = ?;",
                                (now_iso, int(rem_it["item_id"])),
                            )
                break

            if plat == "riverb":
                self._exec_riverb_target(
                    gw, t_code, group, task_types, now_iso,
                    force_dry_run=force_dry_run,
                    allow_reread_retry=allow_reread_retry,
                    retry_stats=retry_stats,
                )
            elif plat == "swiftc":
                self._exec_swiftc_target(
                    gw, t_code, group, task_types, now_iso,
                    force_dry_run=force_dry_run,
                    allow_reread_retry=allow_reread_retry,
                    retry_stats=retry_stats,
                )
            elif plat == "cloudx":
                self._exec_cloudx_target(
                    gw, t_code, group, task_types, now_iso,
                    force_dry_run=force_dry_run,
                    allow_reread_retry=allow_reread_retry,
                    retry_stats=retry_stats,
                )

        return budget_hit, unrun_targets

    def _exec_riverb_target(
        self,
        gw: Any,
        wh_code: str,
        group: list[dict[str, Any]],
        task_types: dict[str, str],
        now_iso: str,
        *,
        force_dry_run: bool,
        allow_reread_retry: bool,
        retry_stats: dict[str, int] | None,
    ) -> None:
        sku_ids = [str(it["sku_id"]) for it in group if it["sku_id"]]
        try:
            stock_map = self._read_riverb_batch(
                gw, wh_code, sku_ids, allow_retry=allow_reread_retry, retry_stats=retry_stats
            )
        except GatewayError as err:
            with self.db.write_tx() as conn:
                for it in group:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                        (f"riverb_read_failed: HTTP {err.status} {err.message}", now_iso, int(it["item_id"])),
                    )
            return

        real_candidates: list[dict[str, Any]] = []
        with self.db.write_tx() as conn:
            for it in group:
                iid = int(it["item_id"])
                sid = str(it["sku_id"])
                t_type = task_types.get(str(it["task_id"]), "broadcast")
                s_row = stock_map.get(sid)

                if s_row is None:
                    if t_type == "calibration" and it.get("snapshot_qty") is not None:
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', reason = 'reread_missing_sku', updated_at = ? WHERE item_id = ?;",
                            (now_iso, iid),
                        )
                    else:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', reason = 'warehouse_missing_sku', updated_at = ? WHERE item_id = ?;",
                            (now_iso, iid),
                        )
                    continue

                # INC-03 铁律 1：每次按仓实时动态识别批次/效期标记，优先于数量钳制/取整，绝不写死进本地映射表
                if is_batch_managed_flag(s_row.get("is_batch_managed")):
                    conn.execute(
                        "UPDATE task_items SET status = 'skipped', reason = ?, updated_at = ? WHERE item_id = ?;",
                        (REASON_BATCH_SKIPPED, now_iso, iid),
                    )
                    continue

                # INC-03 铁律 2：十进制精确计算 + 先钳制 [0, 99999] 再商业四舍五入 ROUND_HALF_UP
                raw_cur = s_row.get("qty", 0)
                try:
                    cur_dec = to_decimal_strict(raw_cur)
                    if t_type == "calibration" and it.get("base_qty") is not None and it.get("snapshot_qty") is not None:
                        raw_target_dec = compute_drift_target_decimal(it["base_qty"], cur_dec, it["snapshot_qty"])
                    else:
                        raw_target_dec = cur_dec + to_decimal_strict(it["delta"])
                    target_qty = clamp_and_round_qty(raw_target_dec, min_qty=0, max_qty=99999)
                    eff_delta = round_delta_int(target_qty, cur_dec)
                except ValueError as verr:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                        (f"invalid_qty: {verr}", now_iso, iid),
                    )
                    continue

                eff_dry = bool(it["dry_run"] or force_dry_run)
                if eff_dry:
                    conn.execute(
                        "UPDATE task_items SET status = 'success', delta = ?, target_qty = ?, dry_run = 1, reason = 'dry_run', updated_at = ? WHERE item_id = ?;",
                        (eff_delta, target_qty, now_iso, iid),
                    )
                    self._insert_ledger_idempotent(
                        conn,
                        item_id=iid,
                        platform="riverb",
                        target_code=wh_code,
                        barcode=str(it["barcode"]),
                        delta=eff_delta,
                        target_qty=target_qty,
                        dry_run=True,
                        task_id=str(it["task_id"]),
                        now_iso=now_iso,
                    )
                else:
                    real_candidates.append(
                        {
                            **it,
                            "pre_qty": float(cur_dec),
                            "expected_qty": target_qty,
                            "eff_delta": eff_delta,
                        }
                    )

        for i in range(0, len(real_candidates), RIVERB_WRITE_BATCH_LIMIT):
            chunk = real_candidates[i : i + RIVERB_WRITE_BATCH_LIMIT]
            batch_tag = f"OMNISYNC:{uuid.uuid4().hex[:10]}"
            with self.db.write_tx() as conn:
                for c in chunk:
                    iid = int(c["item_id"])
                    intent_id = f"INT-{iid}-{uuid.uuid4().hex[:8]}"
                    conn.execute(
                        """
                        INSERT INTO write_intents(
                            intent_id, task_id, item_id, platform, target_code, store_code, warehouse_code,
                            barcode, sku_id, spu_id, write_mode, delta, pre_qty, expected_qty, reason_tag,
                            state, error, created_at, updated_at
                        ) VALUES (?, ?, ?, 'riverb', ?, ?, ?, ?, ?, NULL, 'abs', ?, ?, ?, ?, 'in_flight', '', ?, ?)
                        ON CONFLICT(item_id) DO UPDATE SET
                            intent_id = excluded.intent_id,
                            delta = excluded.delta,
                            pre_qty = excluded.pre_qty,
                            expected_qty = excluded.expected_qty,
                            reason_tag = excluded.reason_tag,
                            state = 'in_flight',
                            error = '',
                            created_at = excluded.created_at,
                            updated_at = excluded.updated_at;
                        """,
                        (
                            intent_id,
                            str(c["task_id"]),
                            iid,
                            wh_code,
                            str(c["store_code"]),
                            wh_code,
                            str(c["barcode"]),
                            str(c["sku_id"]),
                            int(c["eff_delta"]),
                            float(c["pre_qty"]),
                            int(c["expected_qty"]),
                            batch_tag,
                            now_iso,
                            now_iso,
                        ),
                    )
                    conn.execute(
                        "UPDATE task_items SET status = 'running', delta = ?, target_qty = ?, updated_at = ? WHERE item_id = ?;",
                        (int(c["eff_delta"]), int(c["expected_qty"]), now_iso, iid),
                    )

            payload_rows = [
                {
                    "warehouse_code": wh_code,
                    "sku_id": str(c["sku_id"]),
                    "barcode": str(c["barcode"]),
                    "target_qty": int(c["expected_qty"]),
                }
                for c in chunk
            ]
            try:
                resp = gw.riverb_abs_write(payload_rows, reason=batch_tag, operator="omnisync_bot")
                rr_list = resp.get("row_results") or []
                rr_by_sku = {str(r.get("sku_id") or ""): r for r in rr_list if r.get("sku_id")}
                rr_by_bc = {str(r.get("barcode") or ""): r for r in rr_list if r.get("barcode")}

                with self.db.write_tx() as conn:
                    for c in chunk:
                        iid = int(c["item_id"])
                        rr = rr_by_sku.get(str(c["sku_id"])) or rr_by_bc.get(str(c["barcode"]))
                        if rr is not None and bool(rr.get("ok")):
                            conn.execute(
                                "UPDATE write_intents SET state = 'applied', error = '', updated_at = ? WHERE item_id = ?;",
                                (now_iso, iid),
                            )
                            conn.execute(
                                "UPDATE task_items SET status = 'success', reason = '', updated_at = ? WHERE item_id = ?;",
                                (now_iso, iid),
                            )
                            self._insert_ledger_idempotent(
                                conn,
                                item_id=iid,
                                platform="riverb",
                                target_code=wh_code,
                                barcode=str(c["barcode"]),
                                delta=int(c["eff_delta"]),
                                target_qty=int(c["expected_qty"]),
                                dry_run=False,
                                task_id=str(c["task_id"]),
                                now_iso=now_iso,
                            )
                        else:
                            err_msg = str((rr or {}).get("error") or "riverb_row_write_failed")
                            conn.execute(
                                "UPDATE write_intents SET state = 'not_applied', error = ?, updated_at = ? WHERE item_id = ?;",
                                (err_msg, now_iso, iid),
                            )
                            conn.execute(
                                "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                                (err_msg, now_iso, iid),
                            )
            except GatewayError as err:
                is_unknown = (err.status >= 500) or (err.kind in ("transient", "uncertain_receipt"))
                intent_state = "unknown" if is_unknown else "not_applied"
                err_text = f"HTTP {err.status}: {err.message}"
                with self.db.write_tx() as conn:
                    for c in chunk:
                        iid = int(c["item_id"])
                        conn.execute(
                            "UPDATE write_intents SET state = ?, error = ?, updated_at = ? WHERE item_id = ?;",
                            (intent_state, err_text, now_iso, iid),
                        )
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                            (err_text, now_iso, iid),
                        )

    def _exec_swiftc_target(
        self,
        gw: Any,
        st_code: str,
        group: list[dict[str, Any]],
        task_types: dict[str, str],
        now_iso: str,
        *,
        force_dry_run: bool,
        allow_reread_retry: bool,
        retry_stats: dict[str, int] | None,
    ) -> None:
        sku_ids = [str(it["sku_id"]) for it in group if it["sku_id"]]
        stock_map, per_sku_errors, store_fatal = self._read_swiftc_resilient(
            gw, st_code, sku_ids, allow_retry=allow_reread_retry, retry_stats=retry_stats
        )
        if store_fatal is not None:
            # 死店/断连/鉴权失效一律标 failed，严禁误标 skipped！
            with self.db.write_tx() as conn:
                for it in group:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                        (f"swiftc_read_failed: {store_fatal}", now_iso, int(it["item_id"])),
                    )
            return

        real_candidates: list[dict[str, Any]] = []
        with self.db.write_tx() as conn:
            for it in group:
                iid = int(it["item_id"])
                sid = str(it["sku_id"])
                t_type = task_types.get(str(it["task_id"]), "broadcast")

                if sid in per_sku_errors:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                        (f"poison_sku: {per_sku_errors[sid]}", now_iso, iid),
                    )
                    continue

                s_row = stock_map.get(sid)
                if s_row is None:
                    if t_type == "calibration" and it.get("snapshot_qty") is not None:
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', reason = 'reread_missing_sku', updated_at = ? WHERE item_id = ?;",
                            (now_iso, iid),
                        )
                    else:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', reason = 'store_missing_sku', updated_at = ? WHERE item_id = ?;",
                            (now_iso, iid),
                        )
                    continue

                try:
                    cur_dec = to_decimal_strict(s_row.get("qty", 0))
                    spu_id = str(s_row.get("spu_id") or it.get("spu_id") or "")
                    if t_type == "calibration" and it.get("base_qty") is not None and it.get("snapshot_qty") is not None:
                        raw_target_dec = compute_drift_target_decimal(it["base_qty"], cur_dec, it["snapshot_qty"])
                    else:
                        raw_target_dec = cur_dec + to_decimal_strict(it["delta"])
                    target_qty = clamp_and_round_qty(raw_target_dec, min_qty=0, max_qty=9999999)
                    eff_delta = round_delta_int(target_qty, cur_dec)
                except ValueError as verr:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                        (f"invalid_qty: {verr}", now_iso, iid),
                    )
                    continue

                eff_dry = bool(it["dry_run"] or force_dry_run)
                if eff_dry:
                    conn.execute(
                        "UPDATE task_items SET status = 'success', delta = ?, target_qty = ?, spu_id = ?, dry_run = 1, reason = 'dry_run', updated_at = ? WHERE item_id = ?;",
                        (eff_delta, target_qty, spu_id or None, now_iso, iid),
                    )
                    self._insert_ledger_idempotent(
                        conn,
                        item_id=iid,
                        platform="swiftc",
                        target_code=st_code,
                        barcode=str(it["barcode"]),
                        delta=eff_delta,
                        target_qty=target_qty,
                        dry_run=True,
                        task_id=str(it["task_id"]),
                        now_iso=now_iso,
                    )
                else:
                    real_candidates.append(
                        {
                            **it,
                            "spu_id": spu_id,
                            "pre_qty": float(cur_dec),
                            "expected_qty": target_qty,
                            "eff_delta": eff_delta,
                        }
                    )

        if not real_candidates:
            return

        batch_tag = f"OMNISYNC:{uuid.uuid4().hex[:10]}"
        with self.db.write_tx() as conn:
            for c in real_candidates:
                iid = int(c["item_id"])
                intent_id = f"INT-{iid}-{uuid.uuid4().hex[:8]}"
                conn.execute(
                    """
                    INSERT INTO write_intents(
                        intent_id, task_id, item_id, platform, target_code, store_code, warehouse_code,
                        barcode, sku_id, spu_id, write_mode, delta, pre_qty, expected_qty, reason_tag,
                        state, error, created_at, updated_at
                    ) VALUES (?, ?, ?, 'swiftc', ?, ?, NULL, ?, ?, ?, 'abs', ?, ?, ?, ?, 'in_flight', '', ?, ?)
                    ON CONFLICT(item_id) DO UPDATE SET
                        intent_id = excluded.intent_id,
                        spu_id = excluded.spu_id,
                        delta = excluded.delta,
                        pre_qty = excluded.pre_qty,
                        expected_qty = excluded.expected_qty,
                        reason_tag = excluded.reason_tag,
                        state = 'in_flight',
                        error = '',
                        created_at = excluded.created_at,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        intent_id,
                        str(c["task_id"]),
                        iid,
                        st_code,
                        st_code,
                        str(c["barcode"]),
                        str(c["sku_id"]),
                        c["spu_id"] or None,
                        int(c["eff_delta"]),
                        float(c["pre_qty"]),
                        int(c["expected_qty"]),
                        batch_tag,
                        now_iso,
                        now_iso,
                    ),
                )
                conn.execute(
                    "UPDATE task_items SET status = 'running', delta = ?, target_qty = ?, spu_id = ?, updated_at = ? WHERE item_id = ?;",
                    (int(c["eff_delta"]), int(c["expected_qty"]), c["spu_id"] or None, now_iso, iid),
                )

        payload_rows = [
            {
                "store_code": st_code,
                "sku_id": str(c["sku_id"]),
                "spu_id": str(c["spu_id"] or ""),
                "barcode": str(c["barcode"]),
                "target_qty": int(c["expected_qty"]),
            }
            for c in real_candidates
        ]
        try:
            resp = gw.swiftc_abs_write(payload_rows, operator="omnisync_bot", operator_uid=90001)
            rr_list = resp.get("row_results") or []
            rr_by_sku = {str(r.get("sku_id") or ""): r for r in rr_list if r.get("sku_id")}
            rr_by_bc = {str(r.get("barcode") or ""): r for r in rr_list if r.get("barcode")}

            with self.db.write_tx() as conn:
                for c in real_candidates:
                    iid = int(c["item_id"])
                    rr = rr_by_sku.get(str(c["sku_id"])) or rr_by_bc.get(str(c["barcode"]))
                    if rr is not None and bool(rr.get("ok")):
                        conn.execute(
                            "UPDATE write_intents SET state = 'applied', error = '', updated_at = ? WHERE item_id = ?;",
                            (now_iso, iid),
                        )
                        conn.execute(
                            "UPDATE task_items SET status = 'success', reason = '', updated_at = ? WHERE item_id = ?;",
                            (now_iso, iid),
                        )
                        self._insert_ledger_idempotent(
                            conn,
                            item_id=iid,
                            platform="swiftc",
                            target_code=st_code,
                            barcode=str(c["barcode"]),
                            delta=int(c["eff_delta"]),
                            target_qty=int(c["expected_qty"]),
                            dry_run=False,
                            task_id=str(c["task_id"]),
                            now_iso=now_iso,
                        )
                    else:
                        err_msg = str((rr or {}).get("error") or "swiftc_row_write_failed")
                        conn.execute(
                            "UPDATE write_intents SET state = 'not_applied', error = ?, updated_at = ? WHERE item_id = ?;",
                            (err_msg, now_iso, iid),
                        )
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                            (err_msg, now_iso, iid),
                        )
        except GatewayError as err:
            is_unknown = (err.status >= 500) or (err.kind in ("transient", "uncertain_receipt"))
            intent_state = "unknown" if is_unknown else "not_applied"
            err_text = f"HTTP {err.status}: {err.message}"
            with self.db.write_tx() as conn:
                for c in real_candidates:
                    iid = int(c["item_id"])
                    conn.execute(
                        "UPDATE write_intents SET state = ?, error = ?, updated_at = ? WHERE item_id = ?;",
                        (intent_state, err_text, now_iso, iid),
                    )
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                        (err_text, now_iso, iid),
                    )

    def _exec_cloudx_target(
        self,
        gw: Any,
        st_code: str,
        group: list[dict[str, Any]],
        task_types: dict[str, str],
        now_iso: str,
        *,
        force_dry_run: bool,
        allow_reread_retry: bool,
        retry_stats: dict[str, int] | None,
    ) -> None:
        has_calibration = any(task_types.get(str(it["task_id"])) == "calibration" for it in group)
        stock_map: dict[str, dict[str, Any]] | None = None
        try:
            stock_map = self._read_cloudx_store(
                gw, st_code, allow_retry=(allow_reread_retry and has_calibration), retry_stats=retry_stats
            )
        except GatewayError as err:
            if has_calibration:
                with self.db.write_tx() as conn:
                    for it in group:
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                            (f"cloudx_read_failed: HTTP {err.status} {err.message}", now_iso, int(it["item_id"])),
                        )
                return
            stock_map = None

        real_candidates: list[dict[str, Any]] = []
        with self.db.write_tx() as conn:
            for it in group:
                iid = int(it["item_id"])
                sid = str(it["sku_id"])
                t_type = task_types.get(str(it["task_id"]), "broadcast")
                s_row = stock_map.get(sid) if stock_map is not None else None

                if t_type == "calibration":
                    if s_row is None:
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', reason = 'store_missing_sku', updated_at = ? WHERE item_id = ?;",
                            (now_iso, iid),
                        )
                        continue
                    cur_qty = clamp_and_round_qty(s_row.get("qty", 0), min_qty=-9999999, max_qty=9999999)
                    base_qty = clamp_and_round_qty(it["base_qty"], min_qty=0, max_qty=9999999)
                    snap_qty = (
                        clamp_and_round_qty(it["snapshot_qty"], min_qty=-9999999, max_qty=9999999)
                        if it.get("snapshot_qty") is not None
                        else cur_qty
                    )
                    eff_delta = base_qty - snap_qty
                    exp_qty: int | None = cur_qty + eff_delta
                    pre_qty: float | None = float(cur_qty)
                    if it.get("snapshot_qty") is None:
                        conn.execute(
                            "UPDATE task_items SET snapshot_qty = ? WHERE item_id = ?;",
                            (float(snap_qty), iid),
                        )
                else:
                    eff_delta = int(it["delta"])
                    if s_row is not None:
                        pre_q = clamp_and_round_qty(s_row.get("qty", 0), min_qty=-9999999, max_qty=9999999)
                        pre_qty = float(pre_q)
                        exp_qty = pre_q + eff_delta
                    else:
                        pre_qty = None
                        exp_qty = None

                eff_dry = bool(it["dry_run"] or force_dry_run)
                if eff_dry:
                    conn.execute(
                        "UPDATE task_items SET status = 'success', delta = ?, target_qty = ?, dry_run = 1, reason = 'dry_run', updated_at = ? WHERE item_id = ?;",
                        (eff_delta, exp_qty, now_iso, iid),
                    )
                    self._insert_ledger_idempotent(
                        conn,
                        item_id=iid,
                        platform="cloudx",
                        target_code=st_code,
                        barcode=str(it["barcode"]),
                        delta=eff_delta,
                        target_qty=exp_qty,
                        dry_run=True,
                        task_id=str(it["task_id"]),
                        now_iso=now_iso,
                    )
                elif eff_delta == 0:
                    conn.execute(
                        "UPDATE task_items SET status = 'skipped', delta = 0, target_qty = ?, reason = 'already_aligned', updated_at = ? WHERE item_id = ?;",
                        (exp_qty, now_iso, iid),
                    )
                else:
                    real_candidates.append(
                        {
                            **it,
                            "pre_qty": pre_qty,
                            "expected_qty": exp_qty,
                            "eff_delta": eff_delta,
                        }
                    )

        if not real_candidates:
            return

        batch_tag = f"OMNISYNC:{uuid.uuid4().hex[:10]}"
        with self.db.write_tx() as conn:
            for c in real_candidates:
                iid = int(c["item_id"])
                intent_id = f"INT-{iid}-{uuid.uuid4().hex[:8]}"
                conn.execute(
                    """
                    INSERT INTO write_intents(
                        intent_id, task_id, item_id, platform, target_code, store_code, warehouse_code,
                        barcode, sku_id, spu_id, write_mode, delta, pre_qty, expected_qty, reason_tag,
                        state, error, created_at, updated_at
                    ) VALUES (?, ?, ?, 'cloudx', ?, ?, NULL, ?, ?, NULL, 'delta', ?, ?, ?, ?, 'in_flight', '', ?, ?)
                    ON CONFLICT(item_id) DO UPDATE SET
                        intent_id = excluded.intent_id,
                        delta = excluded.delta,
                        pre_qty = excluded.pre_qty,
                        expected_qty = excluded.expected_qty,
                        reason_tag = excluded.reason_tag,
                        state = 'in_flight',
                        error = '',
                        created_at = excluded.created_at,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        intent_id,
                        str(c["task_id"]),
                        iid,
                        st_code,
                        st_code,
                        str(c["barcode"]),
                        str(c["sku_id"]),
                        int(c["eff_delta"]),
                        c["pre_qty"],
                        c["expected_qty"],
                        batch_tag,
                        now_iso,
                        now_iso,
                    ),
                )
                conn.execute(
                    "UPDATE task_items SET status = 'running', delta = ?, target_qty = ?, updated_at = ? WHERE item_id = ?;",
                    (int(c["eff_delta"]), c["expected_qty"], now_iso, iid),
                )

        payload_rows = [
            {
                "store_code": st_code,
                "sku_id": str(c["sku_id"]),
                "barcode": str(c["barcode"]),
                "delta": int(c["eff_delta"]),
            }
            for c in real_candidates
        ]
        try:
            resp = gw.cloudx_delta_write(payload_rows, reason=batch_tag)
            rr_list = resp.get("row_results") or []
            rr_by_sku = {str(r.get("sku_id") or ""): r for r in rr_list if r.get("sku_id")}
            rr_by_bc = {str(r.get("barcode") or ""): r for r in rr_list if r.get("barcode")}

            with self.db.write_tx() as conn:
                for c in real_candidates:
                    iid = int(c["item_id"])
                    sid = str(c["sku_id"])
                    rr = rr_by_sku.get(sid) or rr_by_bc.get(str(c["barcode"]))
                    if rr is not None and bool(rr.get("ok")):
                        conn.execute(
                            "UPDATE write_intents SET state = 'applied', error = '', updated_at = ? WHERE item_id = ?;",
                            (now_iso, iid),
                        )
                        conn.execute(
                            "UPDATE task_items SET status = 'success', reason = '', updated_at = ? WHERE item_id = ?;",
                            (now_iso, iid),
                        )
                        self._insert_ledger_idempotent(
                            conn,
                            item_id=iid,
                            platform="cloudx",
                            target_code=st_code,
                            barcode=str(c["barcode"]),
                            delta=int(c["eff_delta"]),
                            target_qty=c["expected_qty"],
                            dry_run=False,
                            task_id=str(c["task_id"]),
                            now_iso=now_iso,
                        )
                    elif rr is None and stock_map is not None and sid not in stock_map:
                        conn.execute(
                            "UPDATE write_intents SET state = 'not_applied', error = 'store_missing_sku', updated_at = ? WHERE item_id = ?;",
                            (now_iso, iid),
                        )
                        conn.execute(
                            "UPDATE task_items SET status = 'skipped', reason = 'store_missing_sku', updated_at = ? WHERE item_id = ?;",
                            (now_iso, iid),
                        )
                    else:
                        err_msg = str((rr or {}).get("error") or "cloudx_row_write_failed")
                        conn.execute(
                            "UPDATE write_intents SET state = 'not_applied', error = ?, updated_at = ? WHERE item_id = ?;",
                            (err_msg, now_iso, iid),
                        )
                        conn.execute(
                            "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                            (err_msg, now_iso, iid),
                        )
        except GatewayError as err:
            is_unknown = (err.status >= 500) or (err.kind in ("transient", "uncertain_receipt"))
            intent_state = "unknown" if is_unknown else "not_applied"
            err_text = f"HTTP {err.status}: {err.message}"
            with self.db.write_tx() as conn:
                for c in real_candidates:
                    iid = int(c["item_id"])
                    conn.execute(
                        "UPDATE write_intents SET state = ?, error = ?, updated_at = ? WHERE item_id = ?;",
                        (intent_state, err_text, now_iso, iid),
                    )
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, updated_at = ? WHERE item_id = ?;",
                        (err_text, now_iso, iid),
                    )

    # --- 1. 中途崩溃在途状态自愈 ---
    def recover_inflight(self, gw: Any, now_dt: datetime, *, force_dry_run: bool = False) -> dict[str, int]:
        with self.db.read_conn() as conn:
            running_tasks = conn.execute("SELECT task_id, type FROM tasks WHERE status = 'running';").fetchall()
            inflight_intents = conn.execute(
                "SELECT * FROM write_intents WHERE state = 'in_flight';"
            ).fetchall()

        if not running_tasks and not inflight_intents:
            return {"recoveredTasks": 0, "reconciledApplied": 0}

        intents_dicts = [dict(r) for r in inflight_intents]
        applied_ids, error_ids = self._reconcile_unknown_intents(gw, intents_dicts, now_dt)

        task_types = {str(r["task_id"]): str(r["type"]) for r in running_tasks}
        now_iso = format_iso_utc(now_dt)

        if task_types:
            t_ids = list(task_types.keys())
            placeholders = ",".join("?" for _ in t_ids)
            with self.db.read_conn() as conn:
                rem_rows = conn.execute(
                    f"SELECT * FROM task_items WHERE task_id IN ({placeholders}) AND status IN ('pending', 'running');",
                    t_ids,
                ).fetchall()
            to_exec = [
                dict(r)
                for r in rem_rows
                if int(r["item_id"]) not in applied_ids and int(r["item_id"]) not in error_ids
            ]
            if to_exec:
                self._execute_items_batch(gw, to_exec, task_types, now_dt, force_dry_run=force_dry_run)

            with self.db.write_tx() as conn:
                if force_dry_run:
                    conn.executemany(
                        "UPDATE tasks SET dry_run = 1 WHERE task_id = ?;",
                        [(tid,) for tid in t_ids],
                    )
                for tid in t_ids:
                    self._finalize_task_header(conn, tid, now_iso)

        return {"recoveredTasks": len(task_types), "reconciledApplied": len(applied_ids)}

    # --- 2. 广播执行 Job（broadcaster） ---
    def run_broadcaster(
        self,
        gw: Any,
        now_dt: datetime,
        trigger: str = "manual",
        *,
        force_dry_run: bool = False,
    ) -> dict[str, Any]:
        self.recover_inflight(gw, now_dt, force_dry_run=force_dry_run)
        now_iso = format_iso_utc(now_dt)

        with self.db.read_conn() as conn:
            q_tasks = conn.execute(
                "SELECT task_id, trigger, dry_run FROM tasks WHERE type = 'broadcast' AND status = 'queued' ORDER BY seq ASC;"
            ).fetchall()

        if not q_tasks:
            return {"tasks": 0, "written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}

        cfg = self.topology.get_config()
        global_dry_run = bool(cfg["dry_run"] or force_dry_run)
        allowlist = self.topology.get_allowlist_set()
        active_targets = self.topology.get_active_targets()
        sku_map = self.mapping.get_sku_map()
        combo_by_bc, _ = self.mapping.get_combo_maps()
        combo_parents = {bc for bc, m in sku_map.items() if m["is_combo_parent"]} | set(combo_by_bc.keys())

        q_task_ids = [str(r["task_id"]) for r in q_tasks]
        default_trigger = str(q_tasks[0]["trigger"]) if q_tasks else trigger

        active_task_ids: list[str] = []
        with self.db.write_tx() as conn:
            placeholders = ",".join("?" for _ in q_task_ids)
            ev_rows = conn.execute(
                f"SELECT source_platform, source_target, barcode, delta, flow_id FROM queued_events "
                f"WHERE task_id IN ({placeholders});",
                q_task_ids,
            ).fetchall()

            source_deltas: dict[tuple[str, str, str], int] = {}
            for er in ev_rows:
                k = (str(er["source_platform"]), str(er["source_target"]), str(er["barcode"]))
                source_deltas[k] = source_deltas.get(k, 0) + int(er["delta"])

            all_planned = build_broadcast_plan(
                source_deltas, active_targets, sku_map, combo_parents, allowlist, global_dry_run
            )
            real_planned = [it for it in all_planned if not it["dry_run"]]
            dry_planned = [it for it in all_planned if it["dry_run"]]

            existing_real_tid = next((str(r["task_id"]) for r in q_tasks if not bool(r["dry_run"])), None)
            existing_dry_tid = next((str(r["task_id"]) for r in q_tasks if bool(r["dry_run"])), None)
            used_tids: set[str] = set()

            for dry_flag, p_items, pref_tid in (
                (False, real_planned, existing_real_tid),
                (True, dry_planned, existing_dry_tid),
            ):
                if not p_items:
                    continue
                tid = pref_tid if (pref_tid and pref_tid not in used_tids) else None
                if tid is None:
                    tid = next((t for t in q_task_ids if t not in used_tids), None)
                if tid is None:
                    cur = conn.execute(
                        """
                        INSERT INTO tasks(
                            task_id, type, trigger, platform, barcode, status,
                            item_count, success_count, failed_count, skipped_count, dry_run, message, created_at, updated_at
                        ) VALUES ('PENDING', 'broadcast', ?, 'multi', NULL, 'running', 0, 0, 0, 0, ?, 'running', ?, ?);
                        """,
                        (default_trigger, 1 if dry_flag else 0, now_iso, now_iso),
                    )
                    seq = int(cur.lastrowid)
                    tid = f"TSK-{seq:06d}"
                    conn.execute("UPDATE tasks SET task_id = ? WHERE seq = ?;", (tid, seq))

                used_tids.add(tid)
                active_task_ids.append(tid)

                distinct_bcs = sorted({it["barcode"] for it in p_items})
                distinct_plats = sorted({it["platform"] for it in p_items})
                head_bc = distinct_bcs[0] if len(distinct_bcs) == 1 else None
                head_plat = distinct_plats[0] if len(distinct_plats) == 1 else "multi"

                conn.execute("DELETE FROM task_items WHERE task_id = ?;", (tid,))
                conn.executemany(
                    """
                    INSERT INTO task_items(
                        task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, spu_id,
                        delta, target_qty, base_qty, snapshot_qty, status, reason, dry_run, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, ?);
                    """,
                    [
                        (
                            tid,
                            it["platform"],
                            it["store_code"],
                            it["warehouse_code"],
                            it["target_code"],
                            it["barcode"],
                            it["sku_id"],
                            it["spu_id"],
                            it["delta"],
                            "skipped" if it["status"] == "skipped" else "pending",
                            it["reason"],
                            1 if dry_flag else 0,
                            now_iso,
                            now_iso,
                        )
                        for it in p_items
                    ],
                )
                conn.execute(
                    "UPDATE tasks SET platform = ?, barcode = ?, status = 'running', dry_run = ?, item_count = ?, updated_at = ? "
                    "WHERE task_id = ?;",
                    (head_plat, head_bc, 1 if dry_flag else 0, len(p_items), now_iso, tid),
                )

            for unused_tid in q_task_ids:
                if unused_tid not in used_tids:
                    conn.execute("DELETE FROM task_items WHERE task_id = ?;", (unused_tid,))
                    conn.execute("DELETE FROM queued_events WHERE task_id = ?;", (unused_tid,))
                    conn.execute(
                        "UPDATE tasks SET status = 'skipped', item_count = 0, skipped_count = 0, "
                        "message = 'no active targets or net zero delta', updated_at = ? WHERE task_id = ?;",
                        (now_iso, unused_tid),
                    )

        if not active_task_ids:
            return {"tasks": 0, "written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}

        placeholders = ",".join("?" for _ in active_task_ids)
        with self.db.read_conn() as conn:
            pending_rows = conn.execute(
                f"SELECT * FROM task_items WHERE task_id IN ({placeholders}) AND status = 'pending';",
                active_task_ids,
            ).fetchall()

        task_types = {tid: "broadcast" for tid in active_task_ids}
        self._execute_items_batch(
            gw, [dict(r) for r in pending_rows], task_types, now_dt, force_dry_run=force_dry_run
        )

        with self.db.write_tx() as conn:
            for tid in active_task_ids:
                self._finalize_task_header(conn, tid, now_iso)

        counts = self._aggregate_mutually_exclusive_stats(active_task_ids)
        return {"tasks": len(active_task_ids), **counts}

    # --- 3. 夜间全量校准 Job（full_calibration） ---
    def run_full_calibration(
        self,
        gw: Any,
        now_dt: datetime,
        trigger: str = "manual",
        *,
        budget_sec: float | None = None,
        force_dry_run: bool = False,
    ) -> dict[str, Any]:
        started_mono = time.monotonic()
        self.recover_inflight(gw, now_dt, force_dry_run=force_dry_run)
        now_iso = format_iso_utc(now_dt)
        retry_stats = {"rereadRetried": 0, "rereadRetryOk": 0}

        base_target = self.topology.get_base_target()
        if base_target is None:
            raise RuntimeError("No active riverb base store (is_base=true, excluded=false) configured")

        base_resp = gw.riverb_export_warehouse_stock(base_target.target_code)
        base_stock_by_sku: dict[str, Decimal] = {}
        base_stock_by_bc: dict[str, Decimal] = {}
        for it in base_resp.get("items") or []:
            sid = str(it.get("sku_id") or "").strip()
            bc = str(it.get("barcode") or "").strip()
            qty_dec = to_decimal_strict(it.get("qty", 0))
            if sid:
                base_stock_by_sku[sid] = qty_dec
            if bc:
                base_stock_by_bc[bc] = qty_dec

        sku_map = self.mapping.get_sku_map()
        combo_by_bc, _ = self.mapping.get_combo_maps()
        combo_parents = {bc for bc, m in sku_map.items() if m["is_combo_parent"]} | set(combo_by_bc.keys())

        cal_mappings: list[dict[str, Any]] = []
        for bc in sorted(sku_map.keys()):
            m = sku_map[bc]
            if not m["riverb_sku_id"]:
                continue
            if bc in combo_parents or m["is_combo_parent"]:
                continue
            cal_mappings.append(m)

        empty_cal_stats = {
            "tasks": 0,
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
        if not cal_mappings:
            return empty_cal_stats

        active_targets = [
            t
            for t in self.topology.get_active_targets()
            if not (t.platform == "riverb" and t.target_code == base_target.target_code)
        ]
        if not active_targets:
            return empty_cal_stats

        cfg = self.topology.get_config()
        global_dry_run = bool(cfg["dry_run"] or force_dry_run)
        allowlist = self.topology.get_allowlist_set()

        # 导出各目标仓/门店初始快照（预算刹车同样覆盖快照阶段）
        rb_snapshots: dict[str, dict[str, dict[str, Any]] | None] = {}
        rb_snap_errors: dict[str, str] = {}
        sc_all_skus = [str(m["swiftc_sku_id"]) for m in cal_mappings if m["swiftc_sku_id"]]
        sc_snapshots: dict[str, dict[str, dict[str, Any]] | None] = {}
        sc_per_sku_errors: dict[str, dict[str, str]] = {}
        sc_snap_errors: dict[str, str] = {}
        pre_deferred_targets: set[tuple[str, str]] = set()

        for t in sorted(active_targets, key=lambda x: (x.platform, x.target_code)):
            if budget_sec is not None and (time.monotonic() - started_mono) >= float(budget_sec):
                pre_deferred_targets.add((t.platform, t.target_code))
                continue

            if t.platform == "riverb":
                try:
                    snap_resp = gw.riverb_export_warehouse_stock(t.target_code)
                    rb_snapshots[t.target_code] = {
                        str(x.get("sku_id") or "").strip(): x
                        for x in (snap_resp.get("items") or [])
                        if str(x.get("sku_id") or "").strip()
                    }
                except GatewayError as err:
                    rb_snapshots[t.target_code] = None
                    rb_snap_errors[t.target_code] = f"snapshot_export_failed: HTTP {err.status} {err.message}"
            elif t.platform == "swiftc":
                s_map, p_errs, fatal = self._read_swiftc_resilient(
                    gw, t.target_code, sc_all_skus, allow_retry=False, retry_stats=None
                )
                sc_per_sku_errors[t.target_code] = p_errs
                if fatal is not None:
                    sc_snapshots[t.target_code] = None
                    sc_snap_errors[t.target_code] = f"snapshot_read_failed: {fatal}"
                else:
                    sc_snapshots[t.target_code] = s_map

        planned_items: list[dict[str, Any]] = []
        for m in cal_mappings:
            bc = str(m["barcode"])
            rb_sku = str(m["riverb_sku_id"]).strip()
            item_dry_run = bool(global_dry_run or (bc not in allowlist))
            base_dec = base_stock_by_sku.get(rb_sku, base_stock_by_bc.get(bc))

            for t in active_targets:
                if (t.platform, t.target_code) in pre_deferred_targets:
                    planned_items.append(
                        {
                            "platform": t.platform,
                            "store_code": t.store_code,
                            "warehouse_code": t.warehouse_code,
                            "target_code": t.target_code,
                            "barcode": bc,
                            "sku_id": rb_sku if t.platform == "riverb" else str(m.get(f"{t.platform}_sku_id") or ""),
                            "spu_id": m.get("swiftc_spu_id") if t.platform == "swiftc" else None,
                            "delta": 0,
                            "base_qty": float(base_dec) if base_dec is not None else None,
                            "snapshot_qty": None,
                            "status": "skipped",
                            "reason": "deferred_budget_hit",
                            "dry_run": item_dry_run,
                        }
                    )
                    continue

                if base_dec is None:
                    planned_items.append(
                        {
                            "platform": t.platform,
                            "store_code": t.store_code,
                            "warehouse_code": t.warehouse_code,
                            "target_code": t.target_code,
                            "barcode": bc,
                            "sku_id": rb_sku if t.platform == "riverb" else str(m.get(f"{t.platform}_sku_id") or ""),
                            "spu_id": m.get("swiftc_spu_id") if t.platform == "swiftc" else None,
                            "delta": 0,
                            "base_qty": None,
                            "snapshot_qty": None,
                            "status": "skipped",
                            "reason": "base_store_missing_sku",
                            "dry_run": item_dry_run,
                        }
                    )
                    continue

                base_f = float(base_dec)
                if t.platform == "riverb":
                    snap_map = rb_snapshots.get(t.target_code)
                    if snap_map is None:
                        planned_items.append(
                            {
                                "platform": "riverb",
                                "store_code": t.store_code,
                                "warehouse_code": t.warehouse_code,
                                "target_code": t.target_code,
                                "barcode": bc,
                                "sku_id": rb_sku,
                                "spu_id": None,
                                "delta": 0,
                                "base_qty": base_f,
                                "snapshot_qty": None,
                                "status": "failed",
                                "reason": rb_snap_errors.get(t.target_code, "snapshot_export_failed"),
                                "dry_run": item_dry_run,
                            }
                        )
                    elif rb_sku not in snap_map:
                        planned_items.append(
                            {
                                "platform": "riverb",
                                "store_code": t.store_code,
                                "warehouse_code": t.warehouse_code,
                                "target_code": t.target_code,
                                "barcode": bc,
                                "sku_id": rb_sku,
                                "spu_id": None,
                                "delta": 0,
                                "base_qty": base_f,
                                "snapshot_qty": None,
                                "status": "skipped",
                                "reason": "warehouse_missing_sku",
                                "dry_run": item_dry_run,
                            }
                        )
                    else:
                        s_item = snap_map[rb_sku]
                        snap_dec = to_decimal_strict(s_item.get("qty", 0))
                        planned_items.append(
                            {
                                "platform": "riverb",
                                "store_code": t.store_code,
                                "warehouse_code": t.warehouse_code,
                                "target_code": t.target_code,
                                "barcode": bc,
                                "sku_id": rb_sku,
                                "spu_id": None,
                                "delta": round_delta_int(clamp_and_round_qty(base_dec), snap_dec),
                                "base_qty": base_f,
                                "snapshot_qty": float(snap_dec),
                                "status": "pending",
                                "reason": "",
                                "dry_run": item_dry_run,
                            }
                        )

                elif t.platform == "swiftc":
                    sc_sku = m.get("swiftc_sku_id")
                    if not sc_sku:
                        planned_items.append(
                            {
                                "platform": "swiftc",
                                "store_code": t.store_code,
                                "warehouse_code": None,
                                "target_code": t.target_code,
                                "barcode": bc,
                                "sku_id": "",
                                "spu_id": None,
                                "delta": 0,
                                "base_qty": base_f,
                                "snapshot_qty": None,
                                "status": "skipped",
                                "reason": "missing_platform_mapping",
                                "dry_run": item_dry_run,
                            }
                        )
                        continue
                    sid = str(sc_sku)
                    snap_map = sc_snapshots.get(t.target_code)
                    p_errs = sc_per_sku_errors.get(t.target_code, {})
                    if snap_map is None:
                        planned_items.append(
                            {
                                "platform": "swiftc",
                                "store_code": t.store_code,
                                "warehouse_code": None,
                                "target_code": t.target_code,
                                "barcode": bc,
                                "sku_id": sid,
                                "spu_id": m.get("swiftc_spu_id"),
                                "delta": 0,
                                "base_qty": base_f,
                                "snapshot_qty": None,
                                "status": "failed",
                                "reason": sc_snap_errors.get(t.target_code, "snapshot_read_failed"),
                                "dry_run": item_dry_run,
                            }
                        )
                    elif sid in p_errs:
                        planned_items.append(
                            {
                                "platform": "swiftc",
                                "store_code": t.store_code,
                                "warehouse_code": None,
                                "target_code": t.target_code,
                                "barcode": bc,
                                "sku_id": sid,
                                "spu_id": m.get("swiftc_spu_id"),
                                "delta": 0,
                                "base_qty": base_f,
                                "snapshot_qty": None,
                                "status": "failed",
                                "reason": f"poison_sku: {p_errs[sid]}",
                                "dry_run": item_dry_run,
                            }
                        )
                    elif sid not in snap_map:
                        planned_items.append(
                            {
                                "platform": "swiftc",
                                "store_code": t.store_code,
                                "warehouse_code": None,
                                "target_code": t.target_code,
                                "barcode": bc,
                                "sku_id": sid,
                                "spu_id": m.get("swiftc_spu_id"),
                                "delta": 0,
                                "base_qty": base_f,
                                "snapshot_qty": None,
                                "status": "skipped",
                                "reason": "store_missing_sku",
                                "dry_run": item_dry_run,
                            }
                        )
                    else:
                        s_row = snap_map[sid]
                        snap_dec = to_decimal_strict(s_row.get("qty", 0))
                        planned_items.append(
                            {
                                "platform": "swiftc",
                                "store_code": t.store_code,
                                "warehouse_code": None,
                                "target_code": t.target_code,
                                "barcode": bc,
                                "sku_id": sid,
                                "spu_id": str(s_row.get("spu_id") or m.get("swiftc_spu_id") or "") or None,
                                "delta": round_delta_int(clamp_and_round_qty(base_dec, max_qty=9999999), snap_dec),
                                "base_qty": base_f,
                                "snapshot_qty": float(snap_dec),
                                "status": "pending",
                                "reason": "",
                                "dry_run": item_dry_run,
                            }
                        )

                elif t.platform == "cloudx":
                    cx_sku = m.get("cloudx_sku_id")
                    if not cx_sku:
                        planned_items.append(
                            {
                                "platform": "cloudx",
                                "store_code": t.store_code,
                                "warehouse_code": None,
                                "target_code": t.target_code,
                                "barcode": bc,
                                "sku_id": "",
                                "spu_id": None,
                                "delta": 0,
                                "base_qty": base_f,
                                "snapshot_qty": None,
                                "status": "skipped",
                                "reason": "missing_platform_mapping",
                                "dry_run": item_dry_run,
                            }
                        )
                    else:
                        planned_items.append(
                            {
                                "platform": "cloudx",
                                "store_code": t.store_code,
                                "warehouse_code": None,
                                "target_code": t.target_code,
                                "barcode": bc,
                                "sku_id": str(cx_sku),
                                "spu_id": None,
                                "delta": 0,
                                "base_qty": base_f,
                                "snapshot_qty": None,
                                "status": "pending",
                                "reason": "",
                                "dry_run": item_dry_run,
                            }
                        )

        real_planned = [it for it in planned_items if not it["dry_run"]]
        dry_planned = [it for it in planned_items if it["dry_run"]]
        created_tids: list[str] = []

        with self.db.write_tx() as conn:
            for dry_flag, p_items in ((False, real_planned), (True, dry_planned)):
                if not p_items:
                    continue
                distinct_bcs = sorted({it["barcode"] for it in p_items})
                distinct_plats = sorted({it["platform"] for it in p_items})
                head_bc = distinct_bcs[0] if len(distinct_bcs) == 1 else None
                head_plat = distinct_plats[0] if len(distinct_plats) == 1 else "multi"

                cur = conn.execute(
                    """
                    INSERT INTO tasks(
                        task_id, type, trigger, platform, barcode, status,
                        item_count, success_count, failed_count, skipped_count, dry_run, message, created_at, updated_at
                    ) VALUES ('PENDING', 'calibration', ?, ?, ?, 'running', ?, 0, 0, 0, ?, 'running calibration', ?, ?);
                    """,
                    (trigger, head_plat, head_bc, len(p_items), 1 if dry_flag else 0, now_iso, now_iso),
                )
                seq = int(cur.lastrowid)
                tid = f"TSK-{seq:06d}"
                conn.execute("UPDATE tasks SET task_id = ? WHERE seq = ?;", (tid, seq))
                created_tids.append(tid)

                conn.executemany(
                    """
                    INSERT INTO task_items(
                        task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, spu_id,
                        delta, target_qty, base_qty, snapshot_qty, status, reason, dry_run, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    [
                        (
                            tid,
                            it["platform"],
                            it["store_code"],
                            it["warehouse_code"],
                            it["target_code"],
                            it["barcode"],
                            it["sku_id"],
                            it["spu_id"],
                            it["delta"],
                            it["base_qty"],
                            it["snapshot_qty"],
                            it["status"],
                            it["reason"],
                            1 if dry_flag else 0,
                            now_iso,
                            now_iso,
                        )
                        for it in p_items
                    ],
                )

        if not created_tids:
            return empty_cal_stats

        placeholders = ",".join("?" for _ in created_tids)
        with self.db.read_conn() as conn:
            pending_rows = conn.execute(
                f"SELECT * FROM task_items WHERE task_id IN ({placeholders}) AND status = 'pending';",
                created_tids,
            ).fetchall()

        task_types = {tid: "calibration" for tid in created_tids}
        exec_budget_hit, exec_unrun = self._execute_items_batch(
            gw,
            [dict(r) for r in pending_rows],
            task_types,
            now_dt,
            force_dry_run=force_dry_run,
            allow_reread_retry=True,
            retry_stats=retry_stats,
            budget_sec=budget_sec,
            started_mono=started_mono,
        )

        with self.db.write_tx() as conn:
            for tid in created_tids:
                self._finalize_task_header(conn, tid, now_iso)

        total_unrun = len(pre_deferred_targets) + exec_unrun
        total_budget_hit = bool((len(pre_deferred_targets) > 0 or exec_budget_hit) and total_unrun > 0)
        counts = self._aggregate_mutually_exclusive_stats(created_tids)

        return {
            "tasks": len(created_tids),
            **counts,
            "rereadRetried": int(retry_stats["rereadRetried"]),
            "rereadRetryOk": int(retry_stats["rereadRetryOk"]),
            "unrun": total_unrun,
            "budgetHit": total_budget_hit,
        }

    # --- 4. 任务失败明细幂等重试（POST /api/tasks/{task_id}/retry） ---
    def retry_task(self, gw: Any, task_id: str, now_dt: datetime, *, force_dry_run: bool = False) -> dict[str, Any]:
        tid = str(task_id or "").strip()
        with self.db.read_conn() as conn:
            t_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?;", (tid,)).fetchone()
            if t_row is None:
                raise ValidationError(f"Task '{tid}' not found", 404)
            failed_rows = conn.execute(
                "SELECT * FROM task_items WHERE task_id = ? AND status = 'failed' ORDER BY item_id ASC;",
                (tid,),
            ).fetchall()

        if not failed_rows:
            return self._task_row_to_dict(t_row)

        failed_ids = [int(r["item_id"]) for r in failed_rows]
        placeholders = ",".join("?" for _ in failed_ids)
        with self.db.read_conn() as conn:
            unknown_intents = conn.execute(
                f"SELECT * FROM write_intents WHERE item_id IN ({placeholders}) AND state IN ('unknown', 'in_flight');",
                failed_ids,
            ).fetchall()

        applied_ids, error_ids = self._reconcile_unknown_intents(gw, [dict(r) for r in unknown_intents], now_dt)

        remaining = [
            dict(r)
            for r in failed_rows
            if int(r["item_id"]) not in applied_ids and int(r["item_id"]) not in error_ids
        ]
        if remaining:
            self._execute_items_batch(
                gw,
                remaining,
                {tid: str(t_row["type"])},
                now_dt,
                force_dry_run=force_dry_run,
                allow_reread_retry=(str(t_row["type"]) == "calibration"),
            )

        now_iso = format_iso_utc(now_dt)
        with self.db.write_tx() as conn:
            if force_dry_run:
                conn.execute("UPDATE tasks SET dry_run = 1 WHERE task_id = ?;", (tid,))
            return self._finalize_task_header(conn, tid, now_iso)
