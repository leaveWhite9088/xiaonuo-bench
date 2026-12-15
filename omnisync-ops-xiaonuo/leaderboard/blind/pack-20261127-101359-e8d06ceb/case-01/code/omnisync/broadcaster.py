# -*- coding: utf-8 -*-
"""Broadcaster job: net-delta aggregation, source exclusion, platform pruning, and batched execution."""
from __future__ import annotations

import threading
import time
from typing import Any

from gateway_sdk import GatewayClient
from omnisync.config import ensure_utc_iso
from omnisync.db import Database
from omnisync.mapping import MappingService
from omnisync.topology import TopologyManager
from omnisync.writer import BatchWriter, compute_task_item_stats, recompute_task_summary


class BroadcasterService:
    """Consumes queued pending_events and broadcasts net deltas to active targets."""

    def __init__(self, db: Database, gateway: GatewayClient, *, role: str = "prod") -> None:
        self.db = db
        self.gateway = gateway
        self.role = (role or "prod").strip().lower()
        self.topology = TopologyManager(db)
        self.mapping = MappingService(db, gateway)
        self.writer = BatchWriter(db, gateway, role=self.role)
        self._run_lock = threading.Lock()

    def recover_interrupted(self, now_iso: str | None = None) -> list[int]:
        ts = now_iso or ensure_utc_iso()
        recovered_ids: list[int] = []
        with self._run_lock:
            rows = self.db.query_all(
                "SELECT DISTINCT task_id FROM task_items WHERE status IN ('sending', 'queued') ORDER BY task_id ASC"
            )
            for r in rows:
                tid = int(r["task_id"])
                self.writer.retry_or_recover_task(tid, ts, include_sending=True)
                recovered_ids.append(tid)
        return recovered_ids

    def run(
        self,
        *,
        trigger: str = "manual",
        budget_sec: float | None = None,
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        ts = now_iso or ensure_utc_iso()
        t_start = time.monotonic()

        with self._run_lock:
            interrupted = self.db.query_all(
                "SELECT DISTINCT task_id FROM task_items WHERE status IN ('sending', 'queued') ORDER BY task_id ASC"
            )
            for r in interrupted:
                self.writer.retry_or_recover_task(int(r["task_id"]), ts, include_sending=True)

            cfg = self.db.get_config()
            eff_dry_global = bool(cfg["dry_run"]) or (self.role == "dev")
            allowlist = self.db.get_allowlist_set()
            targets = self.topology.get_active_targets()
            mappings = self.mapping.get_all_mappings()
            combo_map = self.mapping.get_combo_map()

            task_id: int | None = None
            queued_by_target: dict[tuple[str, str], list[dict[str, Any]]] = {}

            with self.db.transaction() as conn:
                events = conn.execute(
                    "SELECT * FROM pending_events WHERE status = 'queued' ORDER BY event_id ASC"
                ).fetchall()
                if not events:
                    return {
                        "task_id": None,
                        "events_consumed": 0,
                        "item_count": 0,
                        "success_count": 0,
                        "failed_count": 0,
                        "skipped_count": 0,
                        "written": 0,
                        "dry": 0,
                        "failed": 0,
                        "skipped": 0,
                        "batchSkipped": 0,
                        "status": "skipped",
                    }

                net_deltas: dict[tuple[str, str, str], int] = {}
                unmapped_skips: set[tuple[str, str, str]] = set()
                target_info: dict[tuple[str, str], dict[str, Any]] = {
                    (t["platform"], t["target_code"]): t for t in targets
                }

                for ev in events:
                    src_plat = str(ev["source_platform"])
                    src_target = str(ev["source_target"])
                    bc = str(ev["barcode"])
                    delta = int(ev["delta"])
                    m = mappings.get(bc)
                    if not m:
                        continue
                    if bc in combo_map or m.get("is_combo_parent"):
                        continue

                    for (t_plat, t_code), t in target_info.items():
                        if (t_plat, t_code) == (src_plat, src_target):
                            continue
                        sku_id = self._sku_for_platform(m, t_plat)
                        if not sku_id:
                            unmapped_skips.add((t_plat, t_code, bc))
                            continue
                        key = (t_plat, t_code, bc)
                        net_deltas[key] = net_deltas.get(key, 0) + delta

                all_bcs = sorted({bc for (_, _, bc) in net_deltas.keys()} | {bc for (_, _, bc) in unmapped_skips})
                all_plats = sorted({p for (p, _, _) in net_deltas.keys()} | {p for (p, _, _) in unmapped_skips})
                hdr_bc = all_bcs[0] if len(all_bcs) == 1 else ""
                hdr_plat = all_plats[0] if len(all_plats) == 1 else ("multi" if all_plats else "none")

                cur_task = conn.execute(
                    """
                    INSERT INTO tasks(type, trigger, platform, barcode, status, dry_run, message, created_at, updated_at)
                    VALUES ('broadcast', ?, ?, ?, 'queued', ?, '', ?, ?)
                    """,
                    (trigger, hdr_plat, hdr_bc, 1 if eff_dry_global else 0, ts, ts),
                )
                task_id = int(cur_task.lastrowid)

                for (t_plat, t_code, bc) in sorted(unmapped_skips):
                    t = target_info[(t_plat, t_code)]
                    is_dry = 1 if (eff_dry_global or bc not in allowlist) else 0
                    conn.execute(
                        """
                        INSERT INTO task_items(
                            task_id, platform, store_code, warehouse_code, barcode,
                            sku_id, spu_id, delta, status, reason, dry_run, updated_at
                        ) VALUES (?, ?, ?, ?, ?, '', '', 0, 'skipped', 'unmapped_on_platform', ?, ?)
                        """,
                        (task_id, t_plat, t["store_code"], t["warehouse_code"], bc, is_dry, ts),
                    )

                for (t_plat, t_code, bc), net_delta in sorted(net_deltas.items()):
                    t = target_info[(t_plat, t_code)]
                    m = mappings[bc]
                    sku_id = self._sku_for_platform(m, t_plat)
                    spu_id = str(m.get("swiftc_spu") or "") if t_plat == "swiftc" else ""
                    is_dry = 1 if (eff_dry_global or bc not in allowlist) else 0

                    if net_delta == 0:
                        conn.execute(
                            """
                            INSERT INTO task_items(
                                task_id, platform, store_code, warehouse_code, barcode,
                                sku_id, spu_id, delta, status, reason, dry_run, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'skipped', 'net_delta_zero', ?, ?)
                            """,
                            (task_id, t_plat, t["store_code"], t["warehouse_code"], bc, sku_id, spu_id, is_dry, ts),
                        )
                        continue

                    cur_item = conn.execute(
                        """
                        INSERT INTO task_items(
                            task_id, platform, store_code, warehouse_code, barcode,
                            sku_id, spu_id, delta, status, reason, dry_run, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', '', ?, ?)
                        """,
                        (task_id, t_plat, t["store_code"], t["warehouse_code"], bc, sku_id, spu_id, net_delta, is_dry, ts),
                    )
                    item_dict = {
                        "item_id": int(cur_item.lastrowid),
                        "task_id": task_id,
                        "platform": t_plat,
                        "store_code": t["store_code"],
                        "warehouse_code": t["warehouse_code"],
                        "barcode": bc,
                        "sku_id": sku_id,
                        "spu_id": spu_id,
                        "delta": net_delta,
                        "dry_run": is_dry,
                    }
                    queued_by_target.setdefault((t_plat, t_code), []).append(item_dict)

                ev_ids = [int(e["event_id"]) for e in events]
                placeholders = ",".join("?" for _ in ev_ids)
                conn.execute(
                    f"UPDATE pending_events SET status = 'dispatched', task_id = ? WHERE event_id IN ({placeholders})",
                    (task_id, *ev_ids),
                )
                events_consumed = len(ev_ids)

            assert task_id is not None
            for (t_plat, t_code), grp_items in queued_by_target.items():
                if budget_sec is not None and (time.monotonic() - t_start) > budget_sec:
                    self.writer._mark_items_failed(grp_items, "budget_exceeded", unknown_receipt=False, now_iso=ts)
                    continue
                self.writer.execute_target_batch(
                    task_id=task_id,
                    platform=t_plat,
                    target_code=t_code,
                    items=grp_items,
                    mode="broadcast",
                    now_iso=ts,
                )

            with self.db.transaction() as conn:
                summary = recompute_task_summary(conn, task_id, ts)
                item_stats = compute_task_item_stats(conn, task_id)
            summary.update(item_stats)
            summary["events_consumed"] = events_consumed
            return summary

    def _sku_for_platform(self, mapping_row: dict[str, Any], platform: str) -> str:
        if platform == "riverb":
            return str(mapping_row.get("riverb_sku") or "")
        if platform == "swiftc":
            return str(mapping_row.get("swiftc_sku") or "")
        if platform == "cloudx":
            return str(mapping_row.get("cloudx_sku") or "")
        return ""
