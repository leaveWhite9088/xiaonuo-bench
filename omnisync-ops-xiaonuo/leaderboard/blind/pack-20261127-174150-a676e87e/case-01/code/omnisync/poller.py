# -*- coding: utf-8 -*-
"""三平台增量流水轮询、时区归一化、跨天收窄、回声与非回声预算隔离入队（omnisync/poller.py）。"""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import os
import sqlite3
from typing import Any

from .clock import format_iso_utc, parse_iso_utc
from .db import Database
from .mapping import MappingManager
from .topology import ActiveTarget, TopologyManager

CLOUDX_DEC_TYPES = {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}
CLOUDX_INC_TYPES = {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}
RIVERB_VALID_TYPES = {"ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST"}
SWIFTC_VALID_TYPES = {1, 2, 101, 151, 203, 253}
SWIFTC_ECHO_FLOW_TYPES = {151, 203, 253}
ALERT_KEY_SWIFTC_CAPPED = "swiftc-flow-capped"
MAX_SCAN_PAGES = 2000


def build_broadcast_plan(
    source_deltas: dict[tuple[str, str, str], int],
    active_targets: list[ActiveTarget],
    sku_map: dict[str, dict[str, Any]],
    combo_parents: set[str],
    allowlist: set[str],
    global_dry_run: bool,
) -> list[dict[str, Any]]:
    """根据来源净变动聚合出各活跃目标待写明细（排除来源自身、组合父禁直写、缺映射标 skipped）。"""
    barcodes = sorted({bc for (_, _, bc), d in source_deltas.items() if d != 0 and bc not in combo_parents})
    planned_items: list[dict[str, Any]] = []

    for bc in barcodes:
        mapping = sku_map.get(bc)
        if mapping is None or mapping.get("is_combo_parent"):
            continue
        item_dry_run = bool(global_dry_run or (bc not in allowlist))

        for tgt in active_targets:
            net_delta = 0
            for (src_plat, src_target, src_bc), d in source_deltas.items():
                if src_bc != bc:
                    continue
                if src_plat == tgt.platform and src_target == tgt.target_code:
                    continue
                net_delta += d

            if net_delta == 0:
                continue

            if tgt.platform == "riverb":
                sku_id = mapping.get("riverb_sku_id")
                spu_id = None
            elif tgt.platform == "swiftc":
                sku_id = mapping.get("swiftc_sku_id")
                spu_id = mapping.get("swiftc_spu_id")
            else:
                sku_id = mapping.get("cloudx_sku_id")
                spu_id = None

            if not sku_id:
                planned_items.append(
                    {
                        "platform": tgt.platform,
                        "store_code": tgt.store_code,
                        "warehouse_code": tgt.warehouse_code,
                        "target_code": tgt.target_code,
                        "barcode": bc,
                        "sku_id": "",
                        "spu_id": None,
                        "delta": net_delta,
                        "target_qty": None,
                        "status": "skipped",
                        "reason": "missing_platform_mapping",
                        "dry_run": item_dry_run,
                    }
                )
            else:
                planned_items.append(
                    {
                        "platform": tgt.platform,
                        "store_code": tgt.store_code,
                        "warehouse_code": tgt.warehouse_code,
                        "target_code": tgt.target_code,
                        "barcode": bc,
                        "sku_id": str(sku_id),
                        "spu_id": str(spu_id) if spu_id else None,
                        "delta": net_delta,
                        "target_qty": None,
                        "status": "queued",
                        "reason": "",
                        "dry_run": item_dry_run,
                    }
                )
    return planned_items


