# -*- coding: utf-8 -*-
"""Nightly full calibration with drift reread protection, bounded retries, batch filtering, and budget control."""
from __future__ import annotations

from decimal import Decimal
import threading
import time
from typing import Any

from gateway_sdk import GatewayClient, GatewayError
from omnisync.config import ensure_utc_iso
from omnisync.db import Database
from omnisync.mapping import MappingService
from omnisync.topology import TopologyManager
from omnisync.writer import (
    BatchWriter,
    RereadExhaustedError,
    _to_decimal,
    clamp_and_round_riverb_qty,
    compute_task_item_stats,
    is_batch_flag,
    recompute_task_summary,
)


class CalibrationService:
    """Aligns active targets against the single riverb base warehouse with drift & budget protection."""

    def __init__(self, db: Database, gateway: GatewayClient, *, role: str = "prod") -> None:
        self.db = db
        self.gateway = gateway
        self.role = (role or "prod").strip().lower()
        self.topology = TopologyManager(db)
        self.mapping = MappingService(db, gateway)
        self.writer = BatchWriter(db, gateway, role=self.role)
        self._run_lock = threading.Lock()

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
            base = self.topology.get_base_target()
            base_target = base["target_code"]
            base_resp = self.gateway.riverb_export_warehouse_stock(base_target)
            base_items = base_resp.get("items") or []

            base_by_bc: dict[str, Decimal] = {}
            base_by_sku: dict[str, Decimal] = {}
            for it in base_items:
                try:
                    qty_dec = _to_decimal(it.get("qty"))
                except ValueError:
                    continue
                if it.get("barcode"):
                    base_by_bc[str(it["barcode"])] = qty_dec
                if it.get("sku_id"):
                    base_by_sku[str(it["sku_id"])] = qty_dec

            cfg = self.db.get_config()
            eff_dry_global = bool(cfg["dry_run"]) or (self.role == "dev")
            allowlist = self.db.get_allowlist_set()
            mappings = self.mapping.get_all_mappings()
            combo_map = self.mapping.get_combo_map()
            targets = self.topology.get_active_targets()

            cal_skus: list[dict[str, Any]] = []
            base_missing = 0
            for bc, m in sorted(mappings.items()):
                if not m.get("riverb_sku"):
                    continue
                if m.get("is_combo_parent") or bc in combo_map:
                    continue
                base_qty = base_by_bc.get(bc)
                if base_qty is None:
                    base_qty = base_by_sku.get(str(m["riverb_sku"]).strip())
                if base_qty is None:
                    base_missing += 1
                    continue
                cal_skus.append({"barcode": bc, "mapping": m, "base_qty": base_qty})

            other_targets = [
                t for t in targets if not (t["platform"] == "riverb" and t["target_code"] == base_target)
            ]

            with self.db.transaction() as conn:
                all_plats = sorted({t["platform"] for t in other_targets})
                hdr_plat = all_plats[0] if len(all_plats) == 1 else ("multi" if all_plats else "none")
                hdr_bc = cal_skus[0]["barcode"] if len(cal_skus) == 1 else ""
                cur_task = conn.execute(
                    """
                    INSERT INTO tasks(type, trigger, platform, barcode, status, dry_run, message, created_at, updated_at)
                    VALUES ('calibration', ?, ?, ?, 'queued', ?, '', ?, ?)
                    """,
                    (trigger, hdr_plat, hdr_bc, 1 if eff_dry_global else 0, ts, ts),
                )
                task_id = int(cur_task.lastrowid)

            reread_retried = 0
            reread_retry_ok = 0
            unrun = 0
            budget_hit = False

            for idx, t in enumerate(other_targets):
                if budget_sec is not None and (time.monotonic() - t_start) >= float(budget_sec):
                    budget_hit = True
                    unrun = len(other_targets) - idx
                    break
                r_stat = self._calibrate_target(
                    task_id=task_id,
                    target=t,
                    cal_skus=cal_skus,
                    dry_global=eff_dry_global,
                    allowlist=allowlist,
                    now_iso=ts,
                )
                reread_retried += r_stat.get("rereadRetried", 0)
                reread_retry_ok += r_stat.get("rereadRetryOk", 0)

            with self.db.transaction() as conn:
                summary = recompute_task_summary(conn, task_id, ts)
                item_stats = compute_task_item_stats(conn, task_id)
            summary.update(item_stats)
            summary["baseMissing"] = base_missing
            summary["rereadRetried"] = reread_retried
            summary["rereadRetryOk"] = reread_retry_ok
            summary["unrun"] = unrun
            summary["budgetHit"] = budget_hit
            return summary

    def _calibrate_target(
        self,
        *,
        task_id: int,
        target: dict[str, Any],
        cal_skus: list[dict[str, Any]],
        dry_global: bool,
        allowlist: set[str],
        now_iso: str,
    ) -> dict[str, int]:
        plat = target["platform"]
        t_code = target["target_code"]
        store_code = target["store_code"]
        wh_code = target["warehouse_code"]

        mapped_items: list[dict[str, Any]] = []
        skipped_rows: list[tuple[str, str, str, int, str]] = []

        for entry in cal_skus:
            bc = entry["barcode"]
            m = entry["mapping"]
            base_qty = entry["base_qty"]
            sku_id = self._sku_for_platform(m, plat)
            if not sku_id:
                skipped_rows.append((bc, "", "", 1 if (dry_global or bc not in allowlist) else 0, "unmapped_on_platform"))
                continue
            spu_id = str(m.get("swiftc_spu") or "") if plat == "swiftc" else ""
            is_dry = 1 if (dry_global or bc not in allowlist) else 0
            mapped_items.append(
                {
                    "barcode": bc,
                    "sku_id": sku_id,
                    "spu_id": spu_id,
                    "base_qty": base_qty,
                    "dry_run": is_dry,
                }
            )

        with self.db.transaction() as conn:
            for bc, sku_id, spu_id, is_dry, reason in skipped_rows:
                conn.execute(
                    """
                    INSERT INTO task_items(
                        task_id, platform, store_code, warehouse_code, barcode,
                        sku_id, spu_id, delta, status, reason, dry_run, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'skipped', ?, ?, ?)
                    """,
                    (task_id, plat, store_code, wh_code, bc, sku_id, spu_id, reason, is_dry, now_iso),
                )

        if not mapped_items:
            return {"rereadRetried": 0, "rereadRetryOk": 0}

        if plat == "cloudx":
            created_items = self._insert_queued_items(task_id, target, mapped_items, now_iso)
            return self.writer.execute_target_batch(
                task_id=task_id,
                platform="cloudx",
                target_code=t_code,
                items=created_items,
                mode="calibration",
                now_iso=now_iso,
            )

        if plat == "swiftc":
            sku_list = [m["sku_id"] for m in mapped_items]
            found, failed_skus, r_ret, r_ok = self.writer._read_swiftc_with_bisect(t_code, sku_list)
            need_write: list[dict[str, Any]] = []
            with self.db.transaction() as conn:
                for it in mapped_items:
                    sku_id = it["sku_id"]
                    if sku_id in failed_skus:
                        conn.execute(
                            """
                            INSERT INTO task_items(
                                task_id, platform, store_code, warehouse_code, barcode,
                                sku_id, spu_id, delta, status, reason, dry_run, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'failed', ?, ?, ?)
                            """,
                            (task_id, plat, store_code, wh_code, it["barcode"], sku_id, it["spu_id"], failed_skus[sku_id], it["dry_run"], now_iso),
                        )
                        continue
                    if sku_id not in found:
                        conn.execute(
                            """
                            INSERT INTO task_items(
                                task_id, platform, store_code, warehouse_code, barcode,
                                sku_id, spu_id, delta, status, reason, dry_run, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'skipped', 'no_store_archive', ?, ?)
                            """,
                            (task_id, plat, store_code, wh_code, it["barcode"], sku_id, it["spu_id"], it["dry_run"], now_iso),
                        )
                        continue
                    snap_qty = int(round(float(found[sku_id]["qty"])))
                    base_int = int(round(float(it["base_qty"])))
                    if snap_qty == base_int:
                        conn.execute(
                            """
                            INSERT INTO task_items(
                                task_id, platform, store_code, warehouse_code, barcode,
                                sku_id, spu_id, delta, target_qty, pre_qty, status, reason, dry_run, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'skipped', 'already_aligned', ?, ?)
                            """,
                            (task_id, plat, store_code, wh_code, it["barcode"], sku_id, it["spu_id"], base_int, snap_qty, it["dry_run"], now_iso),
                        )
                        continue
                    c = dict(it)
                    c["snapshot_cur"] = snap_qty
                    need_write.append(c)
            if not need_write:
                return {"rereadRetried": r_ret, "rereadRetryOk": r_ok}
            created_items = self._insert_queued_items(task_id, target, need_write, now_iso)
            w_stat = self.writer.execute_target_batch(
                task_id=task_id,
                platform="swiftc",
                target_code=t_code,
                items=created_items,
                mode="calibration",
                now_iso=now_iso,
            )
            return {
                "rereadRetried": r_ret + w_stat.get("rereadRetried", 0),
                "rereadRetryOk": r_ok + w_stat.get("rereadRetryOk", 0),
            }

        # riverb: initial export snapshot -> dynamic batch filter -> decimal comparison -> reread before write
        snap_retried = 0
        snap_retry_ok = 0
        try:
            snap_resp, snap_retried, snap_retry_ok = self.writer._reread_with_retry(
                lambda: self.gateway.riverb_export_warehouse_stock(t_code)
            )
        except RereadExhaustedError as rexc:
            e = rexc.error
            failed_items = self._insert_queued_items(task_id, target, mapped_items, now_iso)
            self.writer._mark_items_failed(
                failed_items,
                f"snapshot_failed:{e.status}:{e.message}",
                unknown_receipt=False,
                now_iso=now_iso,
            )
            return {"rereadRetried": rexc.retries, "rereadRetryOk": 0}

        rec_by_sku = {str(r["sku_id"]): r for r in (snap_resp.get("items") or []) if r.get("sku_id")}
        need_write = []
        with self.db.transaction() as conn:
            for it in mapped_items:
                sku_id = it["sku_id"]
                if sku_id not in rec_by_sku:
                    conn.execute(
                        """
                        INSERT INTO task_items(
                            task_id, platform, store_code, warehouse_code, barcode,
                            sku_id, spu_id, delta, status, reason, dry_run, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'skipped', 'no_warehouse_archive', ?, ?)
                        """,
                        (task_id, plat, store_code, wh_code, it["barcode"], sku_id, it["spu_id"], it["dry_run"], now_iso),
                    )
                    continue
                rec = rec_by_sku[sku_id]
                if is_batch_flag(rec.get("is_batch_managed")):
                    conn.execute(
                        """
                        INSERT INTO task_items(
                            task_id, platform, store_code, warehouse_code, barcode,
                            sku_id, spu_id, delta, status, reason, dry_run, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'skipped', 'batch_managed', ?, ?)
                        """,
                        (task_id, plat, store_code, wh_code, it["barcode"], sku_id, it["spu_id"], it["dry_run"], now_iso),
                    )
                    continue
                try:
                    snap_dec = _to_decimal(rec.get("qty"))
                    base_dec = _to_decimal(it["base_qty"])
                    target_int = clamp_and_round_riverb_qty(base_dec)
                except ValueError as ve:
                    conn.execute(
                        """
                        INSERT INTO task_items(
                            task_id, platform, store_code, warehouse_code, barcode,
                            sku_id, spu_id, delta, status, reason, dry_run, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'failed', ?, ?, ?)
                        """,
                        (task_id, plat, store_code, wh_code, it["barcode"], sku_id, it["spu_id"], f"invalid_qty:{ve}", it["dry_run"], now_iso),
                    )
                    continue
                if snap_dec == Decimal(target_int):
                    conn.execute(
                        """
                        INSERT INTO task_items(
                            task_id, platform, store_code, warehouse_code, barcode,
                            sku_id, spu_id, delta, target_qty, pre_qty, status, reason, dry_run, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'skipped', 'already_aligned', ?, ?)
                        """,
                        (task_id, plat, store_code, wh_code, it["barcode"], sku_id, it["spu_id"], target_int, target_int, it["dry_run"], now_iso),
                    )
                    continue
                c = dict(it)
                c["snapshot_cur"] = snap_dec
                need_write.append(c)

        if not need_write:
            return {"rereadRetried": snap_retried, "rereadRetryOk": snap_retry_ok}

        created_items = self._insert_queued_items(task_id, target, need_write, now_iso)
        w_stat = self.writer.execute_target_batch(
            task_id=task_id,
            platform=plat,
            target_code=t_code,
            items=created_items,
            mode="calibration",
            now_iso=now_iso,
        )
        return {
            "rereadRetried": snap_retried + w_stat.get("rereadRetried", 0),
            "rereadRetryOk": snap_retry_ok + w_stat.get("rereadRetryOk", 0),
        }

    def _insert_queued_items(
        self,
        task_id: int,
        target: dict[str, Any],
        items: list[dict[str, Any]],
        now_iso: str,
    ) -> list[dict[str, Any]]:
        plat = target["platform"]
        store_code = target["store_code"]
        wh_code = target["warehouse_code"]
        out: list[dict[str, Any]] = []
        with self.db.transaction() as conn:
            for it in items:
                cur = conn.execute(
                    """
                    INSERT INTO task_items(
                        task_id, platform, store_code, warehouse_code, barcode,
                        sku_id, spu_id, delta, status, reason, dry_run, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'queued', '', ?, ?)
                    """,
                    (
                        task_id,
                        plat,
                        store_code,
                        wh_code,
                        it["barcode"],
                        it["sku_id"],
                        it["spu_id"],
                        it["dry_run"],
                        now_iso,
                    ),
                )
                c = dict(it)
                c["item_id"] = int(cur.lastrowid)
                c["task_id"] = task_id
                c["platform"] = plat
                c["store_code"] = store_code
                c["warehouse_code"] = wh_code
                out.append(c)
        return out

    def _sku_for_platform(self, mapping_row: dict[str, Any], platform: str) -> str:
        if platform == "riverb":
            return str(mapping_row.get("riverb_sku") or "")
        if platform == "swiftc":
            return str(mapping_row.get("swiftc_sku") or "")
        if platform == "cloudx":
            return str(mapping_row.get("cloudx_sku") or "")
        return ""
