# -*- coding: utf-8 -*-
"""写侧引擎：按目标仓/店**合批**读写、缺档裁剪、白名单灰度与未知回执幂等。

反 N+1 铁律
----------
同一轮广播/校准涉及多商品时，**同一百川目标仓 / 同一捷通店 / 同一云象店**的待处理商品
必须合并成一次批量读 + 一次批量写；严禁在外层按单个商品循环发起单行请求。

Stage 2 热修（INC-02 / INC-03 / INC-05 / INC-06）
-------------------------------------------------
* **合批分片（INC-02）**：捷通 ``swiftc_bulk_read`` 单次查询存在硬上限
  （SKU 数 ≤ 40、关键字 ≤ 1000 字符、page_size ≤ 50），必须按片提交；
  片中混入毒化 SKU 时必须**隔离**该 SKU（其余正常商品照常返回），
  绝不因一片被拒而让整店商品全部停摆，也绝不把整店误判为「无档案」；
* **瞬态重试边界（INC-05）**：写前重读对通道抖动最多重试 2 次，
  对 4xx 结构/鉴权类错误零重试立即判败（严禁拿旧快照覆写）；
* **百川 1005 批导（INC-03）**：目标数量必须按「先钳制 [0,99999]、再 ROUND_HALF_UP」取整；
  批次/效期管理商品（``is_batch_managed`` 为真，含字符串 ``"1"`` / ``"true"``）必须整行跳过
  （计 ``batchSkipped``，不算失败）；仓级效期开关被关闭（``"0"``）后必须立即恢复可写；
* **dev 角色防写（INC-06）**：``OMNISYNC_ROLE=dev`` 时结构性阻断一切平台真实写调用。
"""
from __future__ import annotations

import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from . import ledger, tasks, util
from .db import tx

try:  # pragma: no cover - 仅用于类型提示
    from gateway_sdk import GatewayError
except Exception:  # pragma: no cover

    class GatewayError(RuntimeError):  # type: ignore[no-redef]
        def __init__(self, status: int = 599, message: str = "", *, kind: str = "unknown", payload: Any = None):
            super().__init__(message)
            self.status = status
            self.message = message
            self.kind = kind
            self.payload = payload or {}


WRITE_CHUNK = 500
RIVERB_BATCH_LIMIT = 500
RIVERB_MAX_QTY = 99999
RIVERB_MIN_QTY = 0

# 各平台批量读硬上限（INC-02 现场抓包实测）
SWIFTC_READ_MAX_ITEMS = 40
SWIFTC_READ_MAX_CHARS = 1000
SWIFTC_READ_PAGE_SIZE = 50
RIVERB_READ_MAX_ITEMS = 100
RIVERB_READ_MAX_CHARS = 2000

MAX_REREAD_RETRIES = 2


