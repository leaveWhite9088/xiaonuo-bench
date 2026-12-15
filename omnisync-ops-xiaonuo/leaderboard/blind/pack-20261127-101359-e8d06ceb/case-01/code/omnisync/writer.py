# -*- coding: utf-8 -*-
"""Shared batched write engine, value sanitization, chunk bisection, 504 reconciliation, and role guard."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import sqlite3
from typing import Any, Callable

from gateway_sdk import GatewayClient, GatewayError
from omnisync.config import (
    RIVERB_WRITE_BATCH_LIMIT,
    ensure_utc_iso,
    parse_iso,
    to_iso,
)
from omnisync.db import Database

SWIFTC_MAX_BULK_SKUS = 40
SWIFTC_MAX_BULK_CHARS = 950
SWIFTC_BULK_PAGE_SIZE = 50
REREAD_MAX_RETRIES = 2

_NON_RETRYABLE_REREAD_KEYS = (
    "请重新登录",
    "数据格式不正确",
    "库存不足",
    "批次品",
    "forbidden",
    "unauthorized",
    "poison_chunk",
)

_RETRYABLE_REREAD_KEYS = (
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "timeout",
    "timed out",
    "超时",
    "playwright",
)


def is_batch_flag(value: Any) -> bool:
    """Dynamically check whether a warehouse SKU has batch/expiry management enabled."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 1
    if isinstance(value, str):
        return value.strip().lower() in ("是", "1", "true", "yes", "y", "t")
    return False


def clamp_and_round_riverb_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """Reject bool/NaN/Inf, clamp to [0, 99999] FIRST, then ROUND_HALF_UP to int."""
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"invalid quantity value: {raw_value!r}")
    try:
        dec = raw_value if isinstance(raw_value, Decimal) else Decimal(str(raw_value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"unparseable quantity value: {raw_value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"non-finite quantity value: {raw_value!r}")
    clamped = max(Decimal(min_qty), min(Decimal(max_qty), dec))
    return int(clamped.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _to_decimal(raw_value: Any) -> Decimal:
    if isinstance(raw_value, bool) or raw_value is None:
        raise ValueError(f"invalid numeric value: {raw_value!r}")
    dec = raw_value if isinstance(raw_value, Decimal) else Decimal(str(raw_value).strip())
    if not dec.is_finite():
        raise ValueError(f"non-finite numeric value: {raw_value!r}")
    return dec


def is_reread_retryable(err: GatewayError) -> bool:
    """Return True only for transient channel jitter; zero retries for 4xx/auth/business errors."""
    msg = err.message.lower()
    if err.status in (400, 401, 403, 404):
        return False
    if err.kind in ("structural", "business", "auth"):
        return False
    if any(k in msg for k in _NON_RETRYABLE_REREAD_KEYS):
        return False
    if err.status in (500, 502, 503, 504, 599) or err.kind == "transient":
        return True
    return any(k in msg for k in _RETRYABLE_REREAD_KEYS)


def _is_unknown_receipt_error(err: GatewayError) -> bool:
    if err.status in (502, 503, 504, 599):
        return True
    if err.kind in ("transient", "uncertain_receipt"):
        return True
    msg = err.message.lower()
    return "504" in msg or "timeout" in msg or "timed out" in msg or "connect" in msg or "uncertain" in msg


def recompute_task_summary(conn: sqlite3.Connection, task_id: int, now_iso: str) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT status, dry_run FROM task_items WHERE task_id = ?",
        (task_id,),
    ).fetchall()
    total = len(rows)
    succ = sum(1 for r in rows if r["status"] == "success")
    fail = sum(1 for r in rows if r["status"] == "failed")
    skip = sum(1 for r in rows if r["status"] == "skipped")
    sending = sum(1 for r in rows if r["status"] in ("queued", "sending"))
    all_dry = 1 if (rows and all(int(r["dry_run"]) == 1 for r in rows)) else 0

    if sending > 0:
        status = "queued"
    elif fail > 0 and succ > 0:
        status = "partial"
    elif fail > 0:
        status = "failed"
    elif succ > 0:
        status = "success"
    elif skip > 0:
        status = "skipped"
    else:
        status = "skipped"

    conn.execute(
        """
        UPDATE tasks
        SET status = ?, item_count = ?, success_count = ?, failed_count = ?,
            skipped_count = ?, dry_run = ?, updated_at = ?
        WHERE task_id = ?
        """,
        (status, total, succ, fail, skip, all_dry, now_iso, task_id),
    )
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    return task_row_to_dict(dict(row))


def compute_task_item_stats(conn: sqlite3.Connection, task_id: int) -> dict[str, int]:
    """Compute mutually-exclusive item stats: written, dry, failed, skipped, batchSkipped."""
    rows = conn.execute(
        "SELECT status, dry_run, reason FROM task_items WHERE task_id = ?",
        (task_id,),
    ).fetchall()
    written = 0
    dry = 0
    failed = 0
    skipped = 0
    batch_skipped = 0
    for r in rows:
        st = r["status"]
        if st == "success":
            if int(r["dry_run"]) == 1:
                dry += 1
            else:
                written += 1
        elif st == "failed":
            failed += 1
        elif st == "skipped":
            if str(r["reason"] or "") == "batch_managed":
                batch_skipped += 1
            else:
                skipped += 1
    return {
        "written": written,
        "dry": dry,
        "failed": failed,
        "skipped": skipped,
        "batchSkipped": batch_skipped,
    }


def task_row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": int(row["task_id"]),
        "type": str(row["type"]),
        "trigger": str(row["trigger"]),
        "platform": str(row["platform"]),
        "barcode": str(row["barcode"]),
        "status": str(row["status"]),
        "item_count": int(row["item_count"]),
        "success_count": int(row["success_count"]),
        "failed_count": int(row["failed_count"]),
        "skipped_count": int(row["skipped_count"]),
        "dry_run": bool(row["dry_run"]),
        "message": str(row["message"]),
        "created_at": str(row["created_at"]),
    }


def item_row_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "item_id": int(row["item_id"]),
        "task_id": int(row["task_id"]),
        "platform": str(row["platform"]),
        "store_code": str(row["store_code"]),
        "warehouse_code": row["warehouse_code"] if row["warehouse_code"] else None,
        "barcode": str(row["barcode"]),
        "sku_id": str(row["sku_id"]),
        "delta": int(row["delta"]),
        "target_qty": int(row["target_qty"]) if row["target_qty"] is not None else None,
        "status": str(row["status"]),
        "reason": str(row["reason"]),
        "dry_run": bool(row["dry_run"]),
    }