class PollCaptureService:
    """负责 poll_capture：三平台抓取、UTC 归一化、跨天 end_date 收窄、回声与预算隔离及组合展开入队。"""

    def __init__(self, db: Database, topology: TopologyManager, mapping: MappingManager) -> None:
        self.db = db
        self.topology = topology
        self.mapping = mapping

    def _get_cursor(self, platform: str, scope_key: str) -> datetime | None:
        with self.db.read_conn() as conn:
            row = conn.execute(
                "SELECT cursor_ts FROM poll_cursors WHERE platform = ? AND scope_key = ?;",
                (platform, scope_key),
            ).fetchone()
        if row and row["cursor_ts"]:
            return parse_iso_utc(str(row["cursor_ts"]))
        return None

    def _get_seen_flow_ids(self, platform: str, flow_ids: list[str]) -> set[str]:
        if not flow_ids:
            return set()
        seen: set[str] = set()
        with self.db.read_conn() as conn:
            for i in range(0, len(flow_ids), 400):
                chunk = flow_ids[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT flow_id FROM flow_seen WHERE platform = ? AND flow_id IN ({placeholders});",
                    [platform, *chunk],
                ).fetchall()
                seen.update(str(r["flow_id"]) for r in rows)
        return seen

    def _get_unconsumed_ledger_counts(self, platform: str) -> dict[tuple[str, str, int], int]:
        with self.db.read_conn() as conn:
            rows = conn.execute(
                "SELECT target_code, barcode, delta, COUNT(*) AS cnt FROM write_ledger "
                "WHERE platform = ? AND dry_run = 0 AND consumed = 0 GROUP BY target_code, barcode, delta;",
                (platform,),
            ).fetchall()
        return {(str(r["target_code"]), str(r["barcode"]), int(r["delta"])): int(r["cnt"]) for r in rows}

    @staticmethod
    def _is_cloudx_marker_echo(f: dict[str, Any]) -> bool:
        operator = str(f.get("operator") or "").strip()
        remark = str(f.get("remark") or "")
        return (operator == "omnisync_bot") or ("OMNISYNC:" in remark.upper())

    @staticmethod
    def _is_riverb_marker_echo(f: dict[str, Any]) -> bool:
        operator = str(f.get("operator") or "").strip()
        reason = str(f.get("reason") or "")
        return (operator == "omnisync_bot") and ("OMNISYNC:" in reason.upper())

    @staticmethod
    def _is_swiftc_marker_echo(f: dict[str, Any]) -> bool:
        operator = str(f.get("operator") or "").strip()
        operator_uid = int(f.get("operator_uid") or 0)
        flow_type = int(f.get("flow_type") or 0)
        return (operator == "omnisync_bot" or operator_uid == 90001) and (flow_type in SWIFTC_ECHO_FLOW_TYPES)

    def _poll_cloudx(
        self,
        gw: Any,
        store_codes: list[str],
        hard_end_dt: datetime,
        max_flows: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], datetime | None, bool]:
        if not store_codes:
            return [], [], None, False
        old_cursor = self._get_cursor("cloudx", "all")
        start_dt = old_cursor if old_cursor is not None else (hard_end_dt - timedelta(days=7))
        if start_dt > hard_end_dt:
            return [], [], old_cursor, False

        start_iso = format_iso_utc(start_dt)
        end_iso = format_iso_utc(hard_end_dt)
        active_set = set(store_codes)
        non_echo: list[dict[str, Any]] = []
        echo_flows: list[dict[str, Any]] = []
        seen_in_run: set[str] = set()
        page = 1
        capped = False

        while page <= MAX_SCAN_PAGES:
            resp = gw.cloudx_poll_flows(store_codes, start_iso, end_iso, page=page, page_size=50)
            flows = resp.get("flows") or []
            if not flows:
                break
            fids = [str(f.get("flow_id") or "") for f in flows if f.get("flow_id")]
            already_seen = self._get_seen_flow_ids("cloudx", fids)

            for f in flows:
                fid = str(f.get("flow_id") or "").strip()
                st_code = str(f.get("store_code") or "").strip()
                if not fid or fid in already_seen or fid in seen_in_run:
                    continue
                if st_code not in active_set:
                    continue
                seen_in_run.add(fid)
                raw_ts = str(f.get("created_at") or "").strip()
                norm_dt = parse_iso_utc(raw_ts) if raw_ts else hard_end_dt
                f_copy = dict(f)
                f_copy["_utc_iso"] = format_iso_utc(norm_dt)

                if self._is_cloudx_marker_echo(f_copy):
                    echo_flows.append(f_copy)
                    continue

                non_echo.append(f_copy)
                if len(non_echo) >= max_flows:
                    capped = True
                    break

            if capped or not resp.get("has_more", False):
                break
            page += 1

        non_echo.sort(key=lambda x: (str(x.get("_utc_iso") or ""), str(x.get("flow_id") or "")))
        echo_flows.sort(key=lambda x: (str(x.get("_utc_iso") or ""), str(x.get("flow_id") or "")))

        if capped and non_echo:
            last_dt = parse_iso_utc(str(non_echo[-1]["_utc_iso"]))
            candidate = min(last_dt, hard_end_dt)
        else:
            candidate = hard_end_dt
        new_cursor = max(old_cursor, candidate) if old_cursor is not None else candidate
        new_cursor = min(new_cursor, hard_end_dt) if old_cursor is None or old_cursor <= hard_end_dt else old_cursor
        return non_echo, echo_flows, new_cursor, capped

    def _poll_riverb(
        self,
        gw: Any,
        warehouse_codes: list[str],
        hard_end_dt: datetime,
        max_flows: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, datetime], bool]:
        if not warehouse_codes:
            return [], [], {}, False
        non_echo: list[dict[str, Any]] = []
        echo_flows: list[dict[str, Any]] = []
        seen_in_run: set[str] = set()
        new_cursors: dict[str, datetime] = {}
        any_capped = False

        for wh in warehouse_codes:
            if len(non_echo) >= max_flows:
                any_capped = True
                break
            old_cursor = self._get_cursor("riverb", wh)
            start_dt = old_cursor if old_cursor is not None else (hard_end_dt - timedelta(days=7))
            if start_dt > hard_end_dt:
                if old_cursor is not None:
                    new_cursors[wh] = old_cursor
                continue

            start_iso = format_iso_utc(start_dt)
            end_iso = format_iso_utc(hard_end_dt)
            wh_non_echo: list[dict[str, Any]] = []
            page = 1
            wh_capped = False

            while page <= MAX_SCAN_PAGES:
                resp = gw.riverb_poll_flows(wh, start_iso, end_iso, page=page, page_size=50)
                flows = resp.get("flows") or []
                if not flows:
                    break
                fids = [str(f.get("flow_id") or "") for f in flows if f.get("flow_id")]
                already_seen = self._get_seen_flow_ids("riverb", fids)

                for f in flows:
                    fid = str(f.get("flow_id") or "").strip()
                    f_wh = str(f.get("warehouse_code") or wh).strip()
                    if not fid or fid in already_seen or fid in seen_in_run:
                        continue
                    if f_wh != wh:
                        continue
                    seen_in_run.add(fid)
                    raw_ts = str(f.get("created_at") or "").strip()
                    norm_dt = parse_iso_utc(raw_ts) if raw_ts else hard_end_dt
                    f_copy = dict(f)
                    f_copy["_utc_iso"] = format_iso_utc(norm_dt)

                    if self._is_riverb_marker_echo(f_copy):
                        echo_flows.append(f_copy)
                        continue

                    wh_non_echo.append(f_copy)
                    non_echo.append(f_copy)
                    if len(non_echo) >= max_flows:
                        wh_capped = True
                        any_capped = True
                        break

                if wh_capped or not resp.get("has_more", False):
                    break
                page += 1

            wh_non_echo.sort(key=lambda x: (str(x.get("_utc_iso") or ""), str(x.get("flow_id") or "")))
            if wh_capped and wh_non_echo:
                last_dt = parse_iso_utc(str(wh_non_echo[-1]["_utc_iso"]))
                candidate = min(last_dt, hard_end_dt)
            else:
                candidate = hard_end_dt
            nc = max(old_cursor, candidate) if old_cursor is not None else candidate
            nc = min(nc, hard_end_dt) if old_cursor is None or old_cursor <= hard_end_dt else old_cursor
            new_cursors[wh] = nc

        non_echo.sort(key=lambda x: (str(x.get("_utc_iso") or ""), str(x.get("flow_id") or "")))
        echo_flows.sort(key=lambda x: (str(x.get("_utc_iso") or ""), str(x.get("flow_id") or "")))
        return non_echo, echo_flows, new_cursors, any_capped

    def _poll_swiftc(
        self,
        gw: Any,
        store_codes: list[str],
        hard_end_dt: datetime,
        lookback_sec: int,
        max_flows: int,
        sku_by_platform_id: dict[tuple[str, str], str],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], datetime | None, bool]:
        """捷通倒序分页拉取（INC-01）：
        1. 跨天积压时将 end_date 收窄至当前追赶窗口所在日期，杜绝跨多日倒序空翻；
        2. 全部流水 created_at 先转为 UTC datetime 再做窗口裁剪与排序，兼容 +08:00 等时区偏移；
        3. 已见流水（flow_seen）与双保险回声流水绝不计入 max_flows 预算，防止校准后 2800+ 回声或同秒洪峰锁死游标。
        """
        if not store_codes:
            return [], [], None, False

        old_cursor = self._get_cursor("swiftc", "all")
        chunk_sec = int(os.environ.get("OMNISYNC_SWIFTC_CHUNK_SEC", "3600"))
        ledger_budget = self._get_unconsumed_ledger_counts("swiftc")

        if old_cursor is not None:
            lookback_left = old_cursor - timedelta(seconds=lookback_sec)
            # 若游标落后跨越自然日且差距超过单轮追赶窗口，按窗口收窄 end_date 防倒序空翻
            if old_cursor.date() < hard_end_dt.date() and (hard_end_dt - old_cursor) > timedelta(seconds=chunk_sec):
                window_end_dt = min(old_cursor + timedelta(seconds=chunk_sec), hard_end_dt)
            else:
                window_end_dt = hard_end_dt
        else:
            lookback_left = hard_end_dt - timedelta(seconds=max(lookback_sec, 86400))
            window_end_dt = hard_end_dt

        start_date = lookback_left.strftime("%Y-%m-%d")
        end_date = max(window_end_dt, lookback_left).strftime("%Y-%m-%d")
        is_narrowed_catchup = window_end_dt < hard_end_dt

        active_set = set(store_codes)
        non_echo: list[dict[str, Any]] = []
        echo_flows: list[dict[str, Any]] = []
        seen_in_run: set[str] = set()
        page = 1
        capped = False

        while page <= MAX_SCAN_PAGES:
            resp = gw.swiftc_poll_flows(store_codes, start_date, end_date, page=page, page_size=50)
            flows = resp.get("flows") or []
            if not flows:
                break
            fids = [str(f.get("flow_id") or "") for f in flows if f.get("flow_id")]
            already_seen = self._get_seen_flow_ids("swiftc", fids)

            reached_older_than_window = False
            for f in flows:
                fid = str(f.get("flow_id") or "").strip()
                st_code = str(f.get("store_code") or "").strip()
                raw_ts = str(f.get("created_at") or "").strip()
                f_dt = parse_iso_utc(raw_ts) if raw_ts else window_end_dt

                if f_dt < lookback_left:
                    reached_older_than_window = True
                    continue
                if is_narrowed_catchup and f_dt > window_end_dt:
                    # 超出当前收窄窗口的同日未来流水留给下一窗口，暂不标记已见
                    continue
                if not fid or fid in already_seen or fid in seen_in_run:
                    continue
                if st_code not in active_set:
                    continue

                seen_in_run.add(fid)
                f_copy = dict(f)
                f_copy["_utc_iso"] = format_iso_utc(f_dt)

                # 第一道标记回声与第二道未消费台账回声均提前剥离，不占 max_flows 非回声预算
                if self._is_swiftc_marker_echo(f_copy):
                    echo_flows.append(f_copy)
                    continue

                sku_id = str(f_copy.get("sku_id") or "").strip()
                bc = self._resolve_barcode("swiftc", str(f_copy.get("barcode") or "").strip(), sku_id, sku_by_platform_id)
                ft = int(f_copy.get("flow_type") or 0)
                cn = int(f_copy.get("change_num") or 0)
                if ft in (101, 151, 203, 253):
                    l_key = (st_code, bc, cn)
                    if ledger_budget.get(l_key, 0) > 0:
                        ledger_budget[l_key] -= 1
                        echo_flows.append(f_copy)
                        continue

                non_echo.append(f_copy)
                if len(non_echo) >= max_flows:
                    capped = True
                    break

            if capped or reached_older_than_window or not resp.get("has_more", False):
                break
            page += 1

        non_echo.sort(key=lambda x: (str(x.get("_utc_iso") or ""), str(x.get("flow_id") or "")))
        echo_flows.sort(key=lambda x: (str(x.get("_utc_iso") or ""), str(x.get("flow_id") or "")))

        if capped:
            # 倒序扫描触发非回声封顶时：本轮 200 笔已持久化至 flow_seen，保留安全左端游标以便下轮跳过已见项继续消化同秒及更早余量
            if old_cursor is not None:
                new_cursor = old_cursor
            elif non_echo:
                oldest_dt = parse_iso_utc(str(non_echo[0]["_utc_iso"]))
                new_cursor = min(oldest_dt, window_end_dt)
            else:
                new_cursor = window_end_dt
        else:
            if old_cursor is None:
                new_cursor = window_end_dt
            else:
                new_cursor = max(old_cursor, window_end_dt) if window_end_dt >= old_cursor else old_cursor

        if new_cursor is not None and (old_cursor is None or old_cursor <= hard_end_dt):
            new_cursor = min(new_cursor, hard_end_dt)
        return non_echo, echo_flows, new_cursor, capped

    def _consume_matching_ledger(
        self,
        conn: sqlite3.Connection,
        platform: str,
        target_code: str,
        barcode: str,
        delta: int,
    ) -> bool:
        """在未消费真写台账（dry_run=0, consumed=0）中查找并单次消费匹配记录。"""
        if not barcode or delta == 0:
            return False
        row = conn.execute(
            """
            SELECT id FROM write_ledger
            WHERE platform = ? AND target_code = ? AND barcode = ? AND delta = ?
              AND dry_run = 0 AND consumed = 0
            ORDER BY id ASC LIMIT 1;
            """,
            (platform, target_code, barcode, delta),
        ).fetchone()
        if row is None:
            return False
        conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?;", (int(row["id"]),))
        return True

    @staticmethod
    def _resolve_barcode(
        platform: str,
        raw_barcode: str,
        sku_id: str,
        sku_by_platform_id: dict[tuple[str, str], str],
    ) -> str:
        if raw_barcode:
            return raw_barcode
        return sku_by_platform_id.get((platform, sku_id), "")

    def run_poll_capture(
        self,
        gw: Any,
        now_dt: datetime,
        trigger: str = "manual",
        *,
        force_dry_run: bool = False,
    ) -> dict[str, Any]:
        max_flows = int(os.environ.get("OMNISYNC_POLL_MAX_FLOWS", "200"))
        safety_lag_sec = int(os.environ.get("OMNISYNC_SAFETY_LAG_SEC", "120"))
        lookback_sec = int(os.environ.get("OMNISYNC_SWIFTC_LOOKBACK_SEC", "1800"))
        hard_end_dt = now_dt - timedelta(seconds=safety_lag_sec)
        now_iso = format_iso_utc(now_dt)

        stores = self.topology.list_stores()
        active_targets = self.topology.get_active_targets()
        cloudx_stores = sorted([s["store_code"] for s in stores if s["platform"] == "cloudx" and not s["excluded"]])
        swiftc_stores = sorted([s["store_code"] for s in stores if s["platform"] == "swiftc" and not s["excluded"]])
        riverb_whs = sorted([t.target_code for t in active_targets if t.platform == "riverb"])

        cfg = self.topology.get_config()
        broadcast_mode = cfg["broadcast_mode"]
        global_dry_run = bool(cfg["dry_run"] or force_dry_run)
        allowlist = self.topology.get_allowlist_set()
        sku_map = self.mapping.get_sku_map()
        combo_by_bc, combo_by_sku = self.mapping.get_combo_maps()

        sku_by_platform_id: dict[tuple[str, str], str] = {}
        for bc, m in sku_map.items():
            if m["riverb_sku_id"]:
                sku_by_platform_id[("riverb", str(m["riverb_sku_id"]))] = bc
            if m["swiftc_sku_id"]:
                sku_by_platform_id[("swiftc", str(m["swiftc_sku_id"]))] = bc
            if m["cloudx_sku_id"]:
                sku_by_platform_id[("cloudx", str(m["cloudx_sku_id"]))] = bc
        for p_sku, rels in combo_by_sku.items():
            if rels:
                sku_by_platform_id[("riverb", p_sku)] = rels[0]["parent_barcode"]

        cx_non_echo, cx_echoes, cx_cursor, cx_capped = self._poll_cloudx(gw, cloudx_stores, hard_end_dt, max_flows)
        rb_non_echo, rb_echoes, rb_cursors, rb_capped = self._poll_riverb(gw, riverb_whs, hard_end_dt, max_flows)
        sc_non_echo, sc_echoes, sc_cursor, sc_capped = self._poll_swiftc(
            gw, swiftc_stores, hard_end_dt, lookback_sec, max_flows, sku_by_platform_id
        )

        combo_parents = {bc for bc, m in sku_map.items() if m["is_combo_parent"]} | set(combo_by_bc.keys())
        flow_capped = bool(cx_capped or rb_capped or sc_capped)

        echo_skipped = 0
        captured_count = 0
        filtered_out = 0
        accepted_events = 0
        queued_tasks = 0
        new_source_events: list[tuple[str, str, str, int, str]] = []

        with self.db.write_tx() as conn:
            # 先处理分页期已剥离的平台标记回声流水（写入 flow_seen 并同步核销对应台账）
            for f in cx_echoes:
                fid = str(f.get("flow_id") or "").strip()
                st_code = str(f.get("store_code") or "").strip()
                sku_id = str(f.get("sku_id") or "").strip()
                bc = self._resolve_barcode("cloudx", str(f.get("barcode") or "").strip(), sku_id, sku_by_platform_id)
                op_type = str(f.get("operate_type") or "").strip().upper()
                cnt = abs(int(f.get("moving_cnt") or 0))
                delta = -cnt if op_type in CLOUDX_DEC_TYPES else (cnt if op_type in CLOUDX_INC_TYPES else 0)
                conn.execute(
                    "INSERT OR IGNORE INTO flow_seen(platform, flow_id, barcode, delta, flow_ts, seen_at) VALUES ('cloudx', ?, ?, ?, ?, ?);",
                    (fid, bc, delta, f["_utc_iso"], now_iso),
                )
                self._consume_matching_ledger(conn, "cloudx", st_code, bc, delta)
                echo_skipped += 1

            for f in rb_echoes:
                fid = str(f.get("flow_id") or "").strip()
                wh_code = str(f.get("warehouse_code") or "").strip()
                sku_id = str(f.get("sku_id") or "").strip()
                bc = self._resolve_barcode("riverb", str(f.get("barcode") or "").strip(), sku_id, sku_by_platform_id)
                biz_type = str(f.get("biz_type") or "").strip().upper()
                raw_qty = int(f.get("change_qty") or 0)
                delta = -abs(raw_qty) if biz_type == "ORDER_SALE" else (abs(raw_qty) if biz_type == "ORDER_REFUND" else raw_qty)
                conn.execute(
                    "INSERT OR IGNORE INTO flow_seen(platform, flow_id, barcode, delta, flow_ts, seen_at) VALUES ('riverb', ?, ?, ?, ?, ?);",
                    (fid, bc, delta, f["_utc_iso"], now_iso),
                )
                self._consume_matching_ledger(conn, "riverb", wh_code, bc, delta)
                echo_skipped += 1

            for f in sc_echoes:
                fid = str(f.get("flow_id") or "").strip()
                st_code = str(f.get("store_code") or "").strip()
                sku_id = str(f.get("sku_id") or "").strip()
                bc = self._resolve_barcode("swiftc", str(f.get("barcode") or "").strip(), sku_id, sku_by_platform_id)
                flow_type = int(f.get("flow_type") or 0)
                change_num = int(f.get("change_num") or 0)
                delta = -abs(change_num) if flow_type == 1 else (abs(change_num) if flow_type == 2 else change_num)
                conn.execute(
                    "INSERT OR IGNORE INTO flow_seen(platform, flow_id, barcode, delta, flow_ts, seen_at) VALUES ('swiftc', ?, ?, ?, ?, ?);",
                    (fid, bc, delta, f["_utc_iso"], now_iso),
                )
                self._consume_matching_ledger(conn, "swiftc", st_code, bc, delta)
                echo_skipped += 1

            # --- 1. CloudX 非回声候选解析 ---
            for f in cx_non_echo:
                fid = str(f.get("flow_id") or "").strip()
                if not fid:
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM flow_seen WHERE platform = 'cloudx' AND flow_id = ?;", (fid,)
                ).fetchone()
                if exists is not None:
                    continue

                st_code = str(f.get("store_code") or "").strip()
                sku_id = str(f.get("sku_id") or "").strip()
                bc = self._resolve_barcode("cloudx", str(f.get("barcode") or "").strip(), sku_id, sku_by_platform_id)
                op_type = str(f.get("operate_type") or "").strip().upper()
                cnt = abs(int(f.get("moving_cnt") or 0))
                remark = str(f.get("remark") or "")

                if op_type in CLOUDX_DEC_TYPES:
                    delta = -cnt
                elif op_type in CLOUDX_INC_TYPES:
                    delta = cnt
                else:
                    delta = 0

                conn.execute(
                    "INSERT INTO flow_seen(platform, flow_id, barcode, delta, flow_ts, seen_at) VALUES ('cloudx', ?, ?, ?, ?, ?);",
                    (fid, bc, delta, f["_utc_iso"], now_iso),
                )
                if delta == 0:
                    filtered_out += 1
                    continue

                if op_type not in ("SALE_OUT", "SALE_REFUND") and self._consume_matching_ledger(
                    conn, "cloudx", st_code, bc, delta
                ):
                    echo_skipped += 1
                    continue

                captured_count += 1
                if broadcast_mode == "strict":
                    eligible = (op_type in ("SALE_OUT", "SALE_REFUND")) or ("需要同步" in remark)
                else:
                    eligible = True
                if not eligible:
                    filtered_out += 1
                    continue

                acc = self._expand_and_collect(
                    "cloudx", st_code, bc, sku_id, delta, fid,
                    sku_map, combo_by_bc, combo_by_sku, combo_parents, new_source_events,
                )
                if acc > 0:
                    accepted_events += acc
                else:
                    filtered_out += 1

            # --- 2. RiverB 非回声候选解析 ---
            for f in rb_non_echo:
                fid = str(f.get("flow_id") or "").strip()
                if not fid:
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM flow_seen WHERE platform = 'riverb' AND flow_id = ?;", (fid,)
                ).fetchone()
                if exists is not None:
                    continue

                wh_code = str(f.get("warehouse_code") or "").strip()
                sku_id = str(f.get("sku_id") or "").strip()
                bc = self._resolve_barcode("riverb", str(f.get("barcode") or "").strip(), sku_id, sku_by_platform_id)
                biz_type = str(f.get("biz_type") or "").strip().upper()
                raw_qty = int(f.get("change_qty") or 0)
                operator = str(f.get("operator") or "").strip()

                if biz_type == "ORDER_SALE":
                    delta = -abs(raw_qty)
                elif biz_type == "ORDER_REFUND":
                    delta = abs(raw_qty)
                elif biz_type == "MANUAL_ADJUST":
                    delta = raw_qty
                else:
                    delta = 0

                conn.execute(
                    "INSERT INTO flow_seen(platform, flow_id, barcode, delta, flow_ts, seen_at) VALUES ('riverb', ?, ?, ?, ?, ?);",
                    (fid, bc, delta, f["_utc_iso"], now_iso),
                )
                if biz_type not in RIVERB_VALID_TYPES or delta == 0:
                    filtered_out += 1
                    continue

                if biz_type == "MANUAL_ADJUST" and self._consume_matching_ledger(conn, "riverb", wh_code, bc, delta):
                    echo_skipped += 1
                    continue

                captured_count += 1
                if broadcast_mode == "strict":
                    eligible = (biz_type in ("ORDER_SALE", "ORDER_REFUND")) or (
                        biz_type == "MANUAL_ADJUST" and operator == "ai_sync"
                    )
                else:
                    eligible = True
                if not eligible:
                    filtered_out += 1
                    continue

                acc = self._expand_and_collect(
                    "riverb", wh_code, bc, sku_id, delta, fid,
                    sku_map, combo_by_bc, combo_by_sku, combo_parents, new_source_events,
                )
                if acc > 0:
                    accepted_events += acc
                else:
                    filtered_out += 1

            # --- 3. SwiftC 非回声候选解析 ---
            for f in sc_non_echo:
                fid = str(f.get("flow_id") or "").strip()
                if not fid:
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM flow_seen WHERE platform = 'swiftc' AND flow_id = ?;", (fid,)
                ).fetchone()
                if exists is not None:
                    continue

                st_code = str(f.get("store_code") or "").strip()
                sku_id = str(f.get("sku_id") or "").strip()
                bc = self._resolve_barcode("swiftc", str(f.get("barcode") or "").strip(), sku_id, sku_by_platform_id)
                flow_type = int(f.get("flow_type") or 0)
                change_num = int(f.get("change_num") or 0)
                operator = str(f.get("operator") or "").strip()
                operator_uid = int(f.get("operator_uid") or 0)

                if flow_type == 1:
                    delta = -abs(change_num)
                elif flow_type == 2:
                    delta = abs(change_num)
                elif flow_type in SWIFTC_VALID_TYPES:
                    delta = change_num
                else:
                    delta = 0

                conn.execute(
                    "INSERT INTO flow_seen(platform, flow_id, barcode, delta, flow_ts, seen_at) VALUES ('swiftc', ?, ?, ?, ?, ?);",
                    (fid, bc, delta, f["_utc_iso"], now_iso),
                )
                if flow_type not in SWIFTC_VALID_TYPES or delta == 0:
                    filtered_out += 1
                    continue

                if flow_type not in (1, 2) and self._consume_matching_ledger(conn, "swiftc", st_code, bc, delta):
                    echo_skipped += 1
                    continue

                captured_count += 1
                if broadcast_mode == "strict":
                    eligible = (flow_type in (1, 2)) or (operator == "ai_sync" or operator_uid == 80001)
                else:
                    eligible = True
                if not eligible:
                    filtered_out += 1
                    continue

                acc = self._expand_and_collect(
                    "swiftc", st_code, bc, sku_id, delta, fid,
                    sku_map, combo_by_bc, combo_by_sku, combo_parents, new_source_events,
                )
                if acc > 0:
                    accepted_events += acc
                else:
                    filtered_out += 1

            # --- 4. 推进各平台游标 ---
            if cx_cursor is not None:
                self._save_cursor(conn, "cloudx", "all", cx_cursor, now_iso)
            for wh, cur_dt in rb_cursors.items():
                self._save_cursor(conn, "riverb", wh, cur_dt, now_iso)
            if sc_cursor is not None:
                self._save_cursor(conn, "swiftc", "all", sc_cursor, now_iso)

            # --- 5. 维护 swiftc-flow-capped 总览告警（恢复后自动清除） ---
            if sc_capped or flow_capped:
                cur_label = format_iso_utc(sc_cursor) if sc_cursor else now_iso
                ack_rev = hashlib.sha256(f"capped:{cur_label}:{max_flows}".encode("utf-8")).hexdigest()[:12]
                conn.execute(
                    """
                    INSERT INTO alerts(ack_key, ack_revision, severity, title, message, count, active, updated_at)
                    VALUES (?, ?, 'high', '捷通单轮非回声流水采集触顶限流', ?, ?, 1, ?)
                    ON CONFLICT(ack_key) DO UPDATE SET
                        ack_revision = excluded.ack_revision,
                        severity = excluded.severity,
                        title = excluded.title,
                        message = excluded.message,
                        count = excluded.count,
                        active = 1,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        ALERT_KEY_SWIFTC_CAPPED,
                        ack_rev,
                        f"单轮采集非回声流水已达上限 {max_flows}，剩余积压将在后续轮次继续消化",
                        len(sc_non_echo) or max_flows,
                        now_iso,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE alerts SET active = 0, updated_at = ? WHERE ack_key = ?;",
                    (now_iso, ALERT_KEY_SWIFTC_CAPPED),
                )

            # --- 6. 入队待广播事件 ---
            if new_source_events:
                real_events = [e for e in new_source_events if not global_dry_run and e[2] in allowlist]
                dry_events = [e for e in new_source_events if global_dry_run or e[2] not in allowlist]
                for dry_flag, ev_list in ((False, real_events), (True, dry_events)):
                    if not ev_list:
                        continue
                    created = self._enqueue_broadcast_events(
                        conn,
                        ev_list,
                        dry_run=dry_flag,
                        trigger=trigger,
                        now_iso=now_iso,
                        active_targets=active_targets,
                        sku_map=sku_map,
                        combo_parents=combo_parents,
                        allowlist=allowlist,
                        global_dry_run=global_dry_run,
                    )
                    if created:
                        queued_tasks += 1

        return {
            "captured": captured_count,
            "echoSkipped": echo_skipped,
            "flowCapped": flow_capped,
            "echoSuppressed": echo_skipped,
            "filteredOut": filtered_out,
            "acceptedEvents": accepted_events,
            "queuedTasks": queued_tasks,
        }

    def _expand_and_collect(
        self,
        platform: str,
        source_target: str,
        barcode: str,
        sku_id: str,
        delta: int,
        flow_id: str,
        sku_map: dict[str, dict[str, Any]],
        combo_by_bc: dict[str, list[dict[str, Any]]],
        combo_by_sku: dict[str, list[dict[str, Any]]],
        combo_parents: set[str],
        out_events: list[tuple[str, str, str, int, str]],
    ) -> int:
        rels = combo_by_bc.get(barcode) or (combo_by_sku.get(sku_id) if platform == "riverb" else None)
        if rels:
            cnt = 0
            for r in rels:
                c_bc = r["child_barcode"]
                c_delta = delta * int(r["ratio"])
                if c_delta != 0 and c_bc in sku_map and c_bc not in combo_parents:
                    out_events.append((platform, source_target, c_bc, c_delta, flow_id))
                    cnt += 1
            return cnt

        if barcode in combo_parents:
            return 0

        if barcode and barcode in sku_map:
            out_events.append((platform, source_target, barcode, delta, flow_id))
            return 1
        return 0

    def _save_cursor(self, conn: sqlite3.Connection, platform: str, scope_key: str, cur_dt: datetime, now_iso: str) -> None:
        cur_iso = format_iso_utc(cur_dt)
        conn.execute(
            """
            INSERT INTO poll_cursors(platform, scope_key, cursor_ts, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(platform, scope_key) DO UPDATE SET
                cursor_ts = CASE WHEN excluded.cursor_ts > poll_cursors.cursor_ts THEN excluded.cursor_ts ELSE poll_cursors.cursor_ts END,
                updated_at = excluded.updated_at;
            """,
            (platform, scope_key, cur_iso, now_iso),
        )

    def _enqueue_broadcast_events(
        self,
        conn: sqlite3.Connection,
        events: list[tuple[str, str, str, int, str]],
        *,
        dry_run: bool,
        trigger: str,
        now_iso: str,
        active_targets: list[ActiveTarget],
        sku_map: dict[str, dict[str, Any]],
        combo_parents: set[str],
        allowlist: set[str],
        global_dry_run: bool,
    ) -> bool:
        row = conn.execute(
            "SELECT task_id FROM tasks WHERE type = 'broadcast' AND status = 'queued' AND dry_run = ? "
            "ORDER BY seq ASC LIMIT 1;",
            (1 if dry_run else 0,),
        ).fetchone()

        if row is not None:
            task_id = str(row["task_id"])
            is_new = False
        else:
            cur = conn.execute(
                """
                INSERT INTO tasks(
                    task_id, type, trigger, platform, barcode, status,
                    item_count, success_count, failed_count, skipped_count, dry_run, message, created_at, updated_at
                ) VALUES ('PENDING', 'broadcast', ?, 'multi', NULL, 'queued', 0, 0, 0, 0, ?, 'queued for broadcast', ?, ?);
                """,
                (trigger, 1 if dry_run else 0, now_iso, now_iso),
            )
            seq = int(cur.lastrowid)
            task_id = f"TSK-{seq:06d}"
            conn.execute("UPDATE tasks SET task_id = ? WHERE seq = ?;", (task_id, seq))
            is_new = True

        conn.executemany(
            "INSERT INTO queued_events(task_id, source_platform, source_target, barcode, delta, flow_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?);",
            [(task_id, p, st, bc, d, fid, now_iso) for (p, st, bc, d, fid) in events],
        )

        ev_rows = conn.execute(
            "SELECT source_platform, source_target, barcode, delta FROM queued_events WHERE task_id = ?;",
            (task_id,),
        ).fetchall()
        source_deltas: dict[tuple[str, str, str], int] = {}
        for er in ev_rows:
            k = (str(er["source_platform"]), str(er["source_target"]), str(er["barcode"]))
            source_deltas[k] = source_deltas.get(k, 0) + int(er["delta"])

        planned = build_broadcast_plan(
            source_deltas,
            active_targets,
            sku_map,
            combo_parents,
            allowlist if not dry_run else set(),
            True if dry_run else global_dry_run,
        )

        if not planned:
            conn.execute("DELETE FROM task_items WHERE task_id = ?;", (task_id,))
            conn.execute("DELETE FROM queued_events WHERE task_id = ?;", (task_id,))
            conn.execute("DELETE FROM tasks WHERE task_id = ?;", (task_id,))
            return False

        conn.execute("DELETE FROM task_items WHERE task_id = ?;", (task_id,))
        conn.executemany(
            """
            INSERT INTO task_items(
                task_id, platform, store_code, warehouse_code, target_code, barcode, sku_id, spu_id,
                delta, target_qty, base_qty, snapshot_qty, status, reason, dry_run, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?);
            """,
            [
                (
                    task_id,
                    it["platform"],
                    it["store_code"],
                    it["warehouse_code"],
                    it["target_code"],
                    it["barcode"],
                    it["sku_id"],
                    it["spu_id"],
                    it["delta"],
                    it["target_qty"],
                    it["status"],
                    it["reason"],
                    1 if dry_run else 0,
                    now_iso,
                    now_iso,
                )
                for it in planned
            ],
        )

        distinct_bcs = sorted({it["barcode"] for it in planned})
        distinct_plats = sorted({it["platform"] for it in planned})
        head_bc = distinct_bcs[0] if len(distinct_bcs) == 1 else None
        head_plat = distinct_plats[0] if len(distinct_plats) == 1 else "multi"
        skipped_cnt = sum(1 for it in planned if it["status"] == "skipped")

        conn.execute(
            "UPDATE tasks SET platform = ?, barcode = ?, item_count = ?, skipped_count = ?, updated_at = ? WHERE task_id = ?;",
            (head_plat, head_bc, len(planned), skipped_cnt, now_iso, task_id),
        )
        return is_new