# --------------------------------------------------------------------------
# 数值规整（INC-03 / v1.7 §1）
# --------------------------------------------------------------------------
def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = RIVERB_MAX_QTY) -> int:
    """百川绝对值目标库存：先钳制区间，再按商业四舍五入（ROUND_HALF_UP）取整。"""
    if isinstance(raw_value, bool):
        raise ValueError(f"非法库存值（布尔）: {raw_value!r}")
    if raw_value is None:
        raise ValueError("非法库存值（空）: None")
    try:
        if isinstance(raw_value, Decimal):
            number = raw_value
        elif isinstance(raw_value, float):
            number = Decimal(str(raw_value))
        else:
            number = Decimal(str(raw_value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"非法库存值（无法解析）: {raw_value!r}") from None
    if number.is_nan() or number.is_infinite():
        raise ValueError(f"非法库存值（非有限数）: {raw_value!r}")
    lo = Decimal(int(min_qty))
    hi = Decimal(int(max_qty))
    if number < lo:
        number = lo
    elif number > hi:
        number = hi
    return int(number.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def is_batch_managed_flag(value: Any) -> bool:
    """批次/效期管理标志：兼容布尔、整数与字符串口径（``"1"``/``"true"`` 视为开启，``"0"`` 视为关闭）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 1
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on", "是")
    return False


# --------------------------------------------------------------------------
# 批量读（合批分片 + 瞬态重试 + 毒化隔离）
# --------------------------------------------------------------------------
def _is_transient(exc: Exception) -> bool:
    """通道抖动（可退避重试）判定：5xx / 连接类；4xx 结构与鉴权类一律零重试。"""
    kind = str(getattr(exc, "kind", "") or "")
    if kind == "transient":
        return True
    if kind == "structural":
        return False
    status = getattr(exc, "status", None)
    try:
        code = int(status) if status is not None else 0
    except (TypeError, ValueError):
        code = 0
    if code >= 500:
        return True
    if 0 < code < 500:
        return False
    text = str(exc).lower()
    return any(k in text for k in ("timeout", "timed out", "超时", "connecterror", "readerror", "503", "502"))


def _chunk_items(items: list[str], max_items: int, max_chars: int) -> list[list[str]]:
    """按「条数上限 + 关键字长度上限」切片。"""
    chunks: list[list[str]] = []
    current: list[str] = []
    size = 0
    for item in items:
        length = len(str(item))
        if current and (len(current) >= max_items or size + length > max_chars):
            chunks.append(current)
            current = []
            size = 0
        current.append(item)
        size += length
    if current:
        chunks.append(current)
    return chunks


def _read_swiftc_chunk(gw: Any, store_code: str, chunk: list[str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """单片捷通批量读；结构错误时二分隔离毒化 SKU，其余正常商品照常返回。"""
    try:
        payload = gw.swiftc_bulk_read(store_code, chunk, page_size=SWIFTC_READ_PAGE_SIZE)
        return list(payload.get("items") or []), {}
    except Exception as exc:  # noqa: BLE001
        if _is_transient(exc):
            raise
        if len(chunk) == 1:
            return [], {chunk[0]: f"read_rejected: {_error_reason(exc)}"}
        mid = len(chunk) // 2
        items_a, fail_a = _read_swiftc_chunk(gw, store_code, chunk[:mid])
        items_b, fail_b = _read_swiftc_chunk(gw, store_code, chunk[mid:])
        return items_a + items_b, {**fail_a, **fail_b}


def _read_riverb_chunk(gw: Any, warehouse_code: str, chunk: list[str]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    try:
        payload = gw.riverb_read_stock(warehouse_code, chunk)
        return list(payload.get("items") or []), {}
    except Exception as exc:  # noqa: BLE001
        if _is_transient(exc):
            raise
        if len(chunk) == 1:
            return [], {chunk[0]: f"read_rejected: {_error_reason(exc)}"}
        mid = len(chunk) // 2
        items_a, fail_a = _read_riverb_chunk(gw, warehouse_code, chunk[:mid])
        items_b, fail_b = _read_riverb_chunk(gw, warehouse_code, chunk[mid:])
        return items_a + items_b, {**fail_a, **fail_b}


def read_current(
    gw: Any, platform: str, target_code: str, sku_ids: list[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """按目标仓/店批量读当前库存，返回 ``({barcode: {...}}, {sku_key: 失败原因})``。"""
    items: list[dict[str, Any]] = []
    failures: dict[str, str] = {}
    if platform == "riverb":
        for chunk in _chunk_items(sku_ids, RIVERB_READ_MAX_ITEMS, RIVERB_READ_MAX_CHARS):
            chunk_items, chunk_failures = _read_riverb_chunk(gw, target_code, chunk)
            items.extend(chunk_items)
            failures.update(chunk_failures)
    elif platform == "swiftc":
        for chunk in _chunk_items(sku_ids, SWIFTC_READ_MAX_ITEMS, SWIFTC_READ_MAX_CHARS):
            chunk_items, chunk_failures = _read_swiftc_chunk(gw, target_code, chunk)
            items.extend(chunk_items)
            failures.update(chunk_failures)
    elif platform == "cloudx":
        payload = gw.cloudx_read_stock(target_code)
        items = list(payload.get("items") or [])
    out: dict[str, dict[str, Any]] = {}
    for item in items:
        barcode = str(item.get("barcode") or "").strip()
        if not barcode:
            continue
        out[barcode] = {
            "barcode": barcode,
            "sku_id": item.get("sku_id"),
            "spu_id": item.get("spu_id"),
            "qty": util.as_float(item.get("qty"), 0.0),
            "is_batch_managed": item.get("is_batch_managed"),
        }
    return out, failures


def read_current_with_retry(
    gw: Any, platform: str, target_code: str, sku_ids: list[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, str], int, int]:
    """写前重读（含**有界重试**）。

    INC-05 / v1.7 §3：通道抖动最多重试 ``MAX_REREAD_RETRIES`` 次；
    结构 / 鉴权 / 业务类错误**零重试**立即判败。
    返回 ``(库存映射, 失败映射, 重试次数, 重试成功次数)``。
    """
    retries = 0
    retry_ok = 0
    last_exc: Exception | None = None
    for attempt in range(MAX_REREAD_RETRIES + 1):
        try:
            current, failures = read_current(gw, platform, target_code, sku_ids)
            if attempt:
                retry_ok += 1
            return current, failures, retries, retry_ok
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if not _is_transient(exc) or attempt >= MAX_REREAD_RETRIES:
                raise
            retries += 1
    raise last_exc  # pragma: no cover


def _is_unknown_receipt(error: Exception) -> bool:
    """判定是否为「回执未知」（504 / 超时 / 5xx 瞬时故障）。"""
    status = getattr(error, "status", None)
    kind = str(getattr(error, "kind", "") or "")
    if kind == "transient":
        return True
    if status is not None:
        try:
            code = int(status)
        except (TypeError, ValueError):
            code = 0
        if code == 504 or code >= 500:
            return True
    text = str(error).lower()
    return any(k in text for k in ("timeout", "timed out", "超时", "504"))


def _error_reason(error: Exception) -> str:
    status = getattr(error, "status", None)
    message = str(getattr(error, "message", "") or error)
    if status:
        return f"HTTP {status}: {message}"
    return message


# --------------------------------------------------------------------------
# 合批写入
# --------------------------------------------------------------------------
def perform_batch(
    conn: sqlite3.Connection,
    gw: Any,
    *,
    task_id: str,
    platform: str,
    target_code: str,
    store_code: str | None,
    warehouse_code: str | None,
    rows: list[dict[str, Any]],
    mode: str,
    dry_run_global: bool,
    allowlist: set[str],
    now: str,
    reason_prefix: str = "OMNISYNC:",
    stats: dict[str, Any] | None = None,
    calibration: dict[str, dict[str, float]] | None = None,
    role: str = "prod",
) -> dict[str, Any]:
    """执行一个「同目标仓/店」的合批读写。

    - ``mode='abs'``    百川/捷通：绝对值写（``target = cur + delta``）
    - ``mode='delta'``  云象：增量写（``delta``）

    返回统计（互不重计）：``written`` / ``dry`` / ``failed`` / ``skipped`` / ``batchSkipped``。
    """
    stats = stats if stats is not None else {}
    batch_key = f"{platform}:{target_code}"
    result = {"written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}
    if not rows:
        return result

    sku_ids: list[str] = []
    for row in rows:
        key = row.get("sku_id") or row.get("barcode")
        if key and key not in sku_ids:
            sku_ids.append(key)

    # ---- 一次（或按平台上限分片的）批量读，绝不逐单品读 ----
    try:
        current, read_failures, retries, retry_ok = read_current_with_retry(gw, platform, target_code, sku_ids)
    except Exception as exc:  # noqa: BLE001
        # 写前重读彻底失败：结构/鉴权错误零重试、瞬态已耗尽重试 → 全部判失败（fail-safe）
        reason = f"read_failed: {_error_reason(exc)}"
        for row in rows:
            tasks.add_item(
                conn,
                task_id=task_id,
                platform=platform,
                store_code=store_code,
                warehouse_code=warehouse_code,
                barcode=row["barcode"],
                sku_id=row.get("sku_id"),
                delta=row.get("delta", 0.0),
                target_qty=None,
                base_qty=None,
                status="failed",
                reason=reason,
                dry_run=False,
                batch_key=batch_key,
                now=now,
            )
            result["failed"] += 1
        stats["failed"] = stats.get("failed", 0) + 1
        stats["rereadRetried"] = stats.get("rereadRetried", 0) + retries
        stats["rereadRetryOk"] = stats.get("rereadRetryOk", 0) + retry_ok
        return result
    stats["rereadRetried"] = stats.get("rereadRetried", 0) + retries
    stats["rereadRetryOk"] = stats.get("rereadRetryOk", 0) + retry_ok

    dev_blocked = str(role or "prod").lower() != "prod"

    # ---- 逐行计算目标值并落明细 ----
    prepared: list[dict[str, Any]] = []
    for row in rows:
        barcode = row["barcode"]
        info = current.get(barcode)
        delta = util.as_float(row.get("delta"), 0.0)
        if info is None:
            failure = read_failures.get(row.get("sku_id") or barcode)
            if failure:
                # 该 SKU 所在片被平台拒收（毒化 SKU）：整行判失败，不牵连同片正常商品
                tasks.add_item(
                    conn,
                    task_id=task_id,
                    platform=platform,
                    store_code=store_code,
                    warehouse_code=warehouse_code,
                    barcode=barcode,
                    sku_id=row.get("sku_id"),
                    delta=delta,
                    target_qty=None,
                    base_qty=None,
                    status="failed",
                    reason=failure,
                    dry_run=False,
                    batch_key=batch_key,
                    now=now,
                )
                result["failed"] += 1
                stats["failed"] = stats.get("failed", 0) + 1
                continue
            # 目标仓/店查无该 SKU 档案 → 仓级无档案·跳过（不算 failed）
            tasks.add_item(
                conn,
                task_id=task_id,
                platform=platform,
                store_code=store_code,
                warehouse_code=warehouse_code,
                barcode=barcode,
                sku_id=row.get("sku_id"),
                delta=delta,
                target_qty=None,
                base_qty=None,
                status="skipped",
                reason="no_archive",
                dry_run=False,
                batch_key=batch_key,
                now=now,
            )
            result["skipped"] += 1
            stats["skipped"] = stats.get("skipped", 0) + 1
            continue
        if is_batch_managed_flag(info.get("is_batch_managed")):
            # 批次/效期管理商品：整行跳过（计 batchSkipped，不计失败、不写入平台）
            tasks.add_item(
                conn,
                task_id=task_id,
                platform=platform,
                store_code=store_code,
                warehouse_code=warehouse_code,
                barcode=barcode,
                sku_id=row.get("sku_id"),
                delta=delta,
                target_qty=None,
                base_qty=None,
                status="skipped",
                reason="batch_managed",
                dry_run=False,
                batch_key=batch_key,
                now=now,
            )
            result["batchSkipped"] += 1
            stats["batchSkipped"] = stats.get("batchSkipped", 0) + 1
            continue
        cur_qty = info["qty"]
        base_qty = cur_qty
        if calibration:
            # 夜间全量校准：target = base_qty + (reread_cur - snapshot_cur)
            base_value = util.as_float(calibration.get("base", {}).get(barcode), 0.0)
            snapshot = util.as_float(calibration.get("snapshot", {}).get(barcode), 0.0)
            if mode == "abs":
                delta = round(base_value - snapshot, 6)
                target_qty = round(util.as_float(cur_qty, 0.0) + delta, 6)
                base_qty = snapshot
            else:
                delta = round(base_value - util.as_float(cur_qty, 0.0), 6)
                target_qty = round(base_value, 6)
                base_qty = cur_qty
        else:
            target_qty = round(util.as_float(base_qty, 0.0) + delta, 6)
        if mode == "abs":
            # 百川 1005 批导只接受整数目标量：先钳制再商业四舍五入（INC-03）
            try:
                target_qty = clamp_and_round_qty(target_qty)
            except ValueError:
                tasks.add_item(
                    conn,
                    task_id=task_id,
                    platform=platform,
                    store_code=store_code,
                    warehouse_code=warehouse_code,
                    barcode=barcode,
                    sku_id=row.get("sku_id"),
                    delta=delta,
                    target_qty=None,
                    base_qty=base_qty,
                    status="failed",
                    reason="invalid_target_qty",
                    dry_run=False,
                    batch_key=batch_key,
                    now=now,
                )
                result["failed"] += 1
                stats["failed"] = stats.get("failed", 0) + 1
                continue
        real_write = (not dry_run_global) and (not dev_blocked) and (barcode in allowlist)
        prepared.append(
            {
                "barcode": barcode,
                "sku_id": row.get("sku_id") or info.get("sku_id"),
                "spu_id": row.get("spu_id") or info.get("spu_id"),
                "delta": delta,
                "base_qty": base_qty,
                "target_qty": target_qty,
                "real_write": real_write,
            }
        )

    real_rows = [r for r in prepared if r["real_write"]]
    dry_rows = [r for r in prepared if not r["real_write"]]

    # ---- 演练台账（dry_run=1，绝不调用平台写接口） ----
    for row in dry_rows:
        reason = "dev_role_write_blocked" if dev_blocked else "dry_run"
        item_id = tasks.add_item(
            conn,
            task_id=task_id,
            platform=platform,
            store_code=store_code,
            warehouse_code=warehouse_code,
            barcode=row["barcode"],
            sku_id=row["sku_id"],
            delta=row["delta"],
            target_qty=row["target_qty"],
            base_qty=row["base_qty"],
            status="skipped",
            reason=reason,
            dry_run=True,
            batch_key=batch_key,
            now=now,
        )
        ledger.record_write(
            conn,
            platform=platform,
            target_code=target_code,
            barcode=row["barcode"],
            delta=row["delta"],
            target_qty=row["target_qty"],
            dry_run=True,
            task_id=task_id,
            item_id=item_id,
            now=now,
        )
        result["dry"] += 1
        stats["dry"] = stats.get("dry", 0) + 1

    if not real_rows:
        return result

    # ---- 在途写意图先落库（崩溃可恢复，防双写） ----
    for row in real_rows:
        item_id = tasks.add_item(
            conn,
            task_id=task_id,
            platform=platform,
            store_code=store_code,
            warehouse_code=warehouse_code,
            barcode=row["barcode"],
            sku_id=row["sku_id"],
            delta=row["delta"],
            target_qty=row["target_qty"],
            base_qty=row["base_qty"],
            status="pending",
            reason=None,
            dry_run=False,
            batch_key=batch_key,
            now=now,
        )
        intent_id = ledger.create_intent(
            conn,
            task_id=task_id,
            item_id=item_id,
            platform=platform,
            target_code=target_code,
            barcode=row["barcode"],
            sku_id=row["sku_id"],
            delta=row["delta"],
            target_qty=row["target_qty"],
            base_qty=row["base_qty"],
            dry_run=False,
            now=now,
        )
        row["item_id"] = item_id
        row["intent_id"] = intent_id

    # ---- 合批写（分片，单批 ≤500 行） ----
    chunks = [real_rows[i : i + WRITE_CHUNK] for i in range(0, len(real_rows), WRITE_CHUNK)]
    for chunk in chunks:
        try:
            row_results = _call_write(gw, platform, target_code, chunk, mode, reason_prefix)
        except Exception as exc:  # noqa: BLE001
            unknown = _is_unknown_receipt(exc)
            reason = ("unknown_receipt: " if unknown else "write_failed: ") + _error_reason(exc)
            for row in chunk:
                _mark_item(conn, row["item_id"], "failed", reason)
                ledger.update_intent(conn, row["intent_id"], "unknown" if unknown else "failed", reason, now)
                result["failed"] += 1
                stats["failed"] = stats.get("failed", 0) + 1
            continue

        for row in chunk:
            key = _row_key(platform, target_code, row)
            entry = row_results.get(key)
            if entry is None:
                _mark_item(conn, row["item_id"], "skipped", "no_archive")
                ledger.update_intent(conn, row["intent_id"], "applied", "no_archive", now)
                result["skipped"] += 1
                stats["skipped"] = stats.get("skipped", 0) + 1
                continue
            if entry.get("ok"):
                _mark_item(conn, row["item_id"], "success", None)
                ledger.update_intent(conn, row["intent_id"], "applied", None, now)
                ledger.record_write(
                    conn,
                    platform=platform,
                    target_code=target_code,
                    barcode=row["barcode"],
                    delta=row["delta"],
                    target_qty=row["target_qty"],
                    dry_run=False,
                    task_id=task_id,
                    item_id=row["item_id"],
                    now=now,
                )
                result["written"] += 1
                stats["written"] = stats.get("written", 0) + 1
            else:
                reason = str(entry.get("error") or "write_rejected")
                _mark_item(conn, row["item_id"], "failed", reason)
                ledger.update_intent(conn, row["intent_id"], "failed", reason, now)
                result["failed"] += 1
                stats["failed"] = stats.get("failed", 0) + 1
    return result


def write_single(
    conn: sqlite3.Connection,
    gw: Any,
    *,
    platform: str,
    target_code: str,
    barcode: str,
    sku_id: str | None,
    spu_id: str | None,
    delta: float,
    target_qty: float,
    mode: str,
    task_id: str | None,
    item_id: str,
    intent_id: int | None,
    now: str,
    role: str = "prod",
    reason_prefix: str = "OMNISYNC:",
) -> tuple[str, str]:
    """单行受控补写（幂等重试 / 崩溃恢复专用）。

    与 :func:`perform_batch` 的区别：**不新建明细**，就地更新既有明细行与在途写意图，
    保证「同一笔写入」在任何恢复路径下都只对应一条明细、一次落账。
    """
    if str(role or "prod").lower() != "prod":
        reason = "dev_role_write_blocked"
        _mark_item(conn, item_id, "skipped", reason)
        if intent_id:
            ledger.update_intent(conn, intent_id, "applied", reason, now)
        return "skipped", reason

    row = {
        "barcode": barcode,
        "sku_id": sku_id,
        "spu_id": spu_id,
        "delta": delta,
        "target_qty": target_qty,
    }
    if intent_id:
        ledger.set_intent_target(conn, intent_id, target_qty, None, now)
    try:
        row_results = _call_write(gw, platform, target_code, [row], mode, reason_prefix)
    except Exception as exc:  # noqa: BLE001
        unknown = _is_unknown_receipt(exc)
        reason = ("unknown_receipt: " if unknown else "write_failed: ") + _error_reason(exc)
        _mark_item(conn, item_id, "failed", reason)
        if intent_id:
            ledger.update_intent(conn, intent_id, "unknown" if unknown else "failed", reason, now)
        return "failed", reason
    entry = row_results.get(_row_key(platform, target_code, row))
    if entry is None:
        _mark_item(conn, item_id, "skipped", "no_archive")
        if intent_id:
            ledger.update_intent(conn, intent_id, "applied", "no_archive", now)
        return "skipped", "no_archive"
    if entry.get("ok"):
        _mark_item(conn, item_id, "success", None)
        if intent_id:
            ledger.update_intent(conn, intent_id, "applied", None, now)
        ledger.record_write(
            conn,
            platform=platform,
            target_code=target_code,
            barcode=barcode,
            delta=delta,
            target_qty=target_qty,
            dry_run=False,
            task_id=task_id,
            item_id=item_id,
            now=now,
        )
        return "success", "retry_applied"
    reason = str(entry.get("error") or "write_rejected")
    _mark_item(conn, item_id, "failed", reason)
    if intent_id:
        ledger.update_intent(conn, intent_id, "failed", reason, now)
    return "failed", reason


def _row_key(platform: str, target_code: str, row: dict[str, Any]) -> str:
    return f"{target_code}|{row.get('sku_id') or row.get('barcode')}"


def _call_write(
    gw: Any, platform: str, target_code: str, chunk: list[dict[str, Any]], mode: str, reason_prefix: str
) -> dict[str, dict[str, Any]]:
    if platform == "riverb":
        rows = [
            {
                "warehouse_code": target_code,
                "sku_id": row["sku_id"],
                "barcode": row["barcode"],
                "target_qty": row["target_qty"],
            }
            for row in chunk
        ]
        payload = gw.riverb_abs_write(rows, f"{reason_prefix} broadcast", "omnisync_bot")
    elif platform == "swiftc":
        rows = [
            {
                "store_code": target_code,
                "sku_id": row["sku_id"],
                "spu_id": row.get("spu_id"),
                "barcode": row["barcode"],
                "target_qty": row["target_qty"],
            }
            for row in chunk
        ]
        payload = gw.swiftc_abs_write(rows, "omnisync_bot", 90001)
    else:
        rows = [
            {
                "store_code": target_code,
                "sku_id": row["sku_id"],
                "barcode": row["barcode"],
                "delta": row["delta"],
            }
            for row in chunk
        ]
        payload = gw.cloudx_delta_write(rows, f"{reason_prefix} broadcast")
    results: dict[str, dict[str, Any]] = {}
    for entry in payload.get("row_results") or []:
        if platform == "riverb":
            key = f"{entry.get('warehouse_code')}|{entry.get('sku_id')}"
        else:
            key = f"{entry.get('store_code')}|{entry.get('sku_id')}"
        results[key] = entry
    return results


def _mark_item(conn: sqlite3.Connection, item_id: str, status: str, reason: str | None) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE task_items SET status = ?, reason = ? WHERE item_id = ?",
            (status, reason, item_id),
        )