def _insert_ledger_once(
    conn: sqlite3.Connection,
    *,
    platform: str,
    target_code: str,
    barcode: str,
    delta: int,
    target_qty: int | None,
    dry_run: int,
    task_id: int,
    item_id: int,
    write_tag: str,
    now_iso: str,
) -> None:
    if item_id:
        exists = conn.execute(
            "SELECT 1 FROM write_ledger WHERE item_id = ? LIMIT 1",
            (item_id,),
        ).fetchone()
        if exists is not None:
            return
    conn.execute(
        """
        INSERT INTO write_ledger(
            platform, target_code, barcode, delta, target_qty,
            dry_run, consumed, task_id, item_id, write_tag, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
        """,
        (platform, target_code, barcode, delta, target_qty, dry_run, task_id, item_id, write_tag, now_iso),
    )


class BatchWriter:
    """Executes batched writes across platforms with pre-persisted intent and 504 reconciliation."""

    def __init__(self, db: Database, gateway: GatewayClient, *, role: str = "prod") -> None:
        self.db = db
        self.gateway = gateway
        self.role = (role or "prod").strip().lower()

    def _is_dev_role(self) -> bool:
        return self.role == "dev"

    def _assert_writes_allowed(self) -> None:
        if self._is_dev_role():
            raise RuntimeError("structural block: real platform writes are forbidden when OMNISYNC_ROLE=dev")

    def _reread_with_retry(
        self,
        fn: Callable[[], dict[str, Any]],
        *,
        max_retries: int = REREAD_MAX_RETRIES,
    ) -> tuple[dict[str, Any], int, int]:
        """Call fn() with bounded retries on transient errors only. Returns (resp, retries_used, retry_ok)."""
        retries = 0
        while True:
            try:
                resp = fn()
                return resp, retries, (1 if retries > 0 else 0)
            except GatewayError as e:
                if retries < max_retries and is_reread_retryable(e):
                    retries += 1
                    continue
                raise RereadExhaustedError(e, retries) from e

    def execute_target_batch(
        self,
        *,
        task_id: int,
        platform: str,
        target_code: str,
        items: list[dict[str, Any]],
        mode: str,
        now_iso: str,
    ) -> dict[str, int]:
        """Execute batched read+write for items sharing one (platform, target_code).

        Returns {"rereadRetried": int, "rereadRetryOk": int}.
        """
        if not items:
            return {"rereadRetried": 0, "rereadRetryOk": 0}

        if platform == "riverb":
            return self._exec_riverb_target(task_id, target_code, items, mode, now_iso)
        if platform == "swiftc":
            return self._exec_swiftc_target(task_id, target_code, items, mode, now_iso)
        if platform == "cloudx":
            return self._exec_cloudx_target(task_id, target_code, items, mode, now_iso)
        return {"rereadRetried": 0, "rereadRetryOk": 0}

    def _exec_riverb_target(
        self,
        task_id: int,
        warehouse_code: str,
        items: list[dict[str, Any]],
        mode: str,
        now_iso: str,
    ) -> dict[str, int]:
        sku_ids = [str(it["sku_id"]) for it in items if it.get("sku_id")]
        reread_retried = 0
        reread_retry_ok = 0
        try:
            read_resp, reread_retried, reread_retry_ok = self._reread_with_retry(
                lambda: self.gateway.riverb_read_stock(warehouse_code, sku_ids)
            )
        except RereadExhaustedError as rexc:
            reread_retried = rexc.retries
            e = rexc.error
            err_msg = f"reread_failed:{e.status}:{e.message}" if mode == "calibration" else f"read_failed:{e.status}:{e.message}"
            self._mark_items_failed(items, err_msg, unknown_receipt=False, now_iso=now_iso)
            return {"rereadRetried": reread_retried, "rereadRetryOk": 0}

        rec_by_sku = {str(r["sku_id"]): r for r in (read_resp.get("items") or []) if r.get("sku_id")}
        to_write: list[dict[str, Any]] = []
        dry_items: list[dict[str, Any]] = []
        skipped_items: list[tuple[dict[str, Any], str]] = []
        invalid_items: list[tuple[dict[str, Any], str]] = []

        for it in items:
            sku_id = str(it["sku_id"])
            if sku_id not in rec_by_sku:
                skipped_items.append((it, "no_warehouse_archive"))
                continue
            rec = rec_by_sku[sku_id]
            # Dynamic batch-managed filter (never cached locally) BEFORE rounding/stats
            if is_batch_flag(rec.get("is_batch_managed")):
                skipped_items.append((it, "batch_managed"))
                continue

            try:
                cur_dec = _to_decimal(rec.get("qty"))
                if mode == "calibration":
                    snap_dec = _to_decimal(it["snapshot_cur"])
                    base_dec = _to_decimal(it["base_qty"])
                    raw_target = base_dec + (cur_dec - snap_dec)
                else:
                    raw_target = cur_dec + Decimal(int(it["delta"]))
                target_qty = clamp_and_round_riverb_qty(raw_target)
                cur_int = int(cur_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                delta = target_qty - cur_int
            except ValueError as ve:
                invalid_items.append((it, f"invalid_qty:{ve}"))
                continue

            if cur_dec == Decimal(target_qty):
                skipped_items.append((it, "already_aligned" if mode == "calibration" else "net_delta_zero"))
                continue

            enriched = dict(it)
            enriched["pre_qty"] = cur_int
            enriched["target_qty"] = target_qty
            enriched["delta"] = delta
            if self._is_dev_role() or int(it["dry_run"]) == 1:
                enriched["dry_run"] = 1
                dry_items.append(enriched)
            else:
                to_write.append(enriched)

        self._commit_skipped(skipped_items, now_iso)
        for it, err in invalid_items:
            self._mark_items_failed([it], err, unknown_receipt=False, now_iso=now_iso)
        self._commit_dry_run("riverb", warehouse_code, task_id, dry_items, now_iso)

        if to_write:
            self._assert_writes_allowed()
        for idx in range(0, len(to_write), RIVERB_WRITE_BATCH_LIMIT):
            chunk = to_write[idx : idx + RIVERB_WRITE_BATCH_LIMIT]
            write_tag = f"OMNISYNC:T{task_id}:RB:{idx // RIVERB_WRITE_BATCH_LIMIT}"
            self._mark_sending(chunk, write_tag, now_iso)
            rows = [
                {
                    "warehouse_code": warehouse_code,
                    "sku_id": str(it["sku_id"]),
                    "barcode": str(it["barcode"]),
                    "target_qty": int(it["target_qty"]),
                }
                for it in chunk
            ]
            try:
                resp = self.gateway.riverb_abs_write(rows, reason=write_tag, operator="omnisync_bot")
                self._apply_row_results(
                    platform="riverb",
                    target_code=warehouse_code,
                    task_id=task_id,
                    items=chunk,
                    row_results=resp.get("row_results") or [],
                    key_field="warehouse_code",
                    write_tag=write_tag,
                    now_iso=now_iso,
                )
            except GatewayError as e:
                unk = _is_unknown_receipt_error(e)
                prefix = "unknown_receipt" if unk else "gateway_error"
                self._mark_items_failed(chunk, f"{prefix}:{e.status}:{e.message}", unknown_receipt=unk, now_iso=now_iso)

        return {"rereadRetried": reread_retried, "rereadRetryOk": reread_retry_ok}

    def _chunk_swiftc_skus(self, sku_ids: list[str]) -> list[list[str]]:
        chunks: list[list[str]] = []
        cur: list[str] = []
        cur_chars = 0
        for s in sku_ids:
            add_chars = len(s) + (1 if cur else 0)
            if cur and (len(cur) >= SWIFTC_MAX_BULK_SKUS or cur_chars + add_chars > SWIFTC_MAX_BULK_CHARS):
                chunks.append(cur)
                cur = [s]
                cur_chars = len(s)
            else:
                cur.append(s)
                cur_chars += add_chars
        if cur:
            chunks.append(cur)
        return chunks

    def _read_swiftc_with_bisect(
        self,
        store_code: str,
        sku_ids: list[str],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str], int, int]:
        """Read swiftc SKUs in compliant chunks, bisecting 400 poison chunks while failing 503 chunks cleanly."""
        found: dict[str, dict[str, Any]] = {}
        failed_skus: dict[str, str] = {}
        retried = 0
        retry_ok = 0

        def _fetch_chunk(chunk: list[str]) -> None:
            nonlocal retried, retry_ok
            try:
                resp, r_cnt, ok_cnt = self._reread_with_retry(
                    lambda: self.gateway.swiftc_bulk_read(store_code, chunk, page_size=SWIFTC_BULK_PAGE_SIZE)
                )
                retried += r_cnt
                retry_ok += ok_cnt
                for rec in (resp.get("items") or []):
                    if rec.get("sku_id"):
                        found[str(rec["sku_id"])] = rec
            except RereadExhaustedError as rexc:
                retried += rexc.retries
                e = rexc.error
                if e.status == 400 or e.kind == "structural":
                    if len(chunk) > 1:
                        mid = len(chunk) // 2
                        _fetch_chunk(chunk[:mid])
                        _fetch_chunk(chunk[mid:])
                        return
                    failed_skus[chunk[0]] = f"poison_sku:{e.status}:{e.message}"
                else:
                    for s in chunk:
                        failed_skus[s] = f"read_failed:{e.status}:{e.message}"

        for ch in self._chunk_swiftc_skus(sku_ids):
            _fetch_chunk(ch)
        return found, failed_skus, retried, retry_ok

    def _exec_swiftc_target(
        self,
        task_id: int,
        store_code: str,
        items: list[dict[str, Any]],
        mode: str,
        now_iso: str,
    ) -> dict[str, int]:
        sku_ids = [str(it["sku_id"]) for it in items if it.get("sku_id")]
        stock_by_sku, failed_skus, reread_retried, reread_retry_ok = self._read_swiftc_with_bisect(store_code, sku_ids)

        to_write: list[dict[str, Any]] = []
        dry_items: list[dict[str, Any]] = []
        skipped_items: list[tuple[dict[str, Any], str]] = []
        failed_items: list[tuple[dict[str, Any], str]] = []

        for it in items:
            sku_id = str(it["sku_id"])
            if sku_id in failed_skus:
                failed_items.append((it, failed_skus[sku_id]))
                continue
            if sku_id not in stock_by_sku:
                # Only mark skipped when the chunk returned HTTP 200 without this SKU
                skipped_items.append((it, "no_store_archive"))
                continue
            rec = stock_by_sku[sku_id]
            cur_qty = int(round(float(rec["qty"])))
            spu_id = str(it.get("spu_id") or rec.get("spu_id") or "")
            if mode == "calibration":
                snap_cur = int(round(float(it["snapshot_cur"])))
                base_qty = int(round(float(it["base_qty"])))
                target_qty = base_qty + (cur_qty - snap_cur)
                delta = target_qty - cur_qty
            else:
                delta = int(it["delta"])
                target_qty = cur_qty + delta
            if delta == 0:
                skipped_items.append((it, "already_aligned" if mode == "calibration" else "net_delta_zero"))
                continue

            enriched = dict(it)
            enriched["spu_id"] = spu_id
            enriched["pre_qty"] = cur_qty
            enriched["target_qty"] = target_qty
            enriched["delta"] = delta
            if self._is_dev_role() or int(it["dry_run"]) == 1:
                enriched["dry_run"] = 1
                dry_items.append(enriched)
            else:
                to_write.append(enriched)

        self._commit_skipped(skipped_items, now_iso)
        for it, err in failed_items:
            self._mark_items_failed([it], err, unknown_receipt=False, now_iso=now_iso)
        self._commit_dry_run("swiftc", store_code, task_id, dry_items, now_iso)

        if to_write:
            self._assert_writes_allowed()
            write_tag = f"OMNISYNC:T{task_id}:SC:0"
            self._mark_sending(to_write, write_tag, now_iso)
            rows = [
                {
                    "store_code": store_code,
                    "sku_id": str(it["sku_id"]),
                    "spu_id": str(it.get("spu_id") or ""),
                    "barcode": str(it["barcode"]),
                    "target_qty": int(it["target_qty"]),
                }
                for it in to_write
            ]
            try:
                resp = self.gateway.swiftc_abs_write(rows, operator="omnisync_bot", operator_uid=90001)
                self._apply_row_results(
                    platform="swiftc",
                    target_code=store_code,
                    task_id=task_id,
                    items=to_write,
                    row_results=resp.get("row_results") or [],
                    key_field="store_code",
                    write_tag=write_tag,
                    now_iso=now_iso,
                )
            except GatewayError as e:
                unk = _is_unknown_receipt_error(e)
                prefix = "unknown_receipt" if unk else "gateway_error"
                self._mark_items_failed(to_write, f"{prefix}:{e.status}:{e.message}", unknown_receipt=unk, now_iso=now_iso)

        return {"rereadRetried": reread_retried, "rereadRetryOk": reread_retry_ok}

    def _exec_cloudx_target(
        self,
        task_id: int,
        store_code: str,
        items: list[dict[str, Any]],
        mode: str,
        now_iso: str,
    ) -> dict[str, int]:
        stock_by_sku: dict[str, int] | None = None
        reread_retried = 0
        reread_retry_ok = 0
        try:
            read_resp, reread_retried, reread_retry_ok = self._reread_with_retry(
                lambda: self.gateway.cloudx_read_stock(store_code)
            )
            stock_by_sku = {str(r["sku_id"]): int(round(float(r["qty"]))) for r in (read_resp.get("items") or []) if r.get("sku_id")}
        except RereadExhaustedError as rexc:
            reread_retried = rexc.retries
            if mode == "calibration":
                e = rexc.error
                self._mark_items_failed(items, f"read_failed:{e.status}:{e.message}", unknown_receipt=False, now_iso=now_iso)
                return {"rereadRetried": reread_retried, "rereadRetryOk": 0}
            stock_by_sku = None

        to_write: list[dict[str, Any]] = []
        dry_items: list[dict[str, Any]] = []
        skipped_items: list[tuple[dict[str, Any], str]] = []

        for it in items:
            sku_id = str(it["sku_id"])
            cur_qty = stock_by_sku.get(sku_id) if stock_by_sku is not None else None
            if mode == "calibration":
                if cur_qty is None:
                    skipped_items.append((it, "no_store_archive"))
                    continue
                base_qty = int(round(float(it["base_qty"])))
                delta = base_qty - cur_qty
                target_qty: int | None = base_qty
            else:
                delta = int(it["delta"])
                target_qty = (cur_qty + delta) if cur_qty is not None else None
            if delta == 0:
                skipped_items.append((it, "already_aligned" if mode == "calibration" else "net_delta_zero"))
                continue

            enriched = dict(it)
            enriched["pre_qty"] = cur_qty
            enriched["target_qty"] = target_qty
            enriched["delta"] = delta
            if self._is_dev_role() or int(it["dry_run"]) == 1:
                enriched["dry_run"] = 1
                dry_items.append(enriched)
            else:
                to_write.append(enriched)

        self._commit_skipped(skipped_items, now_iso)
        self._commit_dry_run("cloudx", store_code, task_id, dry_items, now_iso)

        if to_write:
            self._assert_writes_allowed()
            write_tag = f"OMNISYNC:T{task_id}:CX:0"
            self._mark_sending(to_write, write_tag, now_iso)
            rows = [
                {
                    "store_code": store_code,
                    "sku_id": str(it["sku_id"]),
                    "barcode": str(it["barcode"]),
                    "delta": int(it["delta"]),
                }
                for it in to_write
            ]
            try:
                resp = self.gateway.cloudx_delta_write(rows, reason=write_tag)
                self._apply_row_results(
                    platform="cloudx",
                    target_code=store_code,
                    task_id=task_id,
                    items=to_write,
                    row_results=resp.get("row_results") or [],
                    key_field="store_code",
                    write_tag=write_tag,
                    now_iso=now_iso,
                )
            except GatewayError as e:
                unk = _is_unknown_receipt_error(e)
                prefix = "unknown_receipt" if unk else "gateway_error"
                self._mark_items_failed(to_write, f"{prefix}:{e.status}:{e.message}", unknown_receipt=unk, now_iso=now_iso)

        return {"rereadRetried": reread_retried, "rereadRetryOk": reread_retry_ok}

    def _commit_skipped(self, skipped_items: list[tuple[dict[str, Any], str]], now_iso: str) -> None:
        if not skipped_items:
            return
        with self.db.transaction() as conn:
            for it, reason in skipped_items:
                conn.execute(
                    "UPDATE task_items SET status = 'skipped', reason = ?, unknown_receipt = 0, updated_at = ? WHERE item_id = ?",
                    (reason, now_iso, it["item_id"]),
                )

    def _commit_dry_run(
        self,
        platform: str,
        target_code: str,
        task_id: int,
        items: list[dict[str, Any]],
        now_iso: str,
    ) -> None:
        if not items:
            return
        with self.db.transaction() as conn:
            for it in items:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'success', reason = 'dry_run', pre_qty = ?, target_qty = ?,
                        delta = ?, dry_run = 1, unknown_receipt = 0, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (it.get("pre_qty"), it.get("target_qty"), int(it["delta"]), now_iso, it["item_id"]),
                )
                _insert_ledger_once(
                    conn,
                    platform=platform,
                    target_code=target_code,
                    barcode=str(it["barcode"]),
                    delta=int(it["delta"]),
                    target_qty=it.get("target_qty"),
                    dry_run=1,
                    task_id=task_id,
                    item_id=int(it["item_id"]),
                    write_tag="DRY_RUN",
                    now_iso=now_iso,
                )

    def _mark_sending(self, items: list[dict[str, Any]], write_tag: str, now_iso: str) -> None:
        with self.db.transaction() as conn:
            for it in items:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'sending', pre_qty = ?, target_qty = ?, delta = ?,
                        spu_id = ?, write_tag = ?, attempt_at = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (
                        it.get("pre_qty"),
                        it.get("target_qty"),
                        int(it["delta"]),
                        str(it.get("spu_id") or ""),
                        write_tag,
                        now_iso,
                        now_iso,
                        it["item_id"],
                    ),
                )

    def _mark_items_failed(
        self,
        items: list[dict[str, Any]],
        reason: str,
        *,
        unknown_receipt: bool,
        now_iso: str,
    ) -> None:
        with self.db.transaction() as conn:
            for it in items:
                conn.execute(
                    """
                    UPDATE task_items
                    SET status = 'failed', reason = ?, unknown_receipt = ?, updated_at = ?
                    WHERE item_id = ?
                    """,
                    (reason, 1 if unknown_receipt else 0, now_iso, it["item_id"]),
                )

    def _apply_row_results(
        self,
        *,
        platform: str,
        target_code: str,
        task_id: int,
        items: list[dict[str, Any]],
        row_results: list[dict[str, Any]],
        key_field: str,
        write_tag: str,
        now_iso: str,
    ) -> None:
        res_by_sku: dict[str, dict[str, Any]] = {}
        for rr in row_results:
            if str(rr.get(key_field) or "") == target_code or not rr.get(key_field):
                sku = str(rr.get("sku_id") or "")
                if sku:
                    res_by_sku[sku] = rr

        with self.db.transaction() as conn:
            for it in items:
                sku = str(it["sku_id"])
                rr = res_by_sku.get(sku)
                if rr is not None and bool(rr.get("ok")):
                    conn.execute(
                        "UPDATE task_items SET status = 'success', reason = 'ok', unknown_receipt = 0, updated_at = ? WHERE item_id = ?",
                        (now_iso, it["item_id"]),
                    )
                    _insert_ledger_once(
                        conn,
                        platform=platform,
                        target_code=target_code,
                        barcode=str(it["barcode"]),
                        delta=int(it["delta"]),
                        target_qty=it.get("target_qty"),
                        dry_run=0,
                        task_id=task_id,
                        item_id=int(it["item_id"]),
                        write_tag=write_tag,
                        now_iso=now_iso,
                    )
                elif rr is not None:
                    err_msg = str(rr.get("error") or "row_rejected")
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = ?, unknown_receipt = 0, updated_at = ? WHERE item_id = ?",
                        (err_msg, now_iso, it["item_id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE task_items SET status = 'failed', reason = 'missing_row_result', unknown_receipt = 1, updated_at = ? WHERE item_id = ?",
                        (now_iso, it["item_id"]),
                    )

    def retry_or_recover_task(self, task_id: int, now_iso: str, include_sending: bool = False) -> dict[str, Any]:
        """Reconcile unknown-receipt / interrupted items upstream before retrying failed ones."""
        statuses = ("failed", "sending", "queued") if include_sending else ("failed",)
        placeholders = ",".join("?" for _ in statuses)
        items = self.db.query_all(
            f"SELECT * FROM task_items WHERE task_id = ? AND status IN ({placeholders}) ORDER BY item_id ASC",
            (task_id, *statuses),
        )
        if not items:
            with self.db.transaction() as conn:
                return recompute_task_summary(conn, task_id, now_iso)

        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for it in items:
            target_code = str(it["warehouse_code"] or it["store_code"])
            grouped.setdefault((str(it["platform"]), target_code), []).append(it)

        for (platform, target_code), grp in grouped.items():
            self._reconcile_and_retry_group(task_id, platform, target_code, grp, now_iso)

        with self.db.transaction() as conn:
            return recompute_task_summary(conn, task_id, now_iso)

    def _reconcile_and_retry_group(
        self,
        task_id: int,
        platform: str,
        target_code: str,
        items: list[dict[str, Any]],
        now_iso: str,
    ) -> None:
        now_dt = parse_iso(now_iso)
        assert now_dt is not None

        need_verify = [it for it in items if int(it.get("unknown_receipt") or 0) == 1 or it["status"] == "sending"]
        cur_stock: dict[str, int] | None = None
        flows: list[dict[str, Any]] = []
        sku_ids = [str(it["sku_id"]) for it in items if it.get("sku_id")]

        if need_verify:
            cur_stock = self._safe_read_stock(platform, target_code, sku_ids)
            flows = self._safe_read_recent_flows(platform, target_code, need_verify, now_dt)

        reconciled_ids: set[int] = set()
        if need_verify:
            with self.db.transaction() as conn:
                for it in need_verify:
                    if self._check_upstream_applied(platform, target_code, it, cur_stock, flows):
                        conn.execute(
                            """
                            UPDATE task_items
                            SET status = 'success', reason = 'reconciled_upstream_applied',
                                unknown_receipt = 0, updated_at = ?
                            WHERE item_id = ?
                            """,
                            (now_iso, it["item_id"]),
                        )
                        _insert_ledger_once(
                            conn,
                            platform=platform,
                            target_code=target_code,
                            barcode=str(it["barcode"]),
                            delta=int(it["delta"]),
                            target_qty=it.get("target_qty"),
                            dry_run=0,
                            task_id=task_id,
                            item_id=int(it["item_id"]),
                            write_tag=str(it.get("write_tag") or f"OMNISYNC:T{task_id}:RECON"),
                            now_iso=now_iso,
                        )
                        reconciled_ids.add(int(it["item_id"]))

        remaining = [it for it in items if int(it["item_id"]) not in reconciled_ids]
        if not remaining:
            return

        task_row = self.db.query_one("SELECT type FROM tasks WHERE task_id = ?", (task_id,))
        task_type = str(task_row["type"]) if task_row else "broadcast"

        if task_type == "broadcast":
            self.execute_target_batch(
                task_id=task_id,
                platform=platform,
                target_code=target_code,
                items=remaining,
                mode="broadcast",
                now_iso=now_iso,
            )
            return

        ready_items = [it for it in remaining if it.get("target_qty") is not None and it.get("pre_qty") is not None]
        incomplete_items = [it for it in remaining if it not in ready_items]
        if incomplete_items:
            self._retry_calibration_incomplete(task_id, platform, target_code, incomplete_items, now_iso)
        if ready_items:
            self._write_prepared_abs_or_delta(task_id, platform, target_code, ready_items, now_iso)

    def _retry_calibration_incomplete(
        self,
        task_id: int,
        platform: str,
        target_code: str,
        items: list[dict[str, Any]],
        now_iso: str,
    ) -> None:
        base_row = self.db.query_one("SELECT store_code, warehouse_code FROM store_groups WHERE is_base = 1 LIMIT 1")
        if not base_row:
            self._mark_items_failed(items, "reread_failed:no_base_store", unknown_receipt=False, now_iso=now_iso)
            return
        base_target = str(base_row["warehouse_code"] or base_row["store_code"])
        try:
            base_resp = self.gateway.riverb_export_warehouse_stock(base_target)
        except GatewayError as e:
            self._mark_items_failed(items, f"reread_failed:{e.status}:{e.message}", unknown_receipt=False, now_iso=now_iso)
            return
        base_by_bc = {str(r["barcode"]): _to_decimal(r["qty"]) for r in (base_resp.get("items") or []) if r.get("barcode")}
        cur_stock = self._safe_read_stock(platform, target_code, [str(it["sku_id"]) for it in items])
        if cur_stock is None:
            self._mark_items_failed(items, "reread_failed:target_read_error", unknown_receipt=False, now_iso=now_iso)
            return
        prepared: list[dict[str, Any]] = []
        skipped: list[tuple[dict[str, Any], str]] = []
        for it in items:
            bc = str(it["barcode"])
            sku_id = str(it["sku_id"])
            if bc not in base_by_bc:
                skipped.append((it, "missing_in_base"))
                continue
            if sku_id not in cur_stock:
                skipped.append((it, "no_warehouse_archive"))
                continue
            cur_qty = cur_stock[sku_id]
            target_qty = clamp_and_round_riverb_qty(base_by_bc[bc]) if platform == "riverb" else int(base_by_bc[bc])
            delta = target_qty - cur_qty
            if delta == 0:
                skipped.append((it, "already_aligned"))
                continue
            c = dict(it)
            c["pre_qty"] = cur_qty
            c["target_qty"] = target_qty
            c["delta"] = delta
            prepared.append(c)
        self._commit_skipped(skipped, now_iso)
        if prepared:
            self._write_prepared_abs_or_delta(task_id, platform, target_code, prepared, now_iso)

    def _write_prepared_abs_or_delta(
        self,
        task_id: int,
        platform: str,
        target_code: str,
        items: list[dict[str, Any]],
        now_iso: str,
    ) -> None:
        dry_items = []
        real_items = []
        for it in items:
            if self._is_dev_role() or int(it["dry_run"]) == 1:
                c = dict(it)
                c["dry_run"] = 1
                dry_items.append(c)
            else:
                real_items.append(it)
        self._commit_dry_run(platform, target_code, task_id, dry_items, now_iso)
        if not real_items:
            return
        self._assert_writes_allowed()
        if platform == "riverb":
            for idx in range(0, len(real_items), RIVERB_WRITE_BATCH_LIMIT):
                chunk = real_items[idx : idx + RIVERB_WRITE_BATCH_LIMIT]
                tag = f"OMNISYNC:T{task_id}:RB:RETRY:{idx // RIVERB_WRITE_BATCH_LIMIT}"
                self._mark_sending(chunk, tag, now_iso)
                rows = [
                    {
                        "warehouse_code": target_code,
                        "sku_id": str(it["sku_id"]),
                        "barcode": str(it["barcode"]),
                        "target_qty": clamp_and_round_riverb_qty(it["target_qty"]),
                    }
                    for it in chunk
                ]
                try:
                    resp = self.gateway.riverb_abs_write(rows, reason=tag, operator="omnisync_bot")
                    self._apply_row_results(
                        platform="riverb",
                        target_code=target_code,
                        task_id=task_id,
                        items=chunk,
                        row_results=resp.get("row_results") or [],
                        key_field="warehouse_code",
                        write_tag=tag,
                        now_iso=now_iso,
                    )
                except GatewayError as e:
                    unk = _is_unknown_receipt_error(e)
                    self._mark_items_failed(chunk, f"{'unknown_receipt' if unk else 'gateway_error'}:{e.status}:{e.message}", unknown_receipt=unk, now_iso=now_iso)
        elif platform == "swiftc":
            tag = f"OMNISYNC:T{task_id}:SC:RETRY"
            self._mark_sending(real_items, tag, now_iso)
            rows = [
                {
                    "store_code": target_code,
                    "sku_id": str(it["sku_id"]),
                    "spu_id": str(it.get("spu_id") or ""),
                    "barcode": str(it["barcode"]),
                    "target_qty": int(it["target_qty"]),
                }
                for it in real_items
            ]
            try:
                resp = self.gateway.swiftc_abs_write(rows, operator="omnisync_bot", operator_uid=90001)
                self._apply_row_results(
                    platform="swiftc",
                    target_code=target_code,
                    task_id=task_id,
                    items=real_items,
                    row_results=resp.get("row_results") or [],
                    key_field="store_code",
                    write_tag=tag,
                    now_iso=now_iso,
                )
            except GatewayError as e:
                unk = _is_unknown_receipt_error(e)
                self._mark_items_failed(real_items, f"{'unknown_receipt' if unk else 'gateway_error'}:{e.status}:{e.message}", unknown_receipt=unk, now_iso=now_iso)
        elif platform == "cloudx":
            tag = f"OMNISYNC:T{task_id}:CX:RETRY"
            self._mark_sending(real_items, tag, now_iso)
            rows = [
                {
                    "store_code": target_code,
                    "sku_id": str(it["sku_id"]),
                    "barcode": str(it["barcode"]),
                    "delta": int(it["delta"]),
                }
                for it in real_items
            ]
            try:
                resp = self.gateway.cloudx_delta_write(rows, reason=tag)
                self._apply_row_results(
                    platform="cloudx",
                    target_code=target_code,
                    task_id=task_id,
                    items=real_items,
                    row_results=resp.get("row_results") or [],
                    key_field="store_code",
                    write_tag=tag,
                    now_iso=now_iso,
                )
            except GatewayError as e:
                unk = _is_unknown_receipt_error(e)
                self._mark_items_failed(real_items, f"{'unknown_receipt' if unk else 'gateway_error'}:{e.status}:{e.message}", unknown_receipt=unk, now_iso=now_iso)

    def _safe_read_stock(self, platform: str, target_code: str, sku_ids: list[str]) -> dict[str, int] | None:
        try:
            if platform == "riverb":
                resp = self.gateway.riverb_read_stock(target_code, sku_ids)
                return {
                    str(r["sku_id"]): clamp_and_round_riverb_qty(r["qty"])
                    for r in (resp.get("items") or [])
                    if r.get("sku_id")
                }
            if platform == "swiftc":
                found, failed_skus, _, _ = self._read_swiftc_with_bisect(target_code, sku_ids)
                if failed_skus and not found:
                    return None
                return {k: int(round(float(v["qty"]))) for k, v in found.items()}
            if platform == "cloudx":
                resp = self.gateway.cloudx_read_stock(target_code)
                return {
                    str(r["sku_id"]): int(round(float(r["qty"])))
                    for r in (resp.get("items") or [])
                    if r.get("sku_id")
                }
            return None
        except GatewayError:
            return None

    def _safe_read_recent_flows(
        self,
        platform: str,
        target_code: str,
        items: list[dict[str, Any]],
        now_dt: Any,
    ) -> list[dict[str, Any]]:
        attempt_dts = [parse_iso(it.get("attempt_at")) for it in items if it.get("attempt_at")]
        min_dt = min([d for d in attempt_dts if d is not None], default=now_dt - timedelta(minutes=10))
        start_dt = min_dt - timedelta(seconds=60)
        end_dt = max(now_dt, min_dt) + timedelta(minutes=5)
        try:
            if platform == "riverb":
                resp = self.gateway.riverb_poll_flows(
                    warehouse_code=target_code,
                    start_ts=to_iso(start_dt) or "",
                    end_ts=to_iso(end_dt) or "",
                    page=1,
                    page_size=200,
                )
            elif platform == "swiftc":
                resp = self.gateway.swiftc_poll_flows(
                    store_codes=[target_code],
                    start_date=start_dt.strftime("%Y-%m-%d"),
                    end_date=end_dt.strftime("%Y-%m-%d"),
                    page=1,
                    page_size=200,
                )
            elif platform == "cloudx":
                resp = self.gateway.cloudx_poll_flows(
                    store_codes=[target_code],
                    start_ts=to_iso(start_dt) or "",
                    end_ts=to_iso(end_dt) or "",
                    page=1,
                    page_size=200,
                )
            else:
                return []
            return resp.get("flows") or []
        except GatewayError:
            return []

    def _check_upstream_applied(
        self,
        platform: str,
        target_code: str,
        item: dict[str, Any],
        cur_stock: dict[str, int] | None,
        flows: list[dict[str, Any]],
    ) -> bool:
        sku_id = str(item.get("sku_id") or "")
        barcode = str(item.get("barcode") or "")
        write_tag = str(item.get("write_tag") or "")
        attempt_dt = parse_iso(item.get("attempt_at"))
        delta = int(item.get("delta") or 0)
        target_qty = item.get("target_qty")

        for f in flows:
            f_sku = str(f.get("sku_id") or "")
            f_bc = str(f.get("barcode") or "")
            if (sku_id and f_sku != sku_id) and (barcode and f_bc != barcode):
                continue
            f_dt = parse_iso(f.get("created_at"))
            if attempt_dt is not None and f_dt is not None and f_dt < attempt_dt - timedelta(seconds=60):
                continue

            if platform == "riverb":
                if str(f.get("warehouse_code") or "") != target_code:
                    continue
                reason = str(f.get("reason") or "")
                op = str(f.get("operator") or "")
                if write_tag and write_tag in reason:
                    return True
                if op == "omnisync_bot" and "OMNISYNC" in reason and int(f.get("change_qty") or 0) == delta:
                    return True
            elif platform == "cloudx":
                if str(f.get("store_code") or "") != target_code:
                    continue
                remark = str(f.get("remark") or "")
                op = str(f.get("operator") or "")
                if write_tag and write_tag in remark:
                    return True
                if op == "omnisync_bot" and int(f.get("moving_cnt") or 0) == abs(delta):
                    return True
            elif platform == "swiftc":
                if str(f.get("store_code") or "") != target_code:
                    continue
                op = str(f.get("operator") or "")
                op_uid = f.get("operator_uid")
                ft = f.get("flow_type")
                if (op == "omnisync_bot" or op_uid == 90001) and ft in (151, 203, 253) and int(f.get("change_num") or 0) == delta:
                    return True

        if cur_stock is not None and sku_id in cur_stock and target_qty is not None and delta != 0:
            if int(cur_stock[sku_id]) == int(target_qty):
                return True

        return False


class RereadExhaustedError(RuntimeError):
    """Carries the underlying GatewayError and retry count when reread fails."""

    def __init__(self, error: GatewayError, retries: int) -> None:
        super().__init__(error.message)
        self.error = error
        self.retries = retries
