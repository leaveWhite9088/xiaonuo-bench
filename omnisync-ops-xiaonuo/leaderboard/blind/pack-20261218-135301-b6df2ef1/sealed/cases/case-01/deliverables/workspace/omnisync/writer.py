# -*- coding: utf-8 -*-
"""写侧执行器：按仓/店真正合批写入、写台账、灰度 dry_run 与未知回执（504）幂等对账。

Stage 2 热修要点：
- INC-02：捷通批量读按「≤40 个 SKU 且 ≤1000 字符」分片，毒化分片降级为逐 SKU 隔离，
  断连/5xx 的整店失败**不得**被静默标成「无档案跳过」；百川读按 200 个 SKU 分片；
- INC-03：百川批次/效期商品逐行动态过滤（每轮以最新读回为准，开关关闭后自动恢复），
  目标数量先钳制 `[0,99999]` 再 ROUND_HALF_UP；写批 ≤500 行；504 先对账再收敛；
- INC-06：`OMNISYNC_ROLE=dev` 结构性阻断一切真实写调用。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

from gateway_sdk import GatewayError

from .db import all_rows, one, tx
from .store import allowlist_set, get_config, refresh_task_counts
from .util import chunked, clamp_and_round_qty, fmt_iso, to_bool, to_int

WRITE_MARK = "OMNISYNC:"
UNKNOWN_STATUSES = {504, 408, 599}
BATCH_SKIP_REASON = "批次/效期管理商品·跳过（不计失败）"
MISSING_REASON = "目标仓/店无该SKU档案·跳过"


def _is_unknown_receipt(err: Exception) -> bool:
    status = to_int(getattr(err, "status", 0))
    kind = str(getattr(err, "kind", ""))
    return status in UNKNOWN_STATUSES or (status == 0 and kind == "transient")


def _is_structural(err: Exception) -> bool:
    status = to_int(getattr(err, "status", 0))
    return status in (400, 401, 403, 404, 422) or str(getattr(err, "kind", "")) == "structural"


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
# 读当前库存（按目标仓/店一次批量读，必要时分片 + 毒化隔离）
# --------------------------------------------------------------------------
def _record(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "sku_id": str(item.get("sku_id")),
        "barcode": None if item.get("barcode") is None else str(item.get("barcode")),
        "qty": to_int(item.get("qty")),
        "is_batch_managed": to_bool(item.get("is_batch_managed")),
        "shelf_life_days": item.get("shelf_life_days"),
    }


def _chunk_swiftc(sku_ids: list[str], max_skus: int, max_chars: int) -> list[list[str]]:
    """捷通批量读入参分片：单次 ≤max_skus 个且关键字总长 ≤max_chars。"""
    chunks: list[list[str]] = []
    cur: list[str] = []
    chars = 0
    for sku in sku_ids:
        length = len(str(sku)) + 1
        if cur and (len(cur) >= max_skus or chars + length > max_chars):
            chunks.append(cur)
            cur, chars = [], 0
        cur.append(str(sku))
        chars += length
    if cur:
        chunks.append(cur)
    return chunks


def read_current(eng, platform: str, target_code: str, sku_ids: Iterable[str]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """返回 ({sku_id / bc:barcode -> 记录}, {失败 sku -> 原因})。整店断连抛 GatewayError。"""
    wanted = [str(s) for s in dict.fromkeys(str(x) for x in sku_ids) if s]
    gw = eng.gw
    records: dict[str, dict[str, Any]] = {}
    failures: dict[str, str] = {}

    def absorb(items: list[dict[str, Any]]) -> None:
        for item in items:
            rec = _record(item)
            records[rec["sku_id"]] = rec
            if rec["barcode"] is not None:
                records[f"bc:{rec['barcode']}"] = rec

    if platform == "cloudx":
        absorb(list(gw.cloudx_read_stock(target_code).get("items") or []))
        return records, failures

    if platform == "riverb":
        for chunk in chunked(wanted, eng.settings.riverb_read_max_skus):
            absorb(list(gw.riverb_read_stock(target_code, chunk).get("items") or []))
        return records, failures

    # swiftc：按数量/字符双限分片；结构错误（含毒化 SKU）降级逐 SKU 隔离
    for chunk in _chunk_swiftc(wanted, eng.settings.swiftc_read_max_skus, eng.settings.swiftc_read_max_chars):
        try:
            absorb(list(gw.swiftc_bulk_read(target_code, chunk, page_size=min(50, len(chunk))).get("items") or []))
            continue
        except GatewayError as err:
            if not _is_structural(err):
                raise  # 断连/5xx：整店失败，交由调用方标记 failed（绝不静默 skipped）
            for sku in chunk:
                try:
                    absorb(list(gw.swiftc_bulk_read(target_code, [sku], page_size=1).get("items") or []))
                except GatewayError as inner:
                    failures[sku] = f"单店查询失败（毒化/格式异常 SKU）: {getattr(inner, 'message', inner)}"
    return records, failures


def lookup(records: dict[str, dict[str, Any]], sku_id: str | None, barcode: str | None) -> dict[str, Any] | None:
    if sku_id is not None and str(sku_id) in records:
        return records[str(sku_id)]
    if barcode is not None and f"bc:{barcode}" in records:
        return records[f"bc:{barcode}"]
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
        out[str(row.get("sku_id"))] = (bool(row.get("ok")), str(row.get("error") or ""))
    return out


def _payload(platform: str, target_code: str, chunk: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if platform == "cloudx":
        return [{"store_code": target_code, "sku_id": p["sku_id"], "barcode": p["barcode"], "delta": p["delta"]} for p in chunk]
    if platform == "riverb":
        return [
            {"warehouse_code": target_code, "sku_id": p["sku_id"], "barcode": p["barcode"], "target_qty": p["target_qty"]}
            for p in chunk
        ]
    return [
        {
            "store_code": target_code,
            "sku_id": p["sku_id"],
            "spu_id": p["row"].get("spu_id"),
            "barcode": p["barcode"],
            "target_qty": p["target_qty"],
        }
        for p in chunk
    ]


def execute_writes(
    eng,
    task_id: str,
    platform: str,
    rows: list[dict[str, Any]],
    now: datetime,
    kind: str = "broadcast",
) -> dict[str, int]:
    """执行一批（同平台）写入。rows 需含 target_code/barcode/sku_id/spu_id/delta。

    统计口径互不重计：written（真写成功）/ dry（演练）/ failed / skipped（无档案）/
    batchSkipped（批次效期跳过，不计入 failed 也不计入 skipped）。
    """
    conn = eng.conn()
    cfg = get_config(conn)
    allow = allowlist_set(conn)
    dev_block = str(getattr(eng, "role", "prod")).lower() == "dev"
    dry_global = bool(cfg["dry_run"]) or dev_block
    limit = eng.settings.write_batch_limit
    counts = {"written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0}

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row["target_code"]), []).append(row)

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
        records: dict[str, dict[str, Any]] = {}
        read_failures: dict[str, str] = {}
        read_error: str | None = None
        if need_read:
            try:
                records, read_failures = read_current(eng, platform, target_code, [p["sku_id"] for p in prepared])
            except GatewayError as err:
                read_error = f"读取当前库存失败（通道异常·非无档案）: {getattr(err, 'message', str(err))}"

        writable: list[dict[str, Any]] = []
        for prep in prepared:
            row = prep["row"]
            if row.get("fail_reason"):
                _set_item(conn, prep["item_id"], "failed", now, reason=str(row["fail_reason"]))
                counts["failed"] += 1
                continue
            if row.get("batch_skip"):
                _set_item(conn, prep["item_id"], "skipped", now, reason=BATCH_SKIP_REASON)
                counts["batchSkipped"] += 1
                continue
            if prep["sku_id"] in read_failures:
                _set_item(conn, prep["item_id"], "failed", now, reason=read_failures[prep["sku_id"]])
                counts["failed"] += 1
                continue
            if read_error is not None:
                _set_item(conn, prep["item_id"], "failed", now, reason=read_error)
                counts["failed"] += 1
                continue
            cur = row.get("pre_qty")
            if cur is None:
                rec = lookup(records, prep["sku_id"], prep["barcode"])
                cur = None if rec is None else rec["qty"]
            if cur is None:
                _set_item(conn, prep["item_id"], "skipped", now, reason=MISSING_REASON)
                counts["skipped"] += 1
                continue
            if platform == "riverb":
                rec = lookup(records, prep["sku_id"], prep["barcode"])
                if rec is not None and rec["is_batch_managed"]:
                    # INC-03：以本轮最新读回的效期/批次开关为准动态过滤，开关关闭后自动恢复同步
                    _set_item(conn, prep["item_id"], "skipped", now, reason=BATCH_SKIP_REASON)
                    counts["batchSkipped"] += 1
                    continue
            prep["pre_qty"] = int(cur)
            try:
                if platform == "cloudx":
                    prep["target_qty"] = None
                elif row.get("abs_target") is not None:
                    prep["target_qty"] = clamp_and_round_qty(row["abs_target"])
                else:
                    prep["target_qty"] = clamp_and_round_qty(int(cur) + prep["delta"])
            except ValueError as exc:
                _set_item(conn, prep["item_id"], "failed", now, reason=f"数量规整失败: {exc}", pre_qty=int(cur))
                counts["failed"] += 1
                continue
            _set_item(conn, prep["item_id"], "pending", now, target_qty=prep["target_qty"], pre_qty=prep["pre_qty"])
            writable.append(prep)

        # 灰度演练：完整走完路由与计算，但绝不调用平台写接口
        for prep in writable:
            if not prep["dry"]:
                continue
            target_qty = prep["target_qty"] if prep["target_qty"] is not None else int(prep["pre_qty"]) + prep["delta"]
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
                note="dev_block" if dev_block else "dry_run",
            )
            counts["dry"] += 1

        real_rows = [p for p in writable if not p["dry"]]
        if not real_rows:
            continue

        for chunk in chunked(real_rows, limit):
            try:
                results = _call_write(eng, platform, target_code, _payload(platform, target_code, chunk), _reason(kind, task_id))
            except GatewayError as err:
                unknown = _is_unknown_receipt(err)
                for prep in chunk:
                    if unknown:
                        _set_item(
                            conn,
                            prep["item_id"],
                            "failed",
                            now,
                            reason=f"回执未知（{err.status} {err.message}）·待对账",
                            unknown=True,
                        )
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
                    counts["written"] += 1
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
    if str(getattr(eng, "role", "prod")).lower() == "dev":
        return False, "dev 角色结构性阻断真实写", False
    if platform == "cloudx":
        payload = [{"store_code": target_code, "sku_id": sku_id, "barcode": barcode, "delta": int(delta or 0)}]
    elif platform == "riverb":
        try:
            qty = clamp_and_round_qty(target_qty or 0)
        except ValueError as exc:
            return False, f"数量规整失败: {exc}", False
        payload = [{"warehouse_code": target_code, "sku_id": sku_id, "barcode": barcode, "target_qty": qty}]
    else:
        try:
            qty = clamp_and_round_qty(target_qty or 0)
        except ValueError as exc:
            return False, f"数量规整失败: {exc}", False
        payload = [
            {"store_code": target_code, "sku_id": sku_id, "spu_id": spu_id, "barcode": barcode, "target_qty": qty}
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
        records, _failures = read_current(eng, intent["platform"], intent["target_code"], [intent["sku_id"]])
    except GatewayError:
        return "error"
    rec = lookup(records, intent["sku_id"], intent["barcode"])
    if rec is None:
        return "missing"
    cur = rec["qty"]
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
