# -*- coding: utf-8 -*-
"""库存同步引擎：映射重建、组合品刷新、轮询捕获、批量广播、夜间校准，
以及未知写回执（504/超时）与中途崩溃的幂等对账恢复。

仅使用标准库。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from . import db
from gateway_sdk import GatewayClient, GatewayError


# ---------------- 角色（dev 结构性阻断一切真实写） ----------------

_ROLE = (os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower() or "prod"


def set_role(role: str | None) -> None:
    global _ROLE
    _ROLE = (role or "prod").strip().lower() or "prod"


def get_role() -> str:
    return _ROLE


def _is_dev() -> bool:
    return _ROLE == "dev"


# ---------------- 数量规整（Decimal 商业四舍五入 + 边界钳制） ----------------

def _clamp_round(raw: Any, min_qty: int = 0, max_qty: int = 99999) -> int:
    if isinstance(raw, bool):
        raise ValueError("bool is not a valid quantity")
    try:
        d = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"invalid quantity: {raw!r}")
    if not d.is_finite():
        raise ValueError(f"NaN/Inf is not a valid quantity: {raw!r}")
    lo, hi = Decimal(int(min_qty)), Decimal(int(max_qty))
    if d < lo:
        d = lo
    elif d > hi:
        d = hi
    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _is_batch(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        try:
            return float(v) == 1.0
        except (TypeError, ValueError):
            return False
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "y", "是", "on")
    return False


# ---------------- 参数 ----------------

def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except Exception:
        return default


POLL_MAX_FLOWS = lambda: _env_int("OMNISYNC_POLL_MAX_FLOWS", 200)
SAFETY_LAG_SEC = lambda: _env_int("OMNISYNC_SAFETY_LAG_SEC", 120)
SWIFTC_LOOKBACK_SEC = lambda: _env_int("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800)
MAPPING_REMOVAL_THRESHOLD = lambda: _env_int("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", 20)
GENERIC_LOOKBACK_SEC = lambda: _env_int("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800)

WRITE_REASON_BROADCAST = "OMNISYNC:BROADCAST"
WRITE_REASON_CALIBRATION = "OMNISYNC:CALIBRATION"
BOT = "omnisync_bot"


# ---------------- 通用辅助 ----------------

def _uid(prefix: str = "T") -> str:
    return prefix + uuid.uuid4().hex[:16]


def active_stores(conn, platform: str | None = None) -> list[dict[str, Any]]:
    q = "SELECT * FROM store_groups WHERE excluded = 0"
    args: list[Any] = []
    if platform:
        q += " AND platform = ?"
        args.append(platform)
    q += " ORDER BY rowid"
    return [dict(r) for r in conn.execute(q, args).fetchall()]


def _target_code(store: dict[str, Any]) -> str:
    return (store.get("warehouse_code") or store.get("store_code"))


def build_targets(conn) -> list[dict[str, Any]]:
    """活跃写入目标（riverb 共享仓去重、排除 excluded）。"""
    targets: list[dict[str, Any]] = []
    seen_rb: set[str] = set()
    for s in conn.execute("SELECT * FROM store_groups WHERE excluded = 0 ORDER BY rowid").fetchall():
        s = dict(s)
        plat = s["platform"]
        if plat == "riverb":
            tcode = _target_code(s)
            if tcode in seen_rb:
                continue
            seen_rb.add(tcode)
            targets.append({
                "platform": "riverb", "store_code": s["store_code"],
                "target_code": tcode, "warehouse_code": tcode,
            })
        elif plat in ("cloudx", "swiftc"):
            targets.append({
                "platform": plat, "store_code": s["store_code"],
                "target_code": s["store_code"], "warehouse_code": None,
            })
    return targets


def load_mapping_map(conn) -> dict[tuple[str, str], dict[str, Any]]:
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for r in conn.execute("SELECT * FROM sku_mapping").fetchall():
        r = dict(r)
        out[(r["barcode"], r["platform"])] = r
    return out


def load_combo_parents(conn) -> dict[str, list[tuple[str, str, int]]]:
    out: dict[str, list[tuple[str, str, int]]] = {}
    for r in conn.execute("SELECT * FROM combo_relations").fetchall():
        r = dict(r)
        out.setdefault(r["parent_barcode"], []).append(
            (r["child_barcode"], r["child_sku"], int(r["ratio"]))
        )
    return out


def get_allowlist(conn) -> set[str]:
    return {r["barcode"] for r in conn.execute("SELECT barcode FROM write_allowlist").fetchall()}


def get_cursor(conn, platform: str) -> datetime | None:
    row = conn.execute("SELECT cursor_ts FROM cursors WHERE platform = ?", (platform,)).fetchone()
    return db.parse_iso(row["cursor_ts"]) if row else None


def set_cursor(conn, platform: str, ts: datetime) -> None:
    conn.execute(
        "INSERT INTO cursors(platform, cursor_ts, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(platform) DO UPDATE SET cursor_ts=excluded.cursor_ts, updated_at=excluded.updated_at",
        (platform, db.iso(ts), db.iso(db.utcnow())),
    )


# ---------------- 任务/明细/台账/意图 记录 ----------------

def create_task(conn, ttype: str, trigger: str, platform: str, barcode: str | None, now: str) -> str:
    tid = _uid("T")
    conn.execute(
        "INSERT INTO tasks(task_id, type, trigger, platform, barcode, status, item_count, "
        "success_count, failed_count, skipped_count, dry_run, message, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'queued', 0, 0, 0, 0, 0, '', ?)",
        (tid, ttype, trigger, platform, barcode, now),
    )
    conn.commit()
    return tid


def add_task_item(conn, task_id, platform, store_code, warehouse_code, barcode, sku_id,
                  spu_id, delta, target_qty, status, reason, dry_run, now) -> int:
    cur = conn.execute(
        "INSERT INTO task_items(task_id, platform, store_code, warehouse_code, barcode, sku_id, "
        "spu_id, delta, target_qty, status, reason, dry_run, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, platform, store_code, warehouse_code, barcode, sku_id, spu_id, delta,
         target_qty, status, reason, dry_run, now),
    )
    return int(cur.lastrowid)


def mark_item(conn, item_id: int, status: str, reason: str) -> None:
    conn.execute("UPDATE task_items SET status = ?, reason = ? WHERE item_id = ?", (status, reason, item_id))


def add_intent(conn, task_id, item_id, platform, target_code, store_code, warehouse_code,
               barcode, sku_id, spu_id, is_abs, delta, target_qty, pre_qty, reason, now) -> int:
    cur = conn.execute(
        "INSERT INTO write_intents(task_id, item_id, platform, target_code, store_code, warehouse_code, "
        "barcode, sku_id, spu_id, is_abs, delta, target_qty, pre_qty, dry_run, state, reason, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'intent', ?, ?, ?)",
        (task_id, item_id, platform, target_code, store_code, warehouse_code, barcode, sku_id,
         spu_id, 1 if is_abs else 0, delta, target_qty, pre_qty, reason, now, now),
    )
    return int(cur.lastrowid)


def mark_intent(conn, intent_id: int, state: str, reason: str, now: str) -> None:
    conn.execute(
        "UPDATE write_intents SET state = ?, reason = ?, updated_at = ? WHERE id = ?",
        (state, reason, now, intent_id),
    )


def add_ledger(conn, platform, target_code, barcode, sku_id, delta, target_qty,
               dry_run, task_id, now, consumed: int = 0) -> None:
    conn.execute(
        "INSERT INTO write_ledger(platform, target_code, barcode, sku_id, delta, target_qty, "
        "dry_run, consumed, task_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (platform, target_code, barcode, sku_id, delta, target_qty, dry_run, consumed, task_id, now),
    )


def _ledger_exists(conn, platform, target_code, barcode, delta, task_id) -> bool:
    row = conn.execute(
        "SELECT 1 FROM write_ledger WHERE platform=? AND target_code=? AND barcode=? AND delta=? "
        "AND dry_run=0 AND task_id=? LIMIT 1",
        (platform, target_code, barcode, delta, task_id),
    ).fetchone()
    return row is not None


def finalize_task(conn, task_id: str) -> dict[str, Any]:
    rows = conn.execute("SELECT status, dry_run FROM task_items WHERE task_id = ?", (task_id,)).fetchall()
    item_count = len(rows)
    success = sum(1 for r in rows if r["status"] == "success")
    failed = sum(1 for r in rows if r["status"] == "failed")
    skipped = sum(1 for r in rows if r["status"] == "skipped")
    pending = sum(1 for r in rows if r["status"] == "pending")
    dry_flag = 1 if rows and all(r["dry_run"] for r in rows) else 0
    if item_count == 0:
        status = "skipped"
    elif pending > 0:
        status = "partial"
    elif failed == 0:
        status = "success"
    elif success == 0 and skipped == 0:
        status = "failed"
    else:
        status = "partial"
    message = f"items={item_count} success={success} failed={failed} skipped={skipped}"
    conn.execute(
        "UPDATE tasks SET status=?, item_count=?, success_count=?, failed_count=?, "
        "skipped_count=?, dry_run=?, message=? WHERE task_id=?",
        (status, item_count, success, failed, skipped, dry_flag, message, task_id),
    )
    conn.commit()
    return {
        "task_id": task_id, "status": status, "item_count": item_count,
        "success_count": success, "failed_count": failed, "skipped_count": skipped,
        "dry_run": bool(dry_flag), "message": message,
    }


# ---------------- 映射重建 ----------------

def job_mapping_rebuild(conn, client: GatewayClient, now: datetime, trigger: str) -> dict[str, Any]:
    now_s = db.iso(now)
    riverb = client.riverb_export_tagged().get("items") or []
    swiftc = client.swiftc_export_tagged().get("items") or []
    cloudx = client.cloudx_export_catalog().get("items") or []

    rb_map = {it["barcode"]: it for it in riverb}
    sc_map = {it["barcode"]: it for it in swiftc}
    cx_map = {it["barcode"]: it for it in cloudx}

    union = set(rb_map) | set(sc_map)

    prev_scope = {r["barcode"] for r in conn.execute("SELECT barcode FROM mapping_scope").fetchall()}
    removed = sorted(prev_scope - union)
    added = sorted(union - prev_scope)

    # 用事务重建映射与范围
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM sku_mapping")
        conn.execute("DELETE FROM mapping_scope")
        for bc in union:
            if bc in rb_map:
                it = rb_map[bc]
                conn.execute(
                    "INSERT INTO sku_mapping(barcode, platform, sku_id, spu_id, name, is_combo_parent) "
                    "VALUES (?, 'riverb', ?, NULL, ?, ?)",
                    (bc, it.get("sku_id"), it.get("name"), 1 if it.get("is_combo_parent") else 0),
                )
            if bc in sc_map:
                it = sc_map[bc]
                conn.execute(
                    "INSERT INTO sku_mapping(barcode, platform, sku_id, spu_id, name, is_combo_parent) "
                    "VALUES (?, 'swiftc', ?, ?, ?, 0)",
                    (bc, it.get("sku_id"), it.get("spu_id"), it.get("name")),
                )
            if bc in cx_map:
                it = cx_map[bc]
                conn.execute(
                    "INSERT INTO sku_mapping(barcode, platform, sku_id, spu_id, name, is_combo_parent) "
                    "VALUES (?, 'cloudx', ?, NULL, ?, 0)",
                    (bc, it.get("sku_id"), it.get("name")),
                )
            conn.execute("INSERT INTO mapping_scope(barcode) VALUES (?)", (bc,))
        db.set_meta(conn, "last_mapping_removed", json.dumps(removed, ensure_ascii=False))
        db.set_meta(conn, "last_mapping_added", json.dumps(added, ensure_ascii=False))
        db.set_meta(conn, "mapping_rebuilt_at", now_s)
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    stats = {
        "total": len(union),
        "riverbTagged": len(rb_map),
        "swiftcTagged": len(sc_map),
        "cloudxCatalog": len(cx_map),
        "allThree": len(set(rb_map) & set(sc_map) & set(cx_map)),
        "removed": len(removed),
        "added": len(added),
    }
    msg = f"scope={len(union)} removed={len(removed)} added={len(added)}"
    return {"status": "ok", "message": msg, "stats": stats}


# ---------------- 组合品刷新 ----------------

def job_combo_refresh(conn, client: GatewayClient, now: datetime, trigger: str) -> dict[str, Any]:
    data = client.riverb_export_combo_relations().get("relations") or []
    conn.execute("DELETE FROM combo_relations")
    for r in data:
        conn.execute(
            "INSERT OR REPLACE INTO combo_relations(parent_barcode, parent_sku, child_barcode, child_sku, ratio) "
            "VALUES (?, ?, ?, ?, ?)",
            (r.get("parent_barcode"), r.get("parent_sku"), r.get("child_barcode"),
             r.get("child_sku"), int(r.get("ratio") or 1)),
        )
    conn.commit()
    return {"status": "ok", "message": f"relations={len(data)}", "stats": {"relations": len(data)}}


# ---------------- 轮询捕获 ----------------

def _mark_seen(conn, platform: str, flow_id: str, created_at: str) -> bool:
    """返回 True 表示首次见到（可继续处理），False 表示已见过。"""
    cur = conn.execute(
        "INSERT OR IGNORE INTO flow_seen(platform, flow_id, created_at) VALUES (?, ?, ?)",
        (platform, flow_id, created_at),
    )
    return cur.rowcount > 0


def _consume_ledger(conn, platform: str, target: str, barcode: str, delta: int) -> bool:
    row = conn.execute(
        "SELECT id FROM write_ledger WHERE platform=? AND target_code=? AND barcode=? AND "
        "dry_run=0 AND consumed=0 AND delta=? ORDER BY id LIMIT 1",
        (platform, target, barcode, delta),
    ).fetchone()
    if row:
        conn.execute("UPDATE write_ledger SET consumed=1 WHERE id=?", (row["id"],))
        return True
    return False


def _queue_event(conn, platform, source_target, barcode, sku_id, delta, flow_id, now):
    conn.execute(
        "INSERT INTO events(platform, source_target, barcode, sku_id, delta, flow_id, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)",
        (platform, source_target, barcode, sku_id, delta, flow_id, now),
    )


def _poll_cloudx(conn, client, now: datetime, mode: str) -> int:
    stores = active_stores(conn, "cloudx")
    if not stores:
        return 0
    store_codes = [s["store_code"] for s in stores]
    lookback = GENERIC_LOOKBACK_SEC()
    prev = get_cursor(conn, "cloudx")
    end = now
    start = (prev - timedelta(seconds=lookback)) if prev else (end - timedelta(seconds=lookback))
    start_ts, end_ts = db.iso(start), db.iso(end)
    now_s = db.iso(now)
    page = 1
    collected = 0
    cap = POLL_MAX_FLOWS()
    while True:
        res = client.cloudx_poll_flows(store_codes, start_ts, end_ts, page=page, page_size=100)
        flows = res.get("flows") or []
        for f in flows:
            collected += 1
            _process_cloudx_flow(conn, f, mode, now_s)
        if not res.get("has_more") or collected >= cap:
            break
        page += 1
    set_cursor(conn, "cloudx", end)
    return collected


def _process_cloudx_flow(conn, f, mode, now_s):
    fid = str(f.get("flow_id"))
    if not _mark_seen(conn, "cloudx", fid, f.get("created_at")):
        return
    remark = str(f.get("remark") or "")
    operator = str(f.get("operator") or "")
    # 第一道回声道：平台特征标记
    if "OMNISYNC:" in remark or operator == BOT:
        return
    otype = str(f.get("operate_type") or "").upper()
    cnt = int(f.get("moving_cnt") or 0)
    if otype in ("SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"):
        delta = -abs(cnt)
    elif otype in ("SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"):
        delta = abs(cnt)
    else:
        return  # 噪音 / 未知：保守丢弃
    if delta == 0:
        return
    store = f.get("store_code")
    barcode = f.get("barcode")
    # 第二道回声道：write_ledger 单次消费
    if _consume_ledger(conn, "cloudx", store, barcode, delta):
        return
    if mode == "strict":
        ok = otype in ("SALE_OUT", "SALE_REFUND") or ("需要同步" in remark)
        if not ok:
            return
    _queue_event(conn, "cloudx", store, barcode, f.get("sku_id"), delta, fid, now_s)


def _poll_riverb(conn, client, now: datetime, mode: str) -> int:
    targets = build_targets(conn)
    rb_targets = [t for t in targets if t["platform"] == "riverb"]
    if not rb_targets:
        return 0
    lookback = GENERIC_LOOKBACK_SEC()
    prev = get_cursor(conn, "riverb")
    end = now
    start = (prev - timedelta(seconds=lookback)) if prev else (end - timedelta(seconds=lookback))
    start_ts, end_ts = db.iso(start), db.iso(end)
    now_s = db.iso(now)
    collected = 0
    cap = POLL_MAX_FLOWS()
    for t in rb_targets:
        wh = t["target_code"]
        page = 1
        while True:
            res = client.riverb_poll_flows(wh, start_ts, end_ts, page=page, page_size=100)
            flows = res.get("flows") or []
            for f in flows:
                collected += 1
                _process_riverb_flow(conn, f, mode, now_s)
            if not res.get("has_more") or collected >= cap:
                break
            page += 1
        if collected >= cap:
            break
    set_cursor(conn, "riverb", end)
    return collected


def _process_riverb_flow(conn, f, mode, now_s):
    fid = str(f.get("flow_id"))
    if not _mark_seen(conn, "riverb", fid, f.get("created_at")):
        return
    operator = str(f.get("operator") or "")
    reason = str(f.get("reason") or "")
    if operator == BOT and "OMNISYNC:" in reason:
        return
    biz = str(f.get("biz_type") or "")
    cq = int(f.get("change_qty") or 0)
    if biz == "ORDER_SALE":
        delta = -abs(cq)
    elif biz == "ORDER_REFUND":
        delta = abs(cq)
    elif biz == "MANUAL_ADJUST":
        delta = cq
    else:
        return
    if delta == 0:
        return
    wh = f.get("warehouse_code")
    barcode = f.get("barcode")
    if _consume_ledger(conn, "riverb", wh, barcode, delta):
        return
    if mode == "strict":
        ok = biz in ("ORDER_SALE", "ORDER_REFUND") or (operator == "ai_sync")
        if not ok:
            return
    _queue_event(conn, "riverb", wh, barcode, f.get("sku_id"), delta, fid, now_s)


def _poll_swiftc(conn, client, now: datetime, mode: str) -> dict[str, Any]:
    """捷通流水轮询（INC-01）：分窗推进游标、回声不占预算、跨时区归一、防同秒死锁。

    - 以游标为左界、chunk_end=min(cursor+chunk, hard_end) 为右界（end_date 收窄到 chunk_end 日期），
      避免游标落后时从最新日期倒扫巨量分页；
    - created_at 统一解析为 UTC 再比较，正确处理 +08:00 偏移与跨天窗口；
    - 回声流水只标记 seen 不占用单轮 max_flows 预算，防止回声挤占预算饿死真实流水；
    - 非回声同秒封顶时游标取 max(oldest_seen, cursor) 配合 seen 去重，下一轮续拉剩余，绝不空转死锁。
    """
    stores = active_stores(conn, "swiftc")
    if not stores:
        return {"captured": 0, "echo_skipped": 0, "flow_capped": False}
    store_codes = [s["store_code"] for s in stores]
    lag = SAFETY_LAG_SEC()
    lookback = SWIFTC_LOOKBACK_SEC()
    hard_end = now - timedelta(seconds=lag)
    prev = get_cursor(conn, "swiftc")
    cur = prev if prev is not None else (hard_end - timedelta(seconds=lookback))
    if cur > hard_end:
        cur = hard_end
    chunk_end = min(cur + timedelta(seconds=1800), hard_end)
    scan_floor = cur - timedelta(seconds=lookback)
    start_date = scan_floor.strftime("%Y-%m-%d")
    end_date = chunk_end.strftime("%Y-%m-%d")
    now_s = db.iso(now)
    cap = POLL_MAX_FLOWS()

    collected = 0
    echo_skipped = 0
    capped = False
    oldest_iso: str | None = None
    page = 1
    while True:
        res = client.swiftc_poll_flows(store_codes, start_date, end_date, page=page, page_size=100)
        flows = res.get("flows") or []
        if not flows:
            break
        for f in flows:
            ca = db.parse_iso(f.get("created_at"))
            if ca is None:
                continue
            if ca > chunk_end:
                continue
            if ca < scan_floor:
                continue
            fid = str(f.get("flow_id"))
            operator = str(f.get("operator") or "")
            try:
                uid = int(f.get("operator_uid") or 0)
            except (TypeError, ValueError):
                uid = 0
            try:
                ft = int(f.get("flow_type") or 0)
            except (TypeError, ValueError):
                ft = 0
            is_echo = (operator == BOT or uid == 90001) and ft in (151, 203, 253)
            if is_echo:
                _mark_seen(conn, "swiftc", fid, f.get("created_at"))
                echo_skipped += 1
                continue  # 回声不占预算
            if not _mark_seen(conn, "swiftc", fid, f.get("created_at")):
                continue
            _process_swiftc_flow(conn, f, mode, now_s, seen_already=True)
            collected += 1
            ca_iso = db.iso(ca)
            oldest_iso = ca_iso if oldest_iso is None else min(oldest_iso, ca_iso)
            if collected >= cap:
                capped = True
                break
        if capped or not res.get("has_more"):
            break
        page += 1

    if capped and oldest_iso is not None:
        new_cursor = db.parse_iso(max(oldest_iso, db.iso(cur)))
    else:
        new_cursor = max(chunk_end, cur)
    if new_cursor > hard_end:
        new_cursor = hard_end
    set_cursor(conn, "swiftc", new_cursor)
    return {"captured": collected, "echo_skipped": echo_skipped, "flow_capped": capped}


def _process_swiftc_flow(conn, f, mode, now_s, seen_already: bool = False):
    if not seen_already:
        fid0 = str(f.get("flow_id"))
        if not _mark_seen(conn, "swiftc", fid0, f.get("created_at")):
            return
    fid = str(f.get("flow_id"))
    operator = str(f.get("operator") or "")
    operator_uid = int(f.get("operator_uid") or 0)
    ft = int(f.get("flow_type") or 0)
    # 第一道回声道：平台特征标记
    if (operator == BOT or operator_uid == 90001) and ft in (151, 203, 253):
        return
    cn = int(f.get("change_num") or 0)
    if ft == 1:
        delta = -abs(cn)
    elif ft == 2:
        delta = abs(cn)
    elif ft in (101, 151, 203, 253):
        delta = cn
    else:
        return
    if delta == 0:
        return
    store = f.get("store_code")
    barcode = f.get("barcode")
    if _consume_ledger(conn, "swiftc", store, barcode, delta):
        return
    if mode == "strict":
        ok = ft in (1, 2) or operator == "ai_sync" or operator_uid == 80001
        if not ok:
            return
    _queue_event(conn, "swiftc", store, barcode, f.get("sku_id"), delta, fid, now_s)


def job_poll_capture(conn, client: GatewayClient, now: datetime, trigger: str) -> dict[str, Any]:
    cfg = db.get_config(conn)
    mode = cfg["broadcast_mode"]
    try:
        cx = _poll_cloudx(conn, client, now, mode)
        rb = _poll_riverb(conn, client, now, mode)
        sc = _poll_swiftc(conn, client, now, mode)
        db.set_meta(conn, "swiftc_flow_capped", "1" if sc.get("flow_capped") else "0")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    queued = conn.execute("SELECT COUNT(*) AS c FROM events WHERE status='queued'").fetchone()["c"]
    captured = int(cx) + int(rb) + int(sc.get("captured", 0))
    stats = {
        "cloudx_flows": cx,
        "riverb_flows": rb,
        "swiftc_flows": sc.get("captured", 0),
        "captured": captured,
        "echoSkipped": sc.get("echo_skipped", 0),
        "flowCapped": bool(sc.get("flow_capped", False)),
        "queued": queued,
    }
    return {
        "status": "ok",
        "message": f"cloudx={cx} riverb={rb} swiftc={sc.get('captured', 0)} echoSkipped={stats['echoSkipped']} capped={stats['flowCapped']} queued={queued}",
        "stats": stats,
    }


# ---------------- 平台写入（真实写 + 意图 + 台账 + 幂等） ----------------

def _exec_riverb(conn, client, rows, now_s, dry_global, allow, task_id, reason):
    written = failed = skipped = dry = batch_skipped = 0
    warehouses: dict[str, list] = {}
    for r in rows:
        warehouses.setdefault(r["warehouse_code"], []).append(r)
    for wh, wrows in warehouses.items():
        sku_ids = list({r["sku_id"] for r in wrows})
        read_ok = True
        curmap: dict[str, dict] = {}
        read_err = ""
        try:
            items = client.riverb_read_stock(wh, sku_ids).get("items") or []
            curmap = {it["sku_id"]: it for it in items}
        except GatewayError as e:
            read_ok = False
            read_err = f"{e.status}:{e.message}"
        real_batch = []
        for r in wrows:
            is_real = (not dry_global) and (r["barcode"] in allow)
            item = curmap.get(r["sku_id"])
            if not read_ok:
                add_task_item(conn, task_id, "riverb", None, wh, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "failed", f"read_failed:{read_err}",
                              0 if is_real else 1, now_s)
                if is_real:
                    failed += 1
                else:
                    dry += 1
                continue
            if item is None:
                add_task_item(conn, task_id, "riverb", None, wh, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "skipped", "warehouse_no_archive",
                              0 if is_real else 1, now_s)
                skipped += 1
                continue
            # 批次/效期管理：每次实时重读判定，跳过（batchSkipped，非 failed），绝不缓存固化
            if _is_batch(item.get("is_batch_managed")):
                add_task_item(conn, task_id, "riverb", None, wh, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "skipped", "batch_managed",
                              0 if is_real else 1, now_s)
                batch_skipped += 1
                continue
            try:
                target = _clamp_round(float(item.get("qty") or 0) + r["delta"])
            except (ValueError, TypeError):
                add_task_item(conn, task_id, "riverb", None, wh, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "failed", "invalid_qty",
                              0 if is_real else 1, now_s)
                if is_real:
                    failed += 1
                else:
                    dry += 1
                continue
            if not is_real:
                add_task_item(conn, task_id, "riverb", None, wh, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], target, "success", "dry_run", 1, now_s)
                add_ledger(conn, "riverb", wh, r["barcode"], r["sku_id"], r["delta"], target, 1, task_id, now_s)
                dry += 1
                continue
            iid = add_task_item(conn, task_id, "riverb", None, wh, r["barcode"], r["sku_id"],
                                r["spu_id"], r["delta"], target, "pending", "", 0, now_s)
            iint = add_intent(conn, task_id, iid, "riverb", wh, None, wh, r["barcode"],
                              r["sku_id"], r["spu_id"], True, r["delta"], target,
                              item.get("qty"), reason, now_s)
            real_batch.append((r, iid, iint, target))
        conn.commit()
        # 真实批写（单批 <=500）
        for start in range(0, len(real_batch), 500):
            chunk = real_batch[start:start + 500]
            payload = [{"warehouse_code": wh, "sku_id": r["sku_id"], "barcode": r["barcode"],
                        "target_qty": target} for (r, iid, iint, target) in chunk]
            try:
                res = client.riverb_abs_write(payload, reason, operator=BOT)
                rmap = {}
                for it in res.get("row_results") or []:
                    rmap[(it.get("warehouse_code"), it.get("sku_id"))] = it
            except GatewayError as e:
                unknown = e.kind == "transient" or e.status in (500, 502, 503, 504, 599)
                for (r, iid, iint, target) in chunk:
                    if unknown:
                        mark_item(conn, iid, "failed", f"unknown_receipt:{e.status}:{e.message}")
                        mark_intent(conn, iint, "unknown", f"{e.status}:{e.message}", now_s)
                    else:
                        mark_item(conn, iid, "failed", f"write_error:{e.message}")
                        mark_intent(conn, iint, "failed", e.message, now_s)
                    failed += 1
                conn.commit()
                continue
            for (r, iid, iint, target) in chunk:
                it = rmap.get((wh, r["sku_id"]))
                if it is not None and it.get("ok"):
                    mark_item(conn, iid, "success", "ok")
                    mark_intent(conn, iint, "done", "", now_s)
                    add_ledger(conn, "riverb", wh, r["barcode"], r["sku_id"], r["delta"], target, 0, task_id, now_s)
                    written += 1
                else:
                    err = (it or {}).get("error") or "row_failed"
                    mark_item(conn, iid, "failed", f"row_error:{err}")
                    mark_intent(conn, iint, "failed", err, now_s)
                    failed += 1
            conn.commit()
    return {"written": written, "dry": dry, "failed": failed, "skipped": skipped, "batchSkipped": batch_skipped}


def _swiftc_read_isolated(client, store: str, sku_ids: list[str]) -> tuple[dict[str, dict], set[str], bool]:
    """分片批量读取捷通门店库存，做毒化 SKU 隔离与门店不可达识别（INC-02）。

    - 按 SKU 数量 <=40、拼串字符 <=1000 分片，严禁逐 SKU N+1；
    - 分片结构化 400（毒化 SKU）：二分定位到具体 SKU 记入 poisoned，其余分支继续查询；
    - 门店级 5xx/连接不可达：抛 _StoreUnreachable，交调用方按 failed 处理（绝不误判 skipped）。
    返回 (curmap, poisoned_set, unreachable_bool)。
    """
    result: dict[str, dict] = {}
    poisoned: set[str] = set()
    state = {"unreachable": False}

    def call(chunk: list[str]) -> bool:
        if not chunk:
            return True
        try:
            items = client.swiftc_bulk_read(store, chunk).get("items") or []
            for it in items:
                result[it["sku_id"]] = it
            return True
        except GatewayError as e:
            unknown = e.kind == "transient" or e.status in (500, 502, 503, 504, 599)
            if unknown:
                state["unreachable"] = True
                return False
            # 结构性错误：二分隔离毒化 SKU
            if len(chunk) <= 1:
                poisoned.update(chunk)
                return True
            mid = len(chunk) // 2
            if not call(chunk[:mid]):
                return False
            return call(chunk[mid:])
        except Exception:
            # 未知异常按不可达兜底，宁可 failed 不可漏写
            state["unreachable"] = True
            return False

    chunk: list[str] = []
    chars = 0
    for s in sku_ids:
        s = str(s)
        if not s or s in result or s in poisoned:
            continue
        add = len(s) + 1
        if chunk and (len(chunk) >= 40 or chars + add > 1000):
            if not call(chunk):
                return result, poisoned, state["unreachable"]
            chunk, chars = [], 0
        chunk.append(s)
        chars += add
    if chunk:
        call(chunk)
    return result, poisoned, state["unreachable"]


def _exec_swiftc(conn, client, rows, now_s, dry_global, allow, task_id, reason):
    written = failed = skipped = dry = batch_skipped = 0
    stores: dict[str, list] = {}
    for r in rows:
        stores.setdefault(r["store_code"], []).append(r)
    for store, srows in stores.items():
        sku_ids = [r["sku_id"] for r in srows if r["sku_id"]]
        try:
            curmap, poisoned, unreachable = _swiftc_read_isolated(client, store, sku_ids)
        except Exception:
            curmap, poisoned, unreachable = {}, set(), True
        real_batch = []
        for r in srows:
            is_real = (not dry_global) and (r["barcode"] in allow)
            if unreachable:
                add_task_item(conn, task_id, "swiftc", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "failed", "store_unreachable",
                              0 if is_real else 1, now_s)
                if is_real:
                    failed += 1
                else:
                    dry += 1
                continue
            if r["sku_id"] in poisoned:
                add_task_item(conn, task_id, "swiftc", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "failed", "poison_sku",
                              0 if is_real else 1, now_s)
                if is_real:
                    failed += 1
                else:
                    dry += 1
                continue
            item = curmap.get(r["sku_id"])
            if item is None:
                add_task_item(conn, task_id, "swiftc", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "skipped", "store_no_archive",
                              0 if is_real else 1, now_s)
                skipped += 1
                continue
            if _is_batch(item.get("is_batch_managed")):
                add_task_item(conn, task_id, "swiftc", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "skipped", "batch_managed",
                              0 if is_real else 1, now_s)
                batch_skipped += 1
                continue
            try:
                target = _clamp_round(float(item.get("qty") or 0) + r["delta"])
            except (ValueError, TypeError):
                add_task_item(conn, task_id, "swiftc", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "failed", "invalid_qty",
                              0 if is_real else 1, now_s)
                if is_real:
                    failed += 1
                else:
                    dry += 1
                continue
            if not is_real:
                add_task_item(conn, task_id, "swiftc", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], target, "success", "dry_run", 1, now_s)
                add_ledger(conn, "swiftc", store, r["barcode"], r["sku_id"], r["delta"], target, 1, task_id, now_s)
                dry += 1
                continue
            iid = add_task_item(conn, task_id, "swiftc", store, None, r["barcode"], r["sku_id"],
                                r["spu_id"], r["delta"], target, "pending", "", 0, now_s)
            iint = add_intent(conn, task_id, iid, "swiftc", store, store, None, r["barcode"],
                              r["sku_id"], r["spu_id"], True, r["delta"], target,
                              item.get("qty"), reason, now_s)
            real_batch.append((r, iid, iint, target))
        conn.commit()
        for start in range(0, len(real_batch), 500):
            chunk = real_batch[start:start + 500]
            payload = [{"store_code": store, "sku_id": r["sku_id"], "spu_id": r["spu_id"],
                        "barcode": r["barcode"], "target_qty": target} for (r, iid, iint, target) in chunk]
            try:
                res = client.swiftc_abs_write(payload, operator=BOT, operator_uid=90001)
                rmap = {(it.get("store_code"), it.get("sku_id")): it for it in res.get("row_results") or []}
            except GatewayError as e:
                unknown = e.kind == "transient" or e.status in (500, 502, 503, 504, 599)
                for (r, iid, iint, target) in chunk:
                    if unknown:
                        mark_item(conn, iid, "failed", f"unknown_receipt:{e.status}:{e.message}")
                        mark_intent(conn, iint, "unknown", f"{e.status}:{e.message}", now_s)
                    else:
                        mark_item(conn, iid, "failed", f"write_error:{e.message}")
                        mark_intent(conn, iint, "failed", e.message, now_s)
                    failed += 1
                conn.commit()
                continue
            for (r, iid, iint, target) in chunk:
                it = rmap.get((store, r["sku_id"]))
                if it is not None and it.get("ok"):
                    mark_item(conn, iid, "success", "ok")
                    mark_intent(conn, iint, "done", "", now_s)
                    add_ledger(conn, "swiftc", store, r["barcode"], r["sku_id"], r["delta"], target, 0, task_id, now_s)
                    written += 1
                else:
                    err = (it or {}).get("error") or "row_failed"
                    mark_item(conn, iid, "failed", f"row_error:{err}")
                    mark_intent(conn, iint, "failed", err, now_s)
                    failed += 1
            conn.commit()
    return {"written": written, "dry": dry, "failed": failed, "skipped": skipped, "batchSkipped": batch_skipped}


def _exec_cloudx(conn, client, rows, now_s, dry_global, allow, task_id, reason):
    success = failed = skipped = dry = 0
    stores: dict[str, list] = {}
    for r in rows:
        stores.setdefault(r["store_code"], []).append(r)
    for store, srows in stores.items():
        read_ok = True
        cmap: dict[str, dict] = {}
        read_err = ""
        try:
            items = client.cloudx_read_stock(store).get("items") or []
            cmap = {it["barcode"]: it for it in items}
        except GatewayError as e:
            read_ok = False
            read_err = f"{e.status}:{e.message}"
        real_batch = []
        for r in srows:
            is_real = (not dry_global) and (r["barcode"] in allow)
            if not read_ok:
                add_task_item(conn, task_id, "cloudx", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "failed", f"read_failed:{read_err}",
                              0 if is_real else 1, now_s)
                if is_real:
                    failed += 1
                else:
                    dry += 1
                continue
            it = cmap.get(r["barcode"])
            if it is None:
                add_task_item(conn, task_id, "cloudx", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "skipped", "store_no_archive",
                              0 if is_real else 1, now_s)
                skipped += 1
                continue
            cur = it["qty"]
            try:
                target = _clamp_round(float(cur) + r["delta"])
            except (ValueError, TypeError):
                add_task_item(conn, task_id, "cloudx", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], None, "failed", "invalid_qty",
                              0 if is_real else 1, now_s)
                if is_real:
                    failed += 1
                else:
                    dry += 1
                continue
            if not is_real:
                add_task_item(conn, task_id, "cloudx", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], target, "success", "dry_run", 1, now_s)
                add_ledger(conn, "cloudx", store, r["barcode"], r["sku_id"], r["delta"], target, 1, task_id, now_s)
                dry += 1
                continue
            iid = add_task_item(conn, task_id, "cloudx", store, None, r["barcode"], r["sku_id"],
                                r["spu_id"], r["delta"], target, "pending", "", 0, now_s)
            iint = add_intent(conn, task_id, iid, "cloudx", store, store, None, r["barcode"],
                              r["sku_id"], r["spu_id"], False, r["delta"], target, cur, reason, now_s)
            real_batch.append((r, iid, iint, cur, target))
        conn.commit()
        if real_batch:
            payload = [{"store_code": store, "sku_id": r["sku_id"], "barcode": r["barcode"],
                        "delta": r["delta"]} for (r, iid, iint, cur, target) in real_batch]
            try:
                res = client.cloudx_delta_write(payload, reason)
                rmap = {(it.get("store_code"), it.get("sku_id")): it for it in res.get("row_results") or []}
            except GatewayError as e:
                unknown = e.kind == "transient" or e.status in (500, 502, 503, 504, 599)
                for (r, iid, iint, cur, target) in real_batch:
                    if unknown:
                        mark_item(conn, iid, "failed", f"unknown_receipt:{e.status}:{e.message}")
                        mark_intent(conn, iint, "unknown", f"{e.status}:{e.message}", now_s)
                    else:
                        mark_item(conn, iid, "failed", f"write_error:{e.message}")
                        mark_intent(conn, iint, "failed", e.message, now_s)
                    failed += 1
                conn.commit()
                continue
            for (r, iid, iint, cur, target) in real_batch:
                it = rmap.get((store, r["sku_id"]))
                if it is not None and it.get("ok"):
                    mark_item(conn, iid, "success", "ok")
                    mark_intent(conn, iint, "done", "", now_s)
                    add_ledger(conn, "cloudx", store, r["barcode"], r["sku_id"], r["delta"], target, 0, task_id, now_s)
                    success += 1
                else:
                    err = (it or {}).get("error") or "row_failed"
                    mark_item(conn, iid, "failed", f"row_error:{err}")
                    mark_intent(conn, iint, "failed", err, now_s)
                    failed += 1
            conn.commit()
    return {"written": success, "dry": dry, "failed": failed, "skipped": skipped, "batchSkipped": 0}


def _execute_platform(conn, client, platform, rows, now_s, task_id, reason):
    cfg = db.get_config(conn)
    dry_global = cfg["dry_run"] or _is_dev()
    allow = get_allowlist(conn)
    if platform == "riverb":
        return _exec_riverb(conn, client, rows, now_s, dry_global, allow, task_id, reason)
    if platform == "swiftc":
        return _exec_swiftc(conn, client, rows, now_s, dry_global, allow, task_id, reason)
    if platform == "cloudx":
        return _exec_cloudx(conn, client, rows, now_s, dry_global, allow, task_id, reason)
    return {"written": 0, "failed": 0, "skipped": 0, "dry": 0, "batchSkipped": 0}


# ---------------- 广播 ----------------

def job_broadcaster(conn, client: GatewayClient, now: datetime, trigger: str) -> dict[str, Any]:
    now_s = db.iso(now)
    events = [dict(r) for r in conn.execute("SELECT * FROM events WHERE status='queued' ORDER BY id").fetchall()]
    if not events:
        return {"status": "ok", "message": "no queued events", "stats": {"events": 0}}
    combo = load_combo_parents(conn)
    parent_set = set(combo.keys())
    mapping = load_mapping_map(conn)
    targets = build_targets(conn)

    # 展开组合父 -> 子
    expanded: list[tuple[str, str, int, str, str]] = []
    for ev in events:
        b = ev["barcode"]
        d = int(ev["delta"] or 0)
        if b in parent_set:
            for (cb, csku, ratio) in combo[b]:
                expanded.append((cb, csku, d * int(ratio), ev["platform"], ev["source_target"]))
        else:
            expanded.append((b, ev.get("sku_id"), d, ev["platform"], ev["source_target"]))

    # 聚合到目标
    agg: dict[tuple[str, str, str], dict[str, Any]] = {}
    for (b, sku_hint, d, sp, st) in expanded:
        for t in targets:
            key = (b, t["platform"])
            if key not in mapping:
                continue
            if t["platform"] == sp and t["target_code"] == st:
                continue  # 来源排除
            k = (t["platform"], t["target_code"], b)
            if k not in agg:
                mr = mapping[key]
                agg[k] = {
                    "platform": t["platform"], "target_code": t["target_code"],
                    "store_code": t["store_code"], "warehouse_code": t["warehouse_code"],
                    "barcode": b, "sku_id": mr.get("sku_id"), "spu_id": mr.get("spu_id"), "delta": 0,
                }
            agg[k]["delta"] += d

    rows = [v for v in agg.values() if v["delta"] != 0]
    stats: dict[str, Any] = {"events": len(events), "targets": len(rows)}
    by_platform: dict[str, list] = {}
    for r in rows:
        by_platform.setdefault(r["platform"], []).append(r)

    total_written = total_failed = total_skipped = total_dry = total_batch = 0
    for platform, prows in by_platform.items():
        task_id = create_task(conn, "broadcast", trigger, platform, None, now_s)
        res = _execute_platform(conn, client, platform, prows, now_s, task_id, WRITE_REASON_BROADCAST)
        finalize_task(conn, task_id)
        total_written += res.get("written", 0)
        total_failed += res.get("failed", 0)
        total_skipped += res.get("skipped", 0)
        total_dry += res.get("dry", 0)
        total_batch += res.get("batchSkipped", 0)

    conn.execute("UPDATE events SET status='broadcast' WHERE status='queued'")
    conn.commit()
    stats.update({"written": total_written, "failed": total_failed, "skipped": total_skipped,
                  "dry": total_dry, "batchSkipped": total_batch})
    return {"status": "ok", "message": f"broadcast rows={len(rows)}", "stats": stats}


# ---------------- 夜间全量校准 ----------------

REREAD_MAX_RETRY = 2


def _budget_over(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _read_with_retry(fn, stats: dict[str, Any], max_retry: int = REREAD_MAX_RETRY):
    """写前重读：临时通道抖动最多退避重试 max_retry 次；结构性/鉴权错误零重试直接失败兜底。"""
    attempt = 0
    while True:
        try:
            val = fn()
            if attempt > 0:
                stats["rereadRetryOk"] = stats.get("rereadRetryOk", 0) + 1
            return val, True
        except GatewayError as e:
            transient = (e.kind == "transient") or (e.status in (500, 502, 503, 504, 599))
            structural = (e.status in (400, 401, 403)) or (e.kind in ("structural", "auth", "forbidden"))
            if transient and not structural and attempt < max_retry:
                attempt += 1
                stats["rereadRetried"] = stats.get("rereadRetried", 0) + 1
                continue
            return None, False


def job_full_calibration(conn, client: GatewayClient, now: datetime, trigger: str,
                         budget_sec: int | None = None) -> dict[str, Any]:
    now_s = db.iso(now)
    deadline = None if budget_sec is None else (time.monotonic() + float(budget_sec))
    base = conn.execute(
        "SELECT * FROM store_groups WHERE platform='riverb' AND is_base=1 AND excluded=0 LIMIT 1"
    ).fetchone()
    if not base:
        return {"status": "failed", "message": "no base store configured", "stats": {}}
    base = dict(base)
    base_target = _target_code(base)
    combo = load_combo_parents(conn)
    parent_set = set(combo.keys())
    mapping = load_mapping_map(conn)
    allow = get_allowlist(conn)
    cfg = db.get_config(conn)
    dry_global = cfg["dry_run"] or _is_dev()

    base_snap = client.riverb_export_warehouse_stock(base_target).get("items") or []
    base_qty: dict[str, int] = {}
    for it in base_snap:
        bc = it.get("barcode")
        if bc in parent_set:
            continue  # 组合父不下发
        base_qty[bc] = it.get("qty")

    stats: dict[str, Any] = {"base_skus": len(base_qty), "rereadRetried": 0, "rereadRetryOk": 0}
    riverb_rows: list[dict] = []
    cloudx_rows: list[dict] = []
    swiftc_rows: list[dict] = []
    skipped_combos = 0

    active = active_stores(conn)

    # 百川：其它活跃仓（共享仓去重、排除基准仓）
    seen_wh: set[str] = set()
    for s in active:
        if s["platform"] != "riverb":
            continue
        wh = _target_code(s)
        if wh == base_target or wh in seen_wh:
            continue
        seen_wh.add(wh)
        try:
            snap_items = client.riverb_export_warehouse_stock(wh).get("items") or []
        except GatewayError:
            continue
        snap_map = {it.get("barcode"): it for it in snap_items}
        want = []
        for bc, bq in base_qty.items():
            if (bc, "riverb") in mapping and bc in snap_map:
                want.append((bc, bq, snap_map[bc].get("sku_id"), snap_map[bc].get("qty"),
                             snap_map[bc].get("is_batch_managed")))
        if not want:
            continue
        sku_ids = [w[2] for w in want]
        reread_items, reread_ok = _read_with_retry(lambda: client.riverb_read_stock(wh, sku_ids).get("items") or [], stats)
        reread_map = {it["sku_id"]: it["qty"] for it in (reread_items or [])}
        for (bc, bq, sku, snap_cur, batch_flag) in want:
            if _is_batch(batch_flag):
                riverb_rows.append({"calib": True, "skip": True, "warehouse_code": wh, "store_code": None,
                                    "barcode": bc, "sku_id": sku, "spu_id": None, "delta": None,
                                    "target_qty": None, "reason": "batch_managed"})
                continue
            if not reread_ok or sku not in reread_map:
                riverb_rows.append({"calib": True, "skip": True, "warehouse_code": wh, "store_code": None,
                                    "barcode": bc, "sku_id": sku, "spu_id": None, "delta": None,
                                    "target_qty": None, "reason": "reread_failed"})
                continue
            try:
                target = _clamp_round(Decimal(str(bq)) + (Decimal(str(reread_map[sku])) - Decimal(str(snap_cur))))
            except (ValueError, TypeError):
                riverb_rows.append({"calib": True, "skip": True, "warehouse_code": wh, "store_code": None,
                                    "barcode": bc, "sku_id": sku, "spu_id": None, "delta": None,
                                    "target_qty": None, "reason": "invalid_qty"})
                continue
            riverb_rows.append({"calib": True, "skip": False, "warehouse_code": wh, "store_code": None,
                                "barcode": bc, "sku_id": sku, "spu_id": None, "delta": None,
                                "target_qty": target, "reason": ""})

    # 云象：增量语义
    for s in active:
        if s["platform"] != "cloudx":
            continue
        store = s["store_code"]
        try:
            items = client.cloudx_read_stock(store).get("items") or []
        except GatewayError:
            continue
        cmap = {it["barcode"]: it for it in items}
        for bc, bq in base_qty.items():
            if (bc, "cloudx") not in mapping:
                continue
            it = cmap.get(bc)
            if it is None:
                continue
            delta = int(bq) - int(it["qty"])
            if delta == 0:
                continue
            cloudx_rows.append({"calib": True, "skip": False, "store_code": store, "warehouse_code": None,
                                "barcode": bc, "sku_id": it.get("sku_id"), "spu_id": None,
                                "delta": delta, "target_qty": _clamp_round(bq), "reason": ""})

    # 捷通：绝对值 + 写前重读漂移保护
    for s in active:
        if s["platform"] != "swiftc":
            continue
        store = s["store_code"]
        pairs = [(bc, mapping[(bc, "swiftc")].get("sku_id")) for bc in base_qty if (bc, "swiftc") in mapping]
        want_skus = [x[1] for x in pairs if x[1]]
        if not want_skus:
            continue
        snap_items, snap_ok = _read_with_retry(lambda: client.swiftc_bulk_read(store, want_skus).get("items") or [], stats)
        if not snap_ok:
            continue
        snap_map = {it["barcode"]: it for it in (snap_items or [])}
        reread_items, reread_ok = _read_with_retry(lambda: client.swiftc_bulk_read(store, want_skus).get("items") or [], stats)
        reread_map = {it["barcode"]: it["qty"] for it in (reread_items or [])}
        for bc, bq in base_qty.items():
            if (bc, "swiftc") not in mapping:
                continue
            it = snap_map.get(bc)
            if it is None:
                continue  # 捷通无档跳过
            if _is_batch(it.get("is_batch_managed")):
                swiftc_rows.append({"calib": True, "skip": True, "store_code": store, "warehouse_code": None,
                                    "barcode": bc, "sku_id": it.get("sku_id"), "spu_id": it.get("spu_id"),
                                    "delta": None, "target_qty": None, "reason": "batch_managed"})
                continue
            if not reread_ok or bc not in reread_map:
                swiftc_rows.append({"calib": True, "skip": True, "store_code": store, "warehouse_code": None,
                                    "barcode": bc, "sku_id": it.get("sku_id"), "spu_id": it.get("spu_id"),
                                    "delta": None, "target_qty": None, "reason": "reread_failed"})
                continue
            try:
                target = _clamp_round(Decimal(str(bq)) + (Decimal(str(reread_map[bc])) - Decimal(str(it["qty"]))))
            except (ValueError, TypeError):
                swiftc_rows.append({"calib": True, "skip": True, "store_code": store, "warehouse_code": None,
                                    "barcode": bc, "sku_id": it.get("sku_id"), "spu_id": it.get("spu_id"),
                                    "delta": None, "target_qty": None, "reason": "invalid_qty"})
                continue
            swiftc_rows.append({"calib": True, "skip": False, "store_code": store, "warehouse_code": None,
                                "barcode": bc, "sku_id": it.get("sku_id"), "spu_id": it.get("spu_id"),
                                "delta": None, "target_qty": target, "reason": ""})

    agg = {"written": 0, "dry": 0, "failed": 0, "skipped": 0, "batchSkipped": 0, "unrun": 0}

    def _calib_platform(platform, rows):
        if not rows:
            return None
        task_id = create_task(conn, "calibration", trigger, platform, None, now_s)
        if platform == "riverb":
            res = _exec_calib_abs(conn, client, "riverb", rows, now_s, dry_global, allow, task_id, deadline)
        elif platform == "swiftc":
            res = _exec_calib_abs(conn, client, "swiftc", rows, now_s, dry_global, allow, task_id, deadline)
        else:
            res = _exec_calib_cloudx(conn, client, rows, now_s, dry_global, allow, task_id, deadline)
        finalize_task(conn, task_id)
        for k in agg:
            agg[k] += int(res.get(k, 0) or 0)
        return res

    _calib_platform("riverb", riverb_rows)
    _calib_platform("cloudx", cloudx_rows)
    _calib_platform("swiftc", swiftc_rows)

    stats.update(agg)
    stats["budgetHit"] = bool(agg["unrun"] > 0)
    stats["skipped_combos"] = skipped_combos
    return {"status": "ok", "message": "calibration done", "stats": stats}


# ---------------- 每日白名单自动对账（INC-04） ----------------

WL_DAILY_ADD_CAP = lambda: _env_int("OMNISYNC_WL_DAILY_ADD_CAP", 30)
WL_SHRINK_PCT = lambda: float(os.environ.get("OMNISYNC_WL_SHRINK_PCT", "0.05"))


def _today_utc(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%d")


def job_whitelist_daily(conn, client: GatewayClient, now: datetime, trigger: str, add_cap=None) -> dict[str, Any]:
    """每日白名单自动对账。

    规则（INC-04）：
    - 仅在当日 UTC 的 mapping_rebuild 成功后才执行，否则 skipped；
    - 合格池 = 当前同步范围内（非组合、至少一个平台映射）且近 7 个自然日无“真实库存写入失败”的商品；
    - 新增按 barcode 字典序、每晚上限 OMNISYNC_WL_DAILY_ADD_CAP（默认 30）；
    - 移除候选 = 当前白名单中已不在同步范围的条码，需连续两晚确认才真正移除；
    - 范围萎缩熔断（较健康基线萎缩超 shrink_pct）时暂停移除、绝不覆盖基线、并暴露 attention；
    - 备份 + 回读一致性校验，不一致则回滚。
    """
    now_s = db.iso(now)
    today = _today_utc(now)
    mr = db.get_job_state(conn, "mapping_rebuild")
    if mr is None or mr.get("last_status") != "ok" or not str(mr.get("last_run_at") or "").startswith(today):
        return {"status": "skipped", "message": "upstream mapping_rebuild not ready",
                "stats": {"added": 0, "removed": 0, "backlog": 0, "scopeSize": 0,
                          "qualifiedPool": 0, "currentCount": 0, "shrinkTriggered": False}}

    combo_parents = {r["barcode"] for r in conn.execute("SELECT DISTINCT parent_barcode AS barcode FROM combo_relations").fetchall()}
    have_map = {r["barcode"] for r in conn.execute("SELECT DISTINCT barcode FROM sku_mapping").fetchall()}
    scope = {r["barcode"] for r in conn.execute("SELECT barcode FROM mapping_scope").fetchall()}
    scope = {b for b in scope if b in have_map and b not in combo_parents}

    cutoff = (now.astimezone(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
    failed7: set[str] = set()
    for r in conn.execute(
        "SELECT DISTINCT ti.barcode AS barcode, ti.reason AS reason, t.type AS ttype "
        "FROM task_items ti JOIN tasks t ON t.task_id = ti.task_id "
        "WHERE ti.status = 'failed' AND substr(ti.created_at, 1, 10) >= ?",
        (cutoff,),
    ).fetchall():
        if r["ttype"] not in ("broadcast", "calibration"):
            continue  # 仅真实库存写失败；建品推送等不算
        reason = str(r["reason"] or "")
        if "已存在" in reason or "already" in reason.lower() or "无需重复创建" in reason:
            continue
        failed7.add(r["barcode"])
    qualified = scope - failed7

    current = get_allowlist(conn)
    try:
        pending = json.loads(db.get_meta(conn, "wl_pending_removals", "{}") or "{}")
    except Exception:
        pending = {}
    try:
        baseline = int(db.get_meta(conn, "wl_scope_baseline", "0") or "0")
    except (TypeError, ValueError):
        baseline = 0
    pct = WL_SHRINK_PCT()
    shrink = bool(baseline > 0 and len(scope) < baseline * (1.0 - pct))

    removal_candidates = current - scope
    removed: list[str] = []
    new_pending: dict[str, str] = {}
    if shrink:
        for bc in sorted(removal_candidates):
            new_pending[bc] = pending.get(bc, today)
    else:
        for bc in sorted(removal_candidates):
            first_seen = pending.get(bc)
            if first_seen and first_seen < today:
                removed.append(bc)
            else:
                new_pending[bc] = first_seen or today

    cap = add_cap if add_cap is not None else WL_DAILY_ADD_CAP()
    try:
        cap = int(cap)
    except (TypeError, ValueError):
        cap = WL_DAILY_ADD_CAP()
    add_candidates = sorted(qualified - current)
    added = add_candidates[:max(0, cap)]

    final = sorted((current - set(removed)) | set(added))
    backup = sorted(current)

    conn.execute("DELETE FROM write_allowlist")
    conn.executemany("INSERT INTO write_allowlist(barcode) VALUES (?)", [(b,) for b in final])
    db.set_meta(conn, "wl_pending_removals", json.dumps(new_pending, ensure_ascii=False))
    if shrink:
        db.set_meta(conn, "wl_scope_shrink", "1")
    else:
        db.set_meta(conn, "wl_scope_shrink", "0")
        db.set_meta(conn, "wl_scope_baseline", str(len(scope)))
    conn.commit()

    readback = get_allowlist(conn)
    if readback != set(final):
        conn.execute("DELETE FROM write_allowlist")
        conn.executemany("INSERT INTO write_allowlist(barcode) VALUES (?)", [(b,) for b in backup])
        conn.commit()
        readback = set(backup)

    stats = {
        "added": len(added),
        "removed": len(removed),
        "backlog": len(new_pending),
        "pendingCount": len(new_pending),
        "scopeSize": len(scope),
        "qualifiedPool": len(qualified),
        "currentCount": len(readback),
        "shrinkTriggered": shrink,
    }
    return {"status": "ok", "message": f"whitelist daily added={len(added)} removed={len(removed)} shrink={shrink}", "stats": stats}


def _exec_calib_abs(conn, client, platform, rows, now_s, dry_global, allow, task_id, deadline=None):
    """校准绝对值写入（riverb/swiftc），已完成漂移换算，此处直接写入 target_qty。"""
    written = failed = skipped = dry = batch_skipped = unrun = 0
    groups: dict[str, list] = {}
    for r in rows:
        if r.get("skip"):
            target_code = r["warehouse_code"] if platform == "riverb" else r["store_code"]
            reason = r.get("reason") or "reread_failed"
            if reason == "batch_managed":
                status, batch_skipped = "skipped", batch_skipped + 1
            else:
                status = "failed"
                failed += 1
            add_task_item(conn, task_id, platform,
                          r.get("store_code") if platform == "swiftc" else None,
                          target_code if platform == "riverb" else None,
                          r["barcode"], r.get("sku_id"), r.get("spu_id"), None, None,
                          status, reason, 0, now_s)
            continue
        key = r["warehouse_code"] if platform == "riverb" else r["store_code"]
        groups.setdefault(key, []).append(r)
    conn.commit()
    for key, grows in groups.items():
        if _budget_over(deadline):
            for r in grows:
                add_task_item(conn, task_id, platform,
                              r.get("store_code") if platform == "swiftc" else None,
                              key if platform == "riverb" else None,
                              r["barcode"], r.get("sku_id"), r.get("spu_id"), None, None,
                              "skipped", "budget_unrun", 0, now_s)
            unrun += 1
            conn.commit()
            continue
        real_batch = []
        for r in grows:
            is_real = (not dry_global) and (r["barcode"] in allow)
            target = r["target_qty"]
            if not is_real:
                if platform == "riverb":
                    add_task_item(conn, task_id, "riverb", None, key, r["barcode"], r["sku_id"],
                                  r["spu_id"], None, target, "success", "dry_run", 1, now_s)
                    add_ledger(conn, "riverb", key, r["barcode"], r["sku_id"], None, target, 1, task_id, now_s)
                else:
                    add_task_item(conn, task_id, "swiftc", key, None, r["barcode"], r["sku_id"],
                                  r["spu_id"], None, target, "success", "dry_run", 1, now_s)
                    add_ledger(conn, "swiftc", key, r["barcode"], r["sku_id"], None, target, 1, task_id, now_s)
                dry += 1
                continue
            if platform == "riverb":
                iid = add_task_item(conn, task_id, "riverb", None, key, r["barcode"], r["sku_id"],
                                    r["spu_id"], None, target, "pending", "", 0, now_s)
                iint = add_intent(conn, task_id, iid, "riverb", key, None, key, r["barcode"],
                                  r["sku_id"], r["spu_id"], True, None, target, None,
                                  WRITE_REASON_CALIBRATION, now_s)
            else:
                iid = add_task_item(conn, task_id, "swiftc", key, None, r["barcode"], r["sku_id"],
                                    r["spu_id"], None, target, "pending", "", 0, now_s)
                iint = add_intent(conn, task_id, iid, "swiftc", key, key, None, r["barcode"],
                                  r["sku_id"], r["spu_id"], True, None, target, None,
                                  WRITE_REASON_CALIBRATION, now_s)
            real_batch.append((r, iid, iint, target))
        conn.commit()
        if not real_batch:
            continue
        payload = []
        for (r, iid, iint, target) in real_batch:
            if platform == "riverb":
                payload.append({"warehouse_code": key, "sku_id": r["sku_id"], "barcode": r["barcode"], "target_qty": target})
            else:
                payload.append({"store_code": key, "sku_id": r["sku_id"], "spu_id": r["spu_id"], "barcode": r["barcode"], "target_qty": target})
        try:
            if platform == "riverb":
                res = client.riverb_abs_write(payload, WRITE_REASON_CALIBRATION, operator=BOT)
                rmap = {(it.get("sku_id")): it for it in res.get("row_results") or []}
            else:
                res = client.swiftc_abs_write(payload, operator=BOT, operator_uid=90001)
                rmap = {(it.get("sku_id")): it for it in res.get("row_results") or []}
        except GatewayError as e:
            unknown = e.kind == "transient" or e.status in (500, 502, 503, 504, 599)
            for (r, iid, iint, target) in real_batch:
                if unknown:
                    mark_item(conn, iid, "failed", f"unknown_receipt:{e.status}:{e.message}")
                    mark_intent(conn, iint, "unknown", f"{e.status}:{e.message}", now_s)
                else:
                    mark_item(conn, iid, "failed", f"write_error:{e.message}")
                    mark_intent(conn, iint, "failed", e.message, now_s)
                failed += 1
            conn.commit()
            continue
        for (r, iid, iint, target) in real_batch:
            it = rmap.get(r["sku_id"])
            if it is not None and it.get("ok"):
                mark_item(conn, iid, "success", "ok")
                mark_intent(conn, iint, "done", "", now_s)
                add_ledger(conn, platform, key, r["barcode"], r["sku_id"], None, target, 0, task_id, now_s)
                written += 1
            else:
                err = (it or {}).get("error") or "row_failed"
                mark_item(conn, iid, "failed", f"row_error:{err}")
                mark_intent(conn, iint, "failed", err, now_s)
                failed += 1
        conn.commit()
    return {"written": written, "dry": dry, "failed": failed, "skipped": skipped,
            "batchSkipped": batch_skipped, "unrun": unrun}


def _exec_calib_cloudx(conn, client, rows, now_s, dry_global, allow, task_id, deadline=None):
    success = failed = dry = unrun = 0
    stores: dict[str, list] = {}
    for r in rows:
        stores.setdefault(r["store_code"], []).append(r)
    for store, srows in stores.items():
        if _budget_over(deadline):
            for r in srows:
                add_task_item(conn, task_id, "cloudx", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], r["target_qty"], "skipped", "budget_unrun", 0, now_s)
            unrun += 1
            conn.commit()
            continue
        real_batch = []
        for r in srows:
            is_real = (not dry_global) and (r["barcode"] in allow)
            target = r["target_qty"]
            if not is_real:
                add_task_item(conn, task_id, "cloudx", store, None, r["barcode"], r["sku_id"],
                              r["spu_id"], r["delta"], target, "success", "dry_run", 1, now_s)
                add_ledger(conn, "cloudx", store, r["barcode"], r["sku_id"], r["delta"], target, 1, task_id, now_s)
                dry += 1
                continue
            # 需要 pre_qty 用于对账
            pre = target - r["delta"] if r["delta"] is not None else None
            iid = add_task_item(conn, task_id, "cloudx", store, None, r["barcode"], r["sku_id"],
                                r["spu_id"], r["delta"], target, "pending", "", 0, now_s)
            iint = add_intent(conn, task_id, iid, "cloudx", store, store, None, r["barcode"],
                              r["sku_id"], r["spu_id"], False, r["delta"], target, pre,
                              WRITE_REASON_CALIBRATION, now_s)
            real_batch.append((r, iid, iint, target))
        conn.commit()
        if not real_batch:
            continue
        payload = [{"store_code": store, "sku_id": r["sku_id"], "barcode": r["barcode"],
                    "delta": r["delta"]} for (r, iid, iint, target) in real_batch]
        try:
            res = client.cloudx_delta_write(payload, WRITE_REASON_CALIBRATION)
            rmap = {(it.get("store_code"), it.get("sku_id")): it for it in res.get("row_results") or []}
        except GatewayError as e:
            unknown = e.kind == "transient" or e.status in (500, 502, 503, 504, 599)
            for (r, iid, iint, target) in real_batch:
                if unknown:
                    mark_item(conn, iid, "failed", f"unknown_receipt:{e.status}:{e.message}")
                    mark_intent(conn, iint, "unknown", f"{e.status}:{e.message}", now_s)
                else:
                    mark_item(conn, iid, "failed", f"write_error:{e.message}")
                    mark_intent(conn, iint, "failed", e.message, now_s)
                failed += 1
            conn.commit()
            continue
        for (r, iid, iint, target) in real_batch:
            it = rmap.get((store, r["sku_id"]))
            if it is not None and it.get("ok"):
                mark_item(conn, iid, "success", "ok")
                mark_intent(conn, iint, "done", "", now_s)
                add_ledger(conn, "cloudx", store, r["barcode"], r["sku_id"], r["delta"], target, 0, task_id, now_s)
                success += 1
            else:
                err = (it or {}).get("error") or "row_failed"
                mark_item(conn, iid, "failed", f"row_error:{err}")
                mark_intent(conn, iint, "failed", err, now_s)
                failed += 1
        conn.commit()
    return {"written": success, "dry": dry, "failed": failed, "skipped": 0, "batchSkipped": 0, "unrun": unrun}


# ---------------- 未知回执 / 崩溃恢复对账 ----------------

def _read_current(conn, client, platform, target_code, barcode, sku_id):
    if platform == "riverb":
        items = client.riverb_read_stock(target_code, [sku_id]).get("items") or []
        for it in items:
            if it.get("sku_id") == sku_id:
                return it.get("qty")
        return None
    if platform == "swiftc":
        items = client.swiftc_bulk_read(target_code, [sku_id] if sku_id else []).get("items") or []
        for it in items:
            if it.get("sku_id") == sku_id:
                return it.get("qty")
        return None
    if platform == "cloudx":
        items = client.cloudx_read_stock(target_code).get("items") or []
        for it in items:
            if it.get("barcode") == barcode:
                return it.get("qty")
        return None
    return None


def _issue_write(conn, client, platform, target_code, sku_id, spu_id, barcode, is_abs, delta, target_qty, reason):
    if _is_dev():
        return False, "dev_write_blocked"
    if platform == "riverb":
        res = client.riverb_abs_write(
            [{"warehouse_code": target_code, "sku_id": sku_id, "barcode": barcode, "target_qty": target_qty}],
            reason, operator=BOT)
        rr = res.get("row_results") or []
        return bool(rr and rr[0].get("ok")), (rr[0].get("error") if rr else "no_result")
    if platform == "swiftc":
        res = client.swiftc_abs_write(
            [{"store_code": target_code, "sku_id": sku_id, "spu_id": spu_id, "barcode": barcode, "target_qty": target_qty}],
            operator=BOT, operator_uid=90001)
        rr = res.get("row_results") or []
        return bool(rr and rr[0].get("ok")), (rr[0].get("error") if rr else "no_result")
    if platform == "cloudx":
        res = client.cloudx_delta_write(
            [{"store_code": target_code, "sku_id": sku_id, "barcode": barcode, "delta": delta}], reason)
        rr = res.get("row_results") or []
        return bool(rr and rr[0].get("ok")), (rr[0].get("error") if rr else "no_result")
    return False, "unknown_platform"


def reconcile_intent(conn, client, intent: dict[str, Any], now_s: str) -> str:
    """对一条在途/未知写意图做上游对账：已生效->收口成功；未生效->补写。

    返回最终状态：'done' / 'failed' / 'unknown'。
    """
    platform = intent["platform"]
    target_code = intent["target_code"]
    barcode = intent["barcode"]
    sku_id = intent["sku_id"]
    is_abs = bool(intent["is_abs"])
    delta = intent["delta"]
    target_qty = intent["target_qty"]
    pre_qty = intent["pre_qty"]
    task_id = intent["task_id"]
    item_id = intent["item_id"]
    reason = intent.get("reason") or WRITE_REASON_BROADCAST

    try:
        cur = _read_current(conn, client, platform, target_code, barcode, sku_id)
    except GatewayError:
        return "unknown"

    applied = False
    if cur is not None:
        if is_abs:
            applied = (target_qty is not None and cur == target_qty)
        else:
            applied = (pre_qty is not None and delta is not None and cur == pre_qty + delta)

    if not applied:
        # 重新计算应写目标，避免双扣
        if is_abs:
            new_target = target_qty
            if delta is not None and cur is not None:
                new_target = cur + delta
            ok, err = _issue_write(conn, client, platform, target_code, sku_id,
                                   intent.get("spu_id"), barcode, True, delta, new_target, reason)
        else:
            if cur is None:
                return "unknown"
            new_target = cur + delta
            ok, err = _issue_write(conn, client, platform, target_code, sku_id,
                                   intent.get("spu_id"), barcode, False, delta, new_target, reason)
        if not ok:
            return "unknown"
        target_qty = new_target

    # 收口成功
    mark_item(conn, item_id, "success", "reconciled")
    mark_intent(conn, intent["id"], "done", "reconciled", now_s)
    if not _ledger_exists(conn, platform, target_code, barcode, delta, task_id):
        add_ledger(conn, platform, target_code, barcode, sku_id, delta, target_qty, 0, task_id, now_s)
    if task_id:
        finalize_task(conn, task_id)
    conn.commit()
    return "done"


def recover_inflight(conn, client: GatewayClient, now_s: str) -> int:
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM write_intents WHERE dry_run=0 AND state IN ('intent','unknown') ORDER BY id"
    ).fetchall()]
    n = 0
    for intent in rows:
        try:
            st = reconcile_intent(conn, client, intent, now_s)
            if st == "done":
                n += 1
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    return n


def retry_task(conn, client, task_id: str, now_s: str) -> dict[str, Any] | None:
    task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if not task:
        return None
    failed_items = [dict(r) for r in conn.execute(
        "SELECT * FROM task_items WHERE task_id=? AND status='failed'", (task_id,)
    ).fetchall()]
    reason = WRITE_REASON_BROADCAST if task["type"] == "broadcast" else WRITE_REASON_CALIBRATION
    for item in failed_items:
        intent_row = conn.execute(
            "SELECT * FROM write_intents WHERE item_id=? AND task_id=? ORDER BY id DESC LIMIT 1",
            (item["item_id"], task_id),
        ).fetchone()
        if intent_row:
            intent = dict(intent_row)
            if intent["state"] in ("intent", "unknown", "done"):
                st = reconcile_intent(conn, client, intent, now_s)
                if st == "done":
                    continue
            if intent["state"] == "failed":
                intent["state"] = "intent"
                conn.execute("UPDATE write_intents SET state='intent' WHERE id=?", (intent["id"],))
                conn.commit()
                reconcile_intent(conn, client, intent, now_s)
        else:
            # 无意图（如读取失败）：重建一次写入尝试
            platform = item["platform"]
            target_code = item["warehouse_code"] if platform == "riverb" else item["store_code"]
            delta = item["delta"]
            try:
                cur = _read_current(conn, client, platform, target_code, item["barcode"], item["sku_id"])
            except GatewayError:
                continue
            if cur is None:
                # 无档：保持跳过
                mark_item(conn, item["item_id"], "skipped", "no_archive_on_retry")
                conn.commit()
                continue
            is_abs = platform in ("riverb", "swiftc")
            if is_abs:
                new_target = (item["target_qty"] if task["type"] == "calibration" and item["target_qty"] is not None
                              else cur + delta)
            else:
                new_target = cur + delta
            ok, err = _issue_write(conn, client, platform, target_code, item["sku_id"], item["spu_id"],
                                   item["barcode"], is_abs, delta, new_target, reason)
            if ok:
                mark_item(conn, item["item_id"], "success", "retry_ok")
                add_ledger(conn, platform, target_code, item["barcode"], item["sku_id"], delta, new_target, 0, task_id, now_s)
                conn.commit()
            else:
                mark_item(conn, item["item_id"], "failed", f"retry_failed:{err}")
                conn.commit()
    summary = finalize_task(conn, task_id)
    return summary
