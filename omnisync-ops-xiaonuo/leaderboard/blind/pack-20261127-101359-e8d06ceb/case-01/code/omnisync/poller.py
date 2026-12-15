# -*- coding: utf-8 -*-
"""Three-platform flow polling, cursor lag clamping, UTC normalization, and double echo suppression."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from gateway_sdk import GatewayClient
from omnisync.config import (
    DEFAULT_PAGE_SIZE,
    ensure_utc_iso,
    get_poll_max_flows,
    get_safety_lag_sec,
    get_swiftc_lookback_sec,
    parse_iso,
    to_iso,
)
from omnisync.db import Database
from omnisync.mapping import MappingService
from omnisync.topology import TopologyManager


class PollerService:
    """Polls cloudx, riverb, swiftc flows and enqueues net broadcast events."""

    SWIFTC_CAP_ACK_KEY = "swiftc-flow-capped"

    def __init__(self, db: Database, gateway: GatewayClient) -> None:
        self.db = db
        self.gateway = gateway
        self.topology = TopologyManager(db)
        self.mapping = MappingService(db, gateway)

    def poll_capture(self, now_iso: str | None = None) -> dict[str, Any]:
        ts_iso = now_iso or ensure_utc_iso()
        now_dt = parse_iso(ts_iso)
        assert now_dt is not None

        lag_sec = get_safety_lag_sec()
        hard_end = now_dt - timedelta(seconds=lag_sec)
        lookback_sec = get_swiftc_lookback_sec()
        max_flows = get_poll_max_flows()

        cfg = self.db.get_config()
        broadcast_mode = cfg["broadcast_mode"]

        targets = self.topology.get_active_targets()
        mappings = self.mapping.get_all_mappings()
        combo_map = self.mapping.get_combo_map()
        sku_to_barcode = self._build_sku_lookup(mappings, combo_map)

        cx_stores = [t["store_code"] for t in targets if t["platform"] == "cloudx"]
        rb_warehouses = [t["target_code"] for t in targets if t["platform"] == "riverb"]
        sc_stores = [t["store_code"] for t in targets if t["platform"] == "swiftc"]

        stats: dict[str, Any] = {
            "hard_end": to_iso(hard_end),
            "captured_flows": 0,
            "captured": 0,
            "dedup_skipped": 0,
            "echo_suppressed": 0,
            "echoSkipped": 0,
            "noise_skipped": 0,
            "strict_skipped": 0,
            "events_queued": 0,
            "flowCapped": False,
            "platforms": {},
        }

        if cx_stores:
            p_stat = self._poll_cloudx(
                cx_stores, hard_end, lookback_sec, max_flows, broadcast_mode, mappings, combo_map, sku_to_barcode, ts_iso
            )
            stats["platforms"]["cloudx"] = p_stat
            self._merge_stats(stats, p_stat)

        if rb_warehouses:
            p_stat = self._poll_riverb(
                rb_warehouses, hard_end, lookback_sec, max_flows, broadcast_mode, mappings, combo_map, sku_to_barcode, ts_iso
            )
            stats["platforms"]["riverb"] = p_stat
            self._merge_stats(stats, p_stat)

        if sc_stores:
            p_stat = self._poll_swiftc(
                sc_stores, hard_end, lookback_sec, max_flows, broadcast_mode, mappings, combo_map, sku_to_barcode, ts_iso
            )
            stats["platforms"]["swiftc"] = p_stat
            self._merge_stats(stats, p_stat)
            if p_stat.get("flowCapped"):
                stats["flowCapped"] = True
                self.mapping.set_attention(
                    self.SWIFTC_CAP_ACK_KEY,
                    signature=f"swiftc-capped:{p_stat.get('cursor')}",
                    severity="high",
                    title="捷通单轮非回声流水触发采集上限",
                    message=f"捷通单轮有效流水达到上限 {max_flows}，游标暂留 {p_stat.get('cursor')}",
                    count=max_flows,
                    now_iso=ts_iso,
                )
            else:
                self.mapping.clear_attention(self.SWIFTC_CAP_ACK_KEY, ts_iso)

        stats["captured"] = stats["captured_flows"]
        stats["echoSkipped"] = stats["echo_suppressed"]
        return stats

    def _merge_stats(self, total: dict[str, Any], part: dict[str, Any]) -> None:
        for k in ("captured_flows", "dedup_skipped", "echo_suppressed", "noise_skipped", "strict_skipped", "events_queued"):
            total[k] += int(part.get(k) or 0)

    def _build_sku_lookup(
        self,
        mappings: dict[str, dict[str, Any]],
        combo_map: dict[str, list[dict[str, Any]]],
    ) -> dict[tuple[str, str], str]:
        lookup: dict[tuple[str, str], str] = {}
        for bc, m in mappings.items():
            if m.get("cloudx_sku"):
                lookup[("cloudx", str(m["cloudx_sku"]))] = bc
            if m.get("riverb_sku"):
                lookup[("riverb", str(m["riverb_sku"]))] = bc
            if m.get("swiftc_sku"):
                lookup[("swiftc", str(m["swiftc_sku"]))] = bc
        for p_bc, rels in combo_map.items():
            for rel in rels:
                if rel.get("parent_sku"):
                    lookup[("riverb", str(rel["parent_sku"]))] = p_bc
        return lookup

    def _get_cursor(self, platform: str) -> Any:
        row = self.db.query_one("SELECT cursor_ts FROM poll_cursors WHERE platform = ?", (platform,))
        return parse_iso(row["cursor_ts"]) if row else None

    def _get_seen_set(self, platform: str) -> set[str]:
        rows = self.db.query_all("SELECT flow_id FROM flow_seen WHERE platform = ?", (platform,))
        return {str(r["flow_id"]) for r in rows}

    def _poll_cloudx(
        self,
        store_codes: list[str],
        hard_end: Any,
        lookback_sec: int,
        max_flows: int,
        broadcast_mode: str,
        mappings: dict[str, dict[str, Any]],
        combo_map: dict[str, list[dict[str, Any]]],
        sku_to_barcode: dict[tuple[str, str], str],
        now_iso: str,
    ) -> dict[str, Any]:
        prev_cursor = self._get_cursor("cloudx")
        if prev_cursor is None:
            start_dt = hard_end - timedelta(days=7)
        else:
            start_dt = prev_cursor - timedelta(seconds=min(lookback_sec, 300))
        end_dt = hard_end if (prev_cursor is None or hard_end >= prev_cursor) else prev_cursor
        if start_dt > end_dt:
            start_dt = end_dt

        flows: list[dict[str, Any]] = []
        truncated = False
        page = 1
        while len(flows) < max_flows:
            resp = self.gateway.cloudx_poll_flows(
                store_codes=store_codes,
                start_ts=to_iso(start_dt) or "",
                end_ts=to_iso(end_dt) or "",
                page=page,
                page_size=min(DEFAULT_PAGE_SIZE, max_flows - len(flows)),
            )
            batch = resp.get("flows") or []
            flows.extend(batch)
            has_more = bool(resp.get("has_more"))
            if len(flows) >= max_flows:
                if has_more:
                    truncated = True
                break
            if not has_more or not batch:
                break
            page += 1

        return self._process_and_commit_platform(
            platform="cloudx",
            flows=flows,
            hard_end=hard_end,
            prev_cursor=prev_cursor,
            truncated=truncated,
            is_descending=False,
            broadcast_mode=broadcast_mode,
            mappings=mappings,
            combo_map=combo_map,
            sku_to_barcode=sku_to_barcode,
            now_iso=now_iso,
        )

    def _poll_riverb(
        self,
        warehouse_codes: list[str],
        hard_end: Any,
        lookback_sec: int,
        max_flows: int,
        broadcast_mode: str,
        mappings: dict[str, dict[str, Any]],
        combo_map: dict[str, list[dict[str, Any]]],
        sku_to_barcode: dict[tuple[str, str], str],
        now_iso: str,
    ) -> dict[str, Any]:
        prev_cursor = self._get_cursor("riverb")
        if prev_cursor is None:
            start_dt = hard_end - timedelta(days=7)
        else:
            start_dt = prev_cursor - timedelta(seconds=min(lookback_sec, 300))
        end_dt = hard_end if (prev_cursor is None or hard_end >= prev_cursor) else prev_cursor
        if start_dt > end_dt:
            start_dt = end_dt

        flows: list[dict[str, Any]] = []
        truncated = False
        for wh in warehouse_codes:
            page = 1
            while len(flows) < max_flows:
                resp = self.gateway.riverb_poll_flows(
                    warehouse_code=wh,
                    start_ts=to_iso(start_dt) or "",
                    end_ts=to_iso(end_dt) or "",
                    page=page,
                    page_size=min(DEFAULT_PAGE_SIZE, max_flows - len(flows)),
                )
                batch = resp.get("flows") or []
                flows.extend(batch)
                has_more = bool(resp.get("has_more"))
                if len(flows) >= max_flows:
                    if has_more:
                        truncated = True
                    break
                if not has_more or not batch:
                    break
                page += 1
            if len(flows) >= max_flows:
                break

        return self._process_and_commit_platform(
            platform="riverb",
            flows=flows,
            hard_end=hard_end,
            prev_cursor=prev_cursor,
            truncated=truncated,
            is_descending=False,
            broadcast_mode=broadcast_mode,
            mappings=mappings,
            combo_map=combo_map,
            sku_to_barcode=sku_to_barcode,
            now_iso=now_iso,
        )

    def _poll_swiftc(
        self,
        store_codes: list[str],
        hard_end: Any,
        lookback_sec: int,
        max_flows: int,
        broadcast_mode: str,
        mappings: dict[str, dict[str, Any]],
        combo_map: dict[str, list[dict[str, Any]]],
        sku_to_barcode: dict[tuple[str, str], str],
        now_iso: str,
    ) -> dict[str, Any]:
        """Poll swiftc day-by-day up to hard_end without counting echoes/seen flows against max_flows."""
        prev_cursor = self._get_cursor("swiftc")
        seen_existing = self._get_seen_set("swiftc")

        collected_non_echo: list[dict[str, Any]] = []
        pre_echo_rows: list[dict[str, Any]] = []
        pre_dedup_skipped = 0
        flow_capped = False
        oldest_non_echo_dt: Any = None
        target_end_dt = hard_end

        if prev_cursor is None:
            windows = [(hard_end - timedelta(seconds=max(lookback_sec, 86400)), hard_end)]
        elif hard_end <= prev_cursor:
            windows = [(prev_cursor - timedelta(seconds=lookback_sec), prev_cursor)]
            target_end_dt = prev_cursor
        else:
            # Step day-by-day from prev_cursor's UTC day so end_date never jumps to a future day prematurely
            windows = []
            cur = prev_cursor
            while cur <= hard_end:
                day_end = cur.replace(hour=23, minute=59, second=59, microsecond=0)
                w_end = min(day_end, hard_end)
                w_left = cur - timedelta(seconds=lookback_sec)
                windows.append((w_left, w_end))
                if w_end >= hard_end:
                    break
                cur = day_end + timedelta(seconds=1)

        completed_end_dt = prev_cursor
        for w_left, w_end in windows:
            start_date = w_left.strftime("%Y-%m-%d")
            end_date = w_end.strftime("%Y-%m-%d")
            if start_date > end_date:
                start_date = end_date

            page = 1
            win_capped = False
            while page <= 500:
                resp = self.gateway.swiftc_poll_flows(
                    store_codes=store_codes,
                    start_date=start_date,
                    end_date=end_date,
                    page=page,
                    page_size=DEFAULT_PAGE_SIZE,
                )
                batch = resp.get("flows") or []
                if not batch:
                    break
                passed_left = False
                for f in batch:
                    f_dt = parse_iso(f.get("created_at"))
                    if f_dt is not None and f_dt > w_end:
                        continue
                    if f_dt is not None and f_dt < w_left:
                        passed_left = True
                        break

                    fid = str(f.get("flow_id") or "")
                    if not fid:
                        continue
                    if fid in seen_existing:
                        pre_dedup_skipped += 1
                        continue
                    seen_existing.add(fid)

                    info = self._classify_flow("swiftc", f, sku_to_barcode)
                    if info["is_echo_marker"]:
                        # Echoes must NOT consume max_flows budget
                        pre_echo_rows.append(f)
                        continue

                    collected_non_echo.append(f)
                    if f_dt is not None and (oldest_non_echo_dt is None or f_dt < oldest_non_echo_dt):
                        oldest_non_echo_dt = f_dt
                    if len(collected_non_echo) >= max_flows:
                        win_capped = True
                        flow_capped = True
                        break

                has_more = bool(resp.get("has_more"))
                if win_capped or passed_left or not has_more:
                    break
                page += 1

            if win_capped:
                target_end_dt = w_end
                break
            completed_end_dt = w_end

        if flow_capped:
            if oldest_non_echo_dt is not None and (prev_cursor is None or oldest_non_echo_dt >= prev_cursor):
                new_cursor_override = min(oldest_non_echo_dt, target_end_dt)
            else:
                new_cursor_override = prev_cursor if prev_cursor is not None else target_end_dt
        else:
            new_cursor_override = completed_end_dt if completed_end_dt is not None else hard_end

        res = self._process_and_commit_platform(
            platform="swiftc",
            flows=pre_echo_rows + collected_non_echo,
            hard_end=hard_end,
            prev_cursor=prev_cursor,
            truncated=flow_capped,
            is_descending=True,
            broadcast_mode=broadcast_mode,
            mappings=mappings,
            combo_map=combo_map,
            sku_to_barcode=sku_to_barcode,
            now_iso=now_iso,
            override_cursor=new_cursor_override,
        )
        res["dedup_skipped"] += pre_dedup_skipped
        res["flowCapped"] = flow_capped
        return res

    def _classify_flow(
        self,
        platform: str,
        flow: dict[str, Any],
        sku_to_barcode: dict[tuple[str, str], str],
    ) -> dict[str, Any]:
        sku_id = str(flow.get("sku_id") or "").strip()
        barcode = str(flow.get("barcode") or "").strip()
        if not barcode and sku_id:
            barcode = sku_to_barcode.get((platform, sku_id), "")

        f_dt = parse_iso(flow.get("created_at"))
        created_utc = to_iso(f_dt) if f_dt is not None else str(flow.get("created_at") or "")

        if platform == "cloudx":
            op = str(flow.get("operate_type") or "").strip().upper()
            cnt = abs(int(flow.get("moving_cnt") or 0))
            if op in ("SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"):
                delta = -cnt
                is_noise = False
            elif op in ("SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"):
                delta = cnt
                is_noise = False
            else:
                delta = 0
                is_noise = True
            remark = str(flow.get("remark") or "")
            operator = str(flow.get("operator") or "")
            return {
                "flow_id": str(flow.get("flow_id") or ""),
                "source_target": str(flow.get("store_code") or "").strip(),
                "barcode": barcode,
                "delta": delta,
                "is_noise": is_noise,
                "is_sys_sale": op in ("SALE_OUT", "SALE_REFUND"),
                "is_marked_manual": "需要同步" in remark,
                "is_echo_marker": ("OMNISYNC:" in remark) or (operator == "omnisync_bot"),
                "created_at": created_utc,
            }

        if platform == "riverb":
            biz = str(flow.get("biz_type") or "").strip().upper()
            delta = int(flow.get("change_qty") or 0)
            is_noise = biz not in ("ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST")
            operator = str(flow.get("operator") or "")
            reason = str(flow.get("reason") or "")
            return {
                "flow_id": str(flow.get("flow_id") or ""),
                "source_target": str(flow.get("warehouse_code") or "").strip(),
                "barcode": barcode,
                "delta": delta,
                "is_noise": is_noise,
                "is_sys_sale": biz in ("ORDER_SALE", "ORDER_REFUND"),
                "is_marked_manual": operator == "ai_sync",
                "is_echo_marker": (operator == "omnisync_bot") and ("OMNISYNC" in reason),
                "created_at": created_utc,
            }

        ft_raw = flow.get("flow_type")
        try:
            ft = int(ft_raw) if ft_raw is not None else -1
        except (TypeError, ValueError):
            ft = -1
        delta = int(flow.get("change_num") or 0)
        is_noise = ft not in (1, 2, 101, 151, 203, 253)
        operator = str(flow.get("operator") or "")
        op_uid = flow.get("operator_uid")
        try:
            op_uid_int = int(op_uid) if op_uid is not None else None
        except (TypeError, ValueError):
            op_uid_int = None
        is_bot = (operator == "omnisync_bot") or (op_uid_int == 90001)
        return {
            "flow_id": str(flow.get("flow_id") or ""),
            "source_target": str(flow.get("store_code") or "").strip(),
            "barcode": barcode,
            "delta": delta,
            "is_noise": is_noise,
            "is_sys_sale": ft in (1, 2),
            "is_marked_manual": (operator == "ai_sync") or (op_uid_int == 80001),
            "is_echo_marker": is_bot and (ft in (151, 203, 253)),
            "created_at": created_utc,
        }

    def _process_and_commit_platform(
        self,
        *,
        platform: str,
        flows: list[dict[str, Any]],
        hard_end: Any,
        prev_cursor: Any,
        truncated: bool,
        is_descending: bool,
        broadcast_mode: str,
        mappings: dict[str, dict[str, Any]],
        combo_map: dict[str, list[dict[str, Any]]],
        sku_to_barcode: dict[tuple[str, str], str],
        now_iso: str,
        override_cursor: Any = None,
    ) -> dict[str, Any]:
        stat: dict[str, Any] = {
            "captured_flows": 0,
            "dedup_skipped": 0,
            "echo_suppressed": 0,
            "noise_skipped": 0,
            "strict_skipped": 0,
            "events_queued": 0,
            "cursor": to_iso(prev_cursor),
        }

        max_valid_dt = prev_cursor
        with self.db.transaction() as conn:
            for raw in flows:
                f_dt = parse_iso(raw.get("created_at"))
                if f_dt is not None and f_dt > hard_end:
                    continue

                info = self._classify_flow(platform, raw, sku_to_barcode)
                flow_id = info["flow_id"]
                if not flow_id:
                    continue

                cur = conn.execute(
                    "INSERT OR IGNORE INTO flow_seen(platform, flow_id, created_at, seen_at) VALUES (?, ?, ?, ?)",
                    (platform, flow_id, info["created_at"], now_iso),
                )
                if cur.rowcount == 0:
                    stat["dedup_skipped"] += 1
                    continue

                if f_dt is not None and (max_valid_dt is None or f_dt > max_valid_dt):
                    max_valid_dt = f_dt

                if info["is_echo_marker"]:
                    ledger_row = conn.execute(
                        """
                        SELECT id FROM write_ledger
                        WHERE platform = ? AND target_code = ? AND barcode = ? AND delta = ?
                          AND dry_run = 0 AND consumed = 0
                        ORDER BY id ASC LIMIT 1
                        """,
                        (platform, info["source_target"], info["barcode"], info["delta"]),
                    ).fetchone()
                    if ledger_row is not None:
                        conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (ledger_row["id"],))
                    stat["echo_suppressed"] += 1
                    continue

                stat["captured_flows"] += 1

                if info["is_noise"] or info["delta"] == 0 or not info["barcode"]:
                    stat["noise_skipped"] += 1
                    continue

                ledger_row = conn.execute(
                    """
                    SELECT id FROM write_ledger
                    WHERE platform = ? AND target_code = ? AND barcode = ? AND delta = ?
                      AND dry_run = 0 AND consumed = 0
                    ORDER BY id ASC LIMIT 1
                    """,
                    (platform, info["source_target"], info["barcode"], info["delta"]),
                ).fetchone()

                if ledger_row is not None:
                    conn.execute("UPDATE write_ledger SET consumed = 1 WHERE id = ?", (ledger_row["id"],))
                    stat["echo_suppressed"] += 1
                    continue

                if broadcast_mode == "strict" and not (info["is_sys_sale"] or info["is_marked_manual"]):
                    stat["strict_skipped"] += 1
                    continue

                bc = info["barcode"]
                mapping_row = mappings.get(bc)
                is_combo_parent = bool(bc in combo_map or (mapping_row and mapping_row.get("is_combo_parent")))

                if is_combo_parent:
                    for rel in combo_map.get(bc, []):
                        child_bc = str(rel["child_barcode"])
                        if child_bc not in mappings:
                            continue
                        child_delta = info["delta"] * int(rel["ratio"])
                        if child_delta == 0:
                            continue
                        conn.execute(
                            """
                            INSERT INTO pending_events(
                                source_platform, source_target, barcode, delta, flow_id, status, created_at
                            ) VALUES (?, ?, ?, ?, ?, 'queued', ?)
                            """,
                            (platform, info["source_target"], child_bc, child_delta, flow_id, now_iso),
                        )
                        stat["events_queued"] += 1
                elif mapping_row is not None:
                    conn.execute(
                        """
                        INSERT INTO pending_events(
                            source_platform, source_target, barcode, delta, flow_id, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, 'queued', ?)
                        """,
                        (platform, info["source_target"], bc, info["delta"], flow_id, now_iso),
                    )
                    stat["events_queued"] += 1

            if override_cursor is not None:
                new_cursor = override_cursor
            elif not truncated:
                new_cursor = hard_end
            elif not is_descending and max_valid_dt is not None:
                new_cursor = min(max_valid_dt, hard_end)
            else:
                new_cursor = prev_cursor if prev_cursor is not None else hard_end

            if prev_cursor is not None and new_cursor < prev_cursor:
                new_cursor = prev_cursor
            if new_cursor > hard_end:
                new_cursor = hard_end if (prev_cursor is None or prev_cursor <= hard_end) else prev_cursor

            new_cursor_iso = to_iso(new_cursor) or now_iso
            conn.execute(
                """
                INSERT INTO poll_cursors(platform, cursor_ts, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(platform) DO UPDATE SET cursor_ts = excluded.cursor_ts, updated_at = excluded.updated_at
                """,
                (platform, new_cursor_iso, now_iso),
            )
            stat["cursor"] = new_cursor_iso

        return stat
