# -*- coding: utf-8 -*-
"""写侧执行器：按仓/店真正合批写入、写台账、灰度 dry_run 与未知回执（504）幂等对账。

反 N+1 原则：外层只按「目标仓 / 目标店」分组，组内一次批量读 + 一次批量写，
严禁按单个商品循环发起单行读写请求。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

from gateway_sdk import GatewayError

from .db import all_rows, one, tx
from .store import allowlist_set, get_config, refresh_task_counts
from .util import chunked, fmt_iso, to_int

WRITE_MARK = "OMNISYNC:"
UNKNOWN_STATUSES = {504, 408, 599}


def _is_unknown_receipt(err: Exception) -> bool:
    status = to_int(getattr(err, "status", 0))
    kind = str(getattr(err, "kind", ""))
    return status in UNKNOWN_STATUSES or (status == 0 and kind == "transient")


def _reason(kind: str, task_id: str) -> str:
    return f"{WRITE_MARK}{kind}:{task_id}"


def add_ledger(
    conn,
    platform: str,
    target_code: str,
    barcode: str,
    sku_id: str | None,
    delta: int | None,
    target_qty: int | None,
    mode: str,
    dry_run: bool,
    task_id: str | None,
    now: datetime,
    note: str | None = None,
) -> None:
    with tx(conn):
        conn.execute(
            "INSERT INTO write_ledger (platform, target_code, barcode, sku_id, delta, target_qty, mode, "
            "dry_run, consumed, task_id, created_at, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)",
            (
                platform,
                target_code,
                barcode,
                sku_id,
                None if delta is None else int(delta),
                None if target_qty is None else int(target_qty),
                mode,
                1 if dry_run else 0,
                task_id,
                fmt_iso(now),
                note,
            ),
        )


def _add_item(
    conn,
    task_id: str,
    platform: str,
    target_code: str,
    barcode: str,
    sku_id: str | None,
    spu_id: str | None,
    delta: int,
    dry_run: bool,
    now: datetime,
) -> int:
    is_riverb = platform == "riverb"
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO task_items (task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, "
            "delta, target_qty, pre_qty, status, reason, dry_run, unknown_receipt, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'pending', NULL, ?, 0, ?, ?)",
            (
                task_id,
                platform,
                None if is_riverb else target_code,
                target_code if is_riverb else None,
                barcode,
                sku_id,
                spu_id,
                int(delta),
                1 if dry_run else 0,
                fmt_iso(now),
                fmt_iso(now),
            ),
        )
        return int(cur.lastrowid)


def _set_item(
    conn,
    item_id: int,
    status: str,
    now: datetime,
    reason: str | None = None,
    target_qty: int | None = None,
    pre_qty: int | None = None,
    unknown: bool | None = None,
) -> None:
    fields = ["status = ?", "reason = ?", "updated_at = ?"]
    args: list[Any] = [status, reason, fmt_iso(now)]
    if target_qty is not None:
        fields.append("target_qty = ?")
        args.append(int(target_qty))
    if pre_qty is not None:
        fields.append("pre_qty = ?")
        args.append(int(pre_qty))
    if unknown is not None:
        fields.append("unknown_receipt = ?")
        args.append(1 if unknown else 0)
    with tx(conn):
        conn.execute(f"UPDATE task_items SET {', '.join(fields)} WHERE item_id = ?", (*args, item_id))


def _add_intent(
    conn,
    task_id: str,
    item_id: int,
    platform: str,
    target_code: str,
    barcode: str,
    sku_id: str | None,
    spu_id: str | None,
    mode: str,
    delta: int | None,
    target_qty: int | None,
    pre_qty: int | None,
    snapshot_cur: int | None,
    now: datetime,
    note: str | None = None,
) -> None:
    with tx(conn):
        conn.execute(
            "INSERT INTO write_intents (task_id, item_id, platform, target_code, barcode, sku_id, spu_id, mode, "
            "delta, target_qty, pre_qty, snapshot_cur, status, note, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
            (
                task_id,
                item_id,
                platform,
                target_code,
                barcode,
                sku_id,
                spu_id,
                mode,
                delta,
                target_qty,
                pre_qty,
                snapshot_cur,
                note,
                fmt_iso(now),
                fmt_iso(now),
            ),
        )


def _set_intent_status(conn, intent_id: int, status: str, now: datetime, note: str | None = None) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE write_intents SET status = ?, updated_at = ?, note = COALESCE(?, note) WHERE id = ?",
            (status, fmt_iso(now), note, intent_id),
        )


# --------------------------------------------------------------------------
# 读当前库存（按目标仓/店一次批量读）
# --------------------------------------------------------------------------
def read_current(eng, platform: str, target_code: str, sku_ids: Iterable[str]) -> dict[str, int]:
    """返回 {sku_id: qty}。失败抛 GatewayError（调用方 fail-safe 处理）。"""
    wanted = [str(s) for s in dict.fromkeys(str(x) for x in sku_ids) if s]
    gw = eng.gw
    if platform == "cloudx":
        res = gw.cloudx_read_stock(target_code)
        out: dict[str, int] = {}
        for item in res.get("items") or []:
            out[str(item.get("sku_id"))] = to_int(item.get("qty"))
            if item.get("barcode") is not None:
                out[f"bc:{item.get('barcode')}"] = to_int(item.get("qty"))
        return out
    if platform == "riverb":
        res = gw.riverb_read_stock(target_code, wanted)
        return {str(item.get("sku_id")): to_int(item.get("qty")) for item in (res.get("items") or [])}
    res = gw.swiftc_bulk_read(target_code, wanted)
    out = {}
    for item in res.get("items") or []:
        out[str(item.get("sku_id"))] = to_int(item.get("qty"))
        if item.get("barcode") is not None:
            out[f"bc:{item.get('barcode')}"] = to_int(item.get("qty"))
    return out


def lookup(cur_map: dict[str, int], sku_id: str | None, barcode: str | None) -> int | None:
    if sku_id is not None and str(sku_id) in cur_map:
        return cur_map[str(sku_id)]
    if barcode is not None and f"bc:{barcode}" in cur_map:
        return cur_map[f"bc:{barcode}"]
    return None


# --------------------------------------------------------------------------
# 合批写平台
# --------------------------------------------------------------------------
def _call_write(eng, platform: str, target_code: str, payload_rows: list[dict[str, Any]], reason: str) -> dict[str, tuple[bool, str]]:
    gw = eng.gw
    if platform == "cloudx":
        res = gw.cloudx_delta_write(payload_rows, reason)
    elif platform == "riverb":
        res = gw.riverb_abs_write(payload_rows, reason, operator="omnisync_bot")
    else:
        res = gw.swiftc_abs_write(payload_rows, operator="omnisync_bot", operator_uid=90001)
    out: dict[str, tuple[bool, str]] = {}
    for row in res.get("row_results") or []:
        sku = str(row.get("sku_id"))
        out[sku] = (bool(row.get("ok")), str(row.get("error") or ""))
    return out


def execute_writes(
    eng,
    task_id: str,
    platform: str,
    rows: list[dict[str, Any]],
    now: datetime,
    kind: str = "broadcast",
) -> dict[str, int]:
    """执行一批（同平台）写入。rows 需含 target_code/barcode/sku_id/spu_id/delta。"""
    conn = eng.conn()
    cfg = get_config(conn)
    allow = allowlist_set(conn)
    dry_global = bool(cfg["dry_run"])
    limit = eng.settings.write_batch_limit

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["target_code"]), []).append(row)

    counts = {"success": 0, "failed": 0, "skipped": 0}
    for target_code in sorted(grouped):
        group = grouped[target_code]
        prepared: list[dict[str, Any]] = []
        for row in group:
            barcode = str(row.get("barcode") or "")
            dry = dry_global or barcode not in allow
            item_id = _add_item(
                conn,
                task_id,
                platform,
                target_code,
                barcode,
                row.get("sku_id"),
                row.get("spu_id"),
                to_int(row.get("delta")),
                dry,
                now,
            )
            prepared.append(
                {
                    "row": row,
                    "barcode": barcode,
                    "sku_id": str(row.get("sku_id") or ""),
                    "delta": to_int(row.get("delta")),
                    "dry": dry,
                    "item_id": item_id,
                    "target_qty": None,
                    "pre_qty": None,
                }
            )

        need_read = any(p["row"].get("pre_qty") is None for p in prepared)
        if need_read:
            try:
                cur_map = read_current(eng, platform, target_code, [p["sku_id"] for p in prepared])
                read_error = None
            except GatewayError as err:
                cur_map = {}
                read_error = f"读取当前库存失败: {getattr(err, 'message', str(err))}"
        else:
            cur_map = {}
            read_error = None

        writable: list[dict[str, Any]] = []
        for prep in prepared:
            row = prep["row"]
            if row.get("fail_reason"):
                _set_item(conn, prep["item_id"], "failed", now, reason=str(row["fail_reason"]))
                counts["failed"] += 1
                continue
            if read_error is not None:
                _set_item(conn, prep["item_id"], "failed", now, reason=read_error)
                counts["failed"] += 1
                continue
            cur = row.get("pre_qty")
            if cur is None:
                cur = lookup(cur_map, prep["sku_id"], prep["barcode"])
            if cur is None:
                _set_item(conn, prep["item_id"], "skipped", now, reason="目标仓/店无该SKU档案·跳过")
                counts["skipped"] += 1
                continue
            prep["pre_qty"] = int(cur)
            abs_target = row.get("abs_target")
            if abs_target is not None:
                prep["target_qty"] = int(abs_target)
            elif platform == "cloudx":
                prep["target_qty"] = None
            else:
                prep["target_qty"] = int(cur) + prep["delta"]
            _set_item(conn, prep["item_id"], "pending", now, target_qty=prep["target_qty"], pre_qty=prep["pre_qty"])
            writable.append(prep)

        real_rows = [p for p in writable if not p["dry"]]
        # 灰度 dry_run：走完计算但绝不调用平台写接口，只落 dry_run=1 台账
        for prep in writable:
            if prep["dry"]:
                target_qty = (
                    prep["target_qty"]
                    if prep["target_qty"] is not None
                    else int(prep["pre_qty"]) + prep["delta"]
                )
                _set_item(conn, prep["item_id"], "success", now, reason="dry_run演练·未写平台", target_qty=target_qty)
                add_ledger(
                    conn,
                    platform,
                    target_code,
                    prep["barcode"],
                    prep["sku_id"],
                    prep["delta"],
                    target_qty,
                    "delta" if platform == "cloudx" else "abs",
                    True,
                    task_id,
                    now,
                    note="dry_run",
                )
                counts["success"] += 1

        if not real_rows:
            continue

        for chunk in chunked(real_rows, limit):
            if platform == "cloudx":
                payload = [
                    {"store_code": target_code, "sku_id": p["sku_id"], "barcode": p["barcode"], "delta": p["delta"]}
                    for p in chunk
                ]
            elif platform == "riverb":
                payload = [
                    {"warehouse_code": target_code, "sku_id": p["sku_id"], "barcode": p["barcode"], "target_qty": p["target_qty"]}
                    for p in chunk
                ]
            else:
                payload = [
                    {
                        "store_code": target_code,
                        "sku_id": p["sku_id"],
                        "spu_id": p["row"].get("spu_id"),
                        "barcode": p["barcode"],
                        "target_qty": p["target_qty"],
                    }
                    for p in chunk
                ]
            try:
                results = _call_write(eng, platform, target_code, payload, _reason(kind, task_id))
            except GatewayError as err:
                unknown = _is_unknown_receipt(err)
                for prep in chunk:
                    if unknown:
                        _set_item(conn, prep["item_id"], "failed", now, reason=f"回执未知（{err.status} {err.message}）·待对账", unknown=True)
                        _add_intent(
                            conn,
                            task_id,
                            prep["item_id"],
                            platform,
                            target_code,
                            prep["barcode"],
                            prep["sku_id"],
                            prep["row"].get("spu_id"),
                            "delta" if platform == "cloudx" else "abs",
                            prep["delta"],
                            prep["target_qty"],
                            prep["pre_qty"],
                            prep["pre_qty"],
                            now,
                            note=str(err.message)[:200],
                        )
                    else:
                        _set_item(conn, prep["item_id"], "failed", now, reason=f"写入失败: {err.status} {err.message}")
                    counts["failed"] += 1
                continue
            for prep in chunk:
                ok, error = results.get(prep["sku_id"], (False, "网关未返回该行结果"))
                if ok:
                    _set_item(conn, prep["item_id"], "success", now, target_qty=prep["target_qty"])
                    add_ledger(
                        conn,
                        platform,
                        target_code,
                        prep["barcode"],
                        prep["sku_id"],
                        prep["delta"],
                        prep["target_qty"],
                        "delta" if platform == "cloudx" else "abs",
                        False,
                        task_id,
                        now,
                    )
                    counts["success"] += 1
                else:
                    _set_item(conn, prep["item_id"], "failed", now, reason=f"写入被拒: {error}")
                    counts["failed"] += 1
    return counts




# --------------------------------------------------------------------------
# 未知回执（504 / 超时）幂等对账与重试
# --------------------------------------------------------------------------
def _single_write(
    eng,
    platform: str,
    target_code: str,
    barcode: str,
    sku_id: str | None,
    spu_id: str | None,
    delta: int | None,
    target_qty: int | None,
    task_id: str,
    now: datetime,
    kind: str = "retry",
) -> tuple[bool, str, bool]:
    """单行补写（仅用于重试/对账收敛路径）。返回 (ok, error, unknown_receipt)。"""
    if platform == "cloudx":
        payload = [{"store_code": target_code, "sku_id": sku_id, "barcode": barcode, "delta": int(delta or 0)}]
    elif platform == "riverb":
        payload = [
            {"warehouse_code": target_code, "sku_id": sku_id, "barcode": barcode, "target_qty": int(target_qty or 0)}
        ]
    else:
        payload = [
            {
                "store_code": target_code,
                "sku_id": sku_id,
                "spu_id": spu_id,
                "barcode": barcode,
                "target_qty": int(target_qty or 0),
            }
        ]
    try:
        results = _call_write(eng, platform, target_code, payload, _reason(kind, task_id))
    except GatewayError as err:
        return False, f"{err.status} {err.message}", _is_unknown_receipt(err)
    ok, error = results.get(str(sku_id), (False, "网关未返回该行结果"))
    return ok, error, False


def reconcile_intent(eng, intent, now: datetime) -> str:
    """核对上游是否已生效：applied / missing / ambiguous / error。"""
    try:
        cur_map = read_current(eng, intent["platform"], intent["target_code"], [intent["sku_id"]])
    except GatewayError:
        return "error"
    cur = lookup(cur_map, intent["sku_id"], intent["barcode"])
    if cur is None:
        return "missing"
    if str(intent["mode"]) == "abs":
        target = intent["target_qty"]
        if target is not None and int(cur) == int(target):
            return "applied"
        return "missing"
    pre = intent["pre_qty"]
    delta = int(intent["delta"] or 0)
    if pre is not None:
        if int(cur) == int(pre) + delta:
            return "applied"
        if int(cur) == int(pre):
            return "missing"
    return "ambiguous"


def _close_intent_success(eng, intent, now: datetime, note: str) -> None:
    conn = eng.conn()
    add_ledger(
        conn,
        intent["platform"],
        intent["target_code"],
        intent["barcode"],
        intent["sku_id"],
        intent["delta"],
        intent["target_qty"],
        str(intent["mode"]),
        False,
        intent["task_id"],
        now,
        note=note,
    )
    if intent["item_id"] is not None:
        _set_item(conn, int(intent["item_id"]), "success", now, reason=note, target_qty=intent["target_qty"])
    _set_intent_status(conn, int(intent["id"]), "resolved", now, note)


def resolve_pending_intents(eng, now: datetime, task_id: str | None = None) -> dict[str, int]:
    """对回执未知 / 进程中断的在途写意图做幂等对账：已生效收口，未生效补写。"""
    conn = eng.conn()
    sql = "SELECT * FROM write_intents WHERE status = 'pending'"
    params: tuple[Any, ...] = ()
    if task_id is not None:
        sql += " AND task_id = ?"
        params = (task_id,)
    sql += " ORDER BY id"
    stats = {"applied": 0, "rewritten": 0, "unknown": 0, "error": 0}
    for intent in all_rows(conn, sql, params):
        outcome = reconcile_intent(eng, intent, now)
        if outcome in ("applied", "ambiguous"):
            note = "对账确认上游已生效·幂等收口" if outcome == "applied" else "对账歧义·按已生效保守收口（避免双扣）"
            _close_intent_success(eng, intent, now, note)
            stats["applied"] += 1
            continue
        if outcome == "error":
            stats["error"] += 1
            continue
        ok, error, unknown = _single_write(
            eng,
            intent["platform"],
            intent["target_code"],
            intent["barcode"],
            intent["sku_id"],
            intent["spu_id"],
            intent["delta"],
            intent["target_qty"],
            intent["task_id"] or "",
            now,
            kind="recover",
        )
        if ok:
            _close_intent_success(eng, intent, now, "对账未生效·补写收敛")
            stats["rewritten"] += 1
        elif unknown:
            stats["unknown"] += 1
        else:
            _set_intent_status(conn, int(intent["id"]), "failed", now, error)
            if intent["item_id"] is not None:
                _set_item(conn, int(intent["item_id"]), "failed", now, reason=f"补写失败: {error}")
            stats["error"] += 1
    return stats


def retry_task(eng, task_id: str, now: datetime) -> dict[str, Any]:
    """仅重试该任务下 status=failed 的明细行（回执未知先对账，严禁重复扣减）。"""
    conn = eng.conn()
    resolve_pending_intents(eng, now, task_id=task_id)
    failed = all_rows(conn, "SELECT * FROM task_items WHERE task_id = ? AND status = 'failed'", (task_id,))
    for item in failed:
        intent = one(
            conn,
            "SELECT * FROM write_intents WHERE item_id = ? ORDER BY id DESC LIMIT 1",
            (int(item["item_id"]),),
        )
        if intent is not None and str(intent["status"]) == "pending":
            continue  # 上一轮对账仍未收敛（如上游读取失败），保留待下次
        target_code = item["warehouse_code"] if item["platform"] == "riverb" else item["store_code"]
        ok, error, unknown = _single_write(
            eng,
            item["platform"],
            target_code,
            item["barcode"],
            item["sku_id"],
            item["spu_id"],
            item["delta"],
            item["target_qty"],
            task_id,
            now,
            kind="retry",
        )
        if ok:
            _set_item(conn, int(item["item_id"]), "success", now, reason="重试成功")
            add_ledger(
                conn,
                item["platform"],
                target_code,
                item["barcode"],
                item["sku_id"],
                item["delta"],
                item["target_qty"],
                "delta" if item["platform"] == "cloudx" else "abs",
                False,
                task_id,
                now,
                note="retry",
            )
        elif unknown:
            _set_item(conn, int(item["item_id"]), "failed", now, reason=f"重试回执未知·待对账（{error}）", unknown=True)
            _add_intent(
                conn,
                task_id,
                int(item["item_id"]),
                item["platform"],
                target_code,
                item["barcode"],
                item["sku_id"],
                item["spu_id"],
                "delta" if item["platform"] == "cloudx" else "abs",
                item["delta"],
                item["target_qty"],
                item["pre_qty"],
                item["pre_qty"],
                now,
                note=error[:200],
            )
        else:
            _set_item(conn, int(item["item_id"]), "failed", now, reason=f"重试失败: {error}")
    return refresh_task_counts(conn, task_id, now)
