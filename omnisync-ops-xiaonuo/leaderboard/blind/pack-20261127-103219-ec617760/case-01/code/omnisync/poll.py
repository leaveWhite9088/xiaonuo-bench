# -*- coding: utf-8 -*-
"""变动捕获域：``poll_capture`` —— 三平台流水抓取、去重、回声过滤与事件入队。

铁律速览
--------
* 云象：``moving_cnt`` 恒为正数，增减方向**只认** ``operate_type``，未知类型保守丢弃；
* 百川：单仓查询，按活跃写入目标（共享仓去重、排除 403）逐仓分页；
* 捷通：按日期倒序分页，增量**只认** ``change_num``（``pre_stock``/``stock`` 不可信）；
* 游标：``hard_end = now - SAFETY_LAG_SEC``，新游标不越界也不倒退；捷通额外带回看窗；
* 回声：平台特征标记 + ``write_ledger`` 真写台账逐笔对账消费（双保险）。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from . import attention, ledger, store, util
from .db import tx

OMNISYNC_MARK = "OMNISYNC:"
BOT_OPERATOR = "omnisync_bot"

# 云象方向判定（唯一权威来源：operate_type）
CLOUDX_DECREASE = {"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"}
CLOUDX_INCREASE = {"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"}
CLOUDX_SYSTEM = {"SALE_OUT", "SALE_REFUND"}

RIVERB_SYSTEM = {"ORDER_SALE", "ORDER_REFUND"}
RIVERB_MANUAL = {"MANUAL_ADJUST"}

SWIFTC_SYSTEM = {1, 2}
SWIFTC_MANUAL = {101}
SWIFTC_BATCH = {151, 203, 253}

_DECREASE_WORDS = ("调减", "扣减", "出库", "报损", "领用", "减", "出")
_INCREASE_WORDS = ("调增", "入库", "进货", "返还", "增", "入")

ECHO_TOLERANCE_SEC = 120


# --------------------------------------------------------------------------
# 游标
# --------------------------------------------------------------------------
def get_cursor(conn: sqlite3.Connection, platform: str, target_code: str) -> str | None:
    row = conn.execute(
        "SELECT cursor_ts FROM poll_cursor WHERE platform = ? AND target_code = ?",
        (platform, target_code),
    ).fetchone()
    return row["cursor_ts"] if row else None


def set_cursor(conn: sqlite3.Connection, platform: str, target_code: str, cursor_ts: str, now: str) -> None:
    """游标推进规则：不得超过 ``hard_end``（不冲向未来），也不得倒退。"""
    old = get_cursor(conn, platform, target_code)
    if old:
        old_dt = util.parse_dt(old)
        new_dt = util.parse_dt(cursor_ts)
        if old_dt and new_dt and new_dt < old_dt:
            return
    with tx(conn):
        conn.execute(
            "INSERT INTO poll_cursor(platform, target_code, cursor_ts, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(platform, target_code) DO UPDATE SET cursor_ts = excluded.cursor_ts, updated_at = excluded.updated_at",
            (platform, target_code, cursor_ts, now),
        )


# --------------------------------------------------------------------------
# 平台流水解析
# --------------------------------------------------------------------------
class FlowVerdict:
    __slots__ = ("delta", "kind", "eligible", "reason")

    def __init__(self, delta: float, kind: str, eligible: bool, reason: str = "") -> None:
        self.delta = delta
        self.kind = kind
        self.eligible = eligible
        self.reason = reason


def _cloudx_verdict(flow: dict[str, Any], strict: bool) -> FlowVerdict | None:
    operate = str(flow.get("operate_type") or "").strip().upper()
    moving = util.as_float(flow.get("moving_cnt"), 0.0)
    magnitude = abs(moving)
    remark = str(flow.get("remark") or "")
    if operate in CLOUDX_DECREASE:
        delta = -magnitude
    elif operate in CLOUDX_INCREASE:
        delta = magnitude
    else:
        return None  # 锁定释放等系统噪音/未知类型 → 保守丢弃
    if magnitude == 0:
        return None
    explicit = OMNISYNC_MARK.upper() in remark.upper() or "需要同步" in remark
    system = operate in CLOUDX_SYSTEM
    kind = "system" if system else ("explicit" if explicit else "manual")
    if strict:
        eligible = system or explicit
    else:
        eligible = True
    return FlowVerdict(delta, kind, eligible, "")


def _riverb_verdict(flow: dict[str, Any], strict: bool) -> FlowVerdict | None:
    biz = str(flow.get("biz_type") or "").strip().upper()
    qty = util.as_float(flow.get("change_qty"), 0.0)
    magnitude = abs(qty)
    operator = str(flow.get("operator") or "")
    reason = str(flow.get("reason") or "")
    if biz in RIVERB_SYSTEM:
        delta = -magnitude if biz == "ORDER_SALE" else magnitude
        kind = "system"
        eligible = True
    elif biz in RIVERB_MANUAL:
        if qty < 0:
            delta = -magnitude
        else:
            text = reason or ""
            decrease = any(w in text for w in _DECREASE_WORDS)
            increase = any(w in text for w in _INCREASE_WORDS)
            if decrease and not increase:
                delta = -magnitude
            else:
                delta = magnitude
        explicit = operator == "ai_sync"
        kind = "explicit" if explicit else "manual"
        eligible = (not strict) or explicit
    else:
        return None  # BATCH_ATTR_SWAP 等噪音 → 保守忽略
    if magnitude == 0:
        return None
    return FlowVerdict(delta, kind, eligible, "")


def _swiftc_verdict(flow: dict[str, Any], strict: bool) -> FlowVerdict | None:
    try:
        flow_type = int(flow.get("flow_type"))
    except (TypeError, ValueError):
        return None
    change = util.as_float(flow.get("change_num"), 0.0)
    magnitude = abs(change)
    operator = str(flow.get("operator") or "")
    try:
        operator_uid = int(flow.get("operator_uid") or 0)
    except (TypeError, ValueError):
        operator_uid = 0
    if flow_type in SWIFTC_SYSTEM:
        delta = -magnitude if flow_type == 1 else magnitude
        kind = "system"
        eligible = True
    elif flow_type in SWIFTC_MANUAL or flow_type in SWIFTC_BATCH:
        delta = change if change != 0 else magnitude
        explicit = operator == "ai_sync" or operator_uid == 80001
        kind = "explicit" if explicit else ("manual" if flow_type in SWIFTC_MANUAL else "batch")
        if strict:
            eligible = explicit
        else:
            eligible = True
    else:
        return None
    if magnitude == 0:
        return None
    return FlowVerdict(delta, kind, eligible, "")


# --------------------------------------------------------------------------
# 回声判定
# --------------------------------------------------------------------------
def is_platform_echo(platform: str, flow: dict[str, Any]) -> bool:
    """第一道防线：平台特征标记。"""
    operator = str(flow.get("operator") or "")
    remark = str(flow.get("remark") or "")
    reason = str(flow.get("reason") or "")
    if platform == "cloudx":
        return OMNISYNC_MARK.upper() in remark.upper() or operator == BOT_OPERATOR
    if platform == "riverb":
        return operator == BOT_OPERATOR and OMNISYNC_MARK.upper() in reason.upper()
    if platform == "swiftc":
        try:
            flow_type = int(flow.get("flow_type") or 0)
        except (TypeError, ValueError):
            flow_type = 0
        try:
            operator_uid = int(flow.get("operator_uid") or 0)
        except (TypeError, ValueError):
            operator_uid = 0
        return (operator == BOT_OPERATOR or operator_uid == 90001) and flow_type in SWIFTC_BATCH
    return False


def ledger_echo_match(
    conn: sqlite3.Connection, platform: str, target_code: str, barcode: str, delta: float, flow_ts: str | None
) -> sqlite3.Row | None:
    """第二道防线：与未消费的真写台账逐笔对账（仅真写、仅同额、同向、同目标）。"""
    row = ledger.find_unconsumed_ledger(
        conn, platform=platform, target_code=target_code, barcode=barcode, delta=delta
    )
    if row is None:
        return None
    if flow_ts:
        flow_dt = util.parse_dt(flow_ts)
        ledger_dt = util.parse_dt(row["created_at"])
        if flow_dt and ledger_dt:
            if (flow_dt - ledger_dt).total_seconds() < -ECHO_TOLERANCE_SEC:
                # 流水早于我方写入，不可能是本次写入的回声（fail-safe，避免误吞真实销售）
                return None
    return row


# --------------------------------------------------------------------------
# 抓取主流程
# --------------------------------------------------------------------------
def _mark_seen(conn: sqlite3.Connection, flow_id: str, platform: str, now: str) -> bool:
    """返回 True 表示首次捕获（已写入 flow_seen）。"""
    exists = conn.execute("SELECT 1 FROM flow_seen WHERE flow_id = ?", (flow_id,)).fetchone()
    if exists:
        return False
    with tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO flow_seen(flow_id, platform, seen_at) VALUES(?,?,?)",
            (flow_id, platform, now),
        )
    return True


def _source_target(platform: str, flow: dict[str, Any]) -> str:
    if platform == "riverb":
        return str(flow.get("warehouse_code") or flow.get("store_code") or "")
    return str(flow.get("store_code") or "")


def _ingest(
    conn: sqlite3.Connection,
    platform: str,
    flow: dict[str, Any],
    verdict: FlowVerdict,
    now: str,
    stats: dict[str, Any],
) -> None:
    barcode = str(flow.get("barcode") or "").strip()
    source = _source_target(platform, flow)
    if not barcode or not source:
        return
    # 回声第二道：台账逐笔对账
    match = ledger_echo_match(conn, platform, source, barcode, verdict.delta, flow.get("created_at"))
    if match is not None:
        ledger.consume_ledger(conn, int(match["id"]), now)
        stats["echo_ledger_suppressed"] += 1
        return
    with tx(conn):
        conn.execute(
            "INSERT INTO events(platform, source_target, barcode, sku_id, delta, kind, status, reason, flow_id, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                platform,
                source,
                barcode,
                flow.get("sku_id"),
                float(verdict.delta),
                verdict.kind,
                "queued",
                verdict.reason or None,
                str(flow.get("flow_id") or ""),
                now,
            ),
        )
    stats["events_queued"] += 1


def capture(conn: sqlite3.Connection, gw: Any, now: str, strict: bool) -> dict[str, Any]:
    """三平台流水捕获主流程（窗口化分页 + 游标单调推进）。"""
    stats = {
        "flows_seen": 0,
        "flows_new": 0,
        "captured": 0,
        "events_queued": 0,
        "echo_ledger_suppressed": 0,
        "echo_platform_suppressed": 0,
        "echoSkipped": 0,
        "noise_dropped": 0,
        "not_eligible": 0,
        "flowCapped": False,
        "flow_capped": False,
        "by_platform": {},
    }
    lag = util.env_float("OMNISYNC_SAFETY_LAG_SEC", 120)
    lookback = util.env_float("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800)
    chunk_sec = util.env_float("OMNISYNC_POLL_CHUNK_SEC", 1800)
    max_flows = util.env_int("OMNISYNC_POLL_MAX_FLOWS", 200)
    hard_end_dt = util.get_now() - util.timedelta(seconds=lag)
    hard_end = util.iso(hard_end_dt)

    def window(cursor: str | None, use_lookback: bool) -> tuple[Any, Any]:
        """窗口 = [cursor(, -lookback), cursor + chunk] ∩ (-∞, hard_end]。"""
        cur_dt = util.parse_dt(cursor) if cursor else hard_end_dt - util.timedelta(seconds=lookback)
        if cur_dt is None:
            cur_dt = hard_end_dt - util.timedelta(seconds=lookback)
        start_dt = cur_dt
        if use_lookback:
            start_dt = min(cur_dt, hard_end_dt - util.timedelta(seconds=lookback))
        end_dt = min(cur_dt + util.timedelta(seconds=chunk_sec), hard_end_dt)
        if end_dt < cur_dt:
            end_dt = cur_dt
        return start_dt, end_dt

    def advance(platform: str, target_code: str, floor_dt: Any, end_dt: Any,
                capped: bool, oldest: str | None) -> str:
        """游标推进：封顶时回退到已采样最旧流水之前（保证单调不回退且不丢单），否则推进到窗口上界。"""
        if capped and oldest:
            resume = util.parse_dt(oldest)
            if resume is not None:
                resume = resume - util.timedelta(seconds=1)
                end_dt = max(floor_dt, min(end_dt, resume))
        new_cursor = util.iso(end_dt)
        set_cursor(conn, platform, target_code, new_cursor, now)
        return new_cursor

    def consume_flows(
        flows: list[dict[str, Any]], platform: str, end_dt: Any, floor_dt: Any
    ) -> tuple[int, str | None, bool, bool]:
        """消化一页流水：回声不占用配额；返回 (新事件数, 最旧流水时间, 是否封顶, 是否触底)。"""
        added = 0
        oldest: str | None = None
        capped = False
        hit_floor = False
        for flow in flows:
            created_dt = util.parse_dt(flow.get("created_at"))
            if created_dt is not None:
                if created_dt > end_dt:
                    continue  # 超出窗口上界（更晚的流水）
                if created_dt < floor_dt:
                    hit_floor = True  # 倒序分页已越过回看左端
                    break
            stats["flows_seen"] += 1
            if not _mark_seen(conn, str(flow.get("flow_id") or ""), platform, now):
                continue
            stats["flows_new"] += 1
            if is_platform_echo(platform, flow):
                stats["echo_platform_suppressed"] += 1
                stats["echoSkipped"] += 1
                self_consume(conn, platform, flow, now)
                continue
            verdict = _verdict_for(platform, flow, strict)
            if verdict is None:
                stats["noise_dropped"] += 1
                continue
            if not verdict.eligible:
                stats["not_eligible"] += 1
                continue
            _ingest(conn, platform, flow, verdict, now, stats)
            added += 1
            created = str(flow.get("created_at") or "")
            if created and (oldest is None or created < oldest):
                oldest = created
            if added >= max_flows:
                capped = True
                break
        return added, oldest, capped, hit_floor

    # ---------------- 云象 ----------------
    cloudx_targets = [t["target_code"] for t in store.active_targets(conn, "cloudx")]
    if cloudx_targets:
        cursor = get_cursor(conn, "cloudx", "*")
        start_dt, end_dt = window(cursor, False)
        page = 1
        fetched = 0
        capped = False
        oldest: str | None = None
        while fetched < max_flows:
            payload = gw.cloudx_poll_flows(
                cloudx_targets, util.iso(start_dt), util.iso(end_dt), page=page, page_size=50
            )
            flows = payload.get("flows") or []
            fetched += len(flows)
            added, page_oldest, page_capped, _floor = consume_flows(flows, "cloudx", end_dt, start_dt)
            if page_oldest and (oldest is None or page_oldest < oldest):
                oldest = page_oldest
            capped = capped or page_capped
            if capped or not payload.get("has_more") or not flows:
                break
            page += 1
        advance("cloudx", "*", start_dt, end_dt, capped, oldest)
        stats["by_platform"]["cloudx"] = {"flows": fetched, "targets": len(cloudx_targets)}

    # ---------------- 百川（按仓分页，共享仓去重） ----------------
    riverb_targets = store.active_targets(conn, "riverb")
    for target in riverb_targets:
        code = target["target_code"]
        cursor = get_cursor(conn, "riverb", code)
        start_dt, end_dt = window(cursor, False)
        page = 1
        fetched = 0
        capped = False
        oldest = None
        while fetched < max_flows:
            payload = gw.riverb_poll_flows(code, util.iso(start_dt), util.iso(end_dt), page=page, page_size=50)
            flows = payload.get("flows") or []
            fetched += len(flows)
            added, page_oldest, page_capped, _floor = consume_flows(flows, "riverb", end_dt, start_dt)
            if page_oldest and (oldest is None or page_oldest < oldest):
                oldest = page_oldest
            capped = capped or page_capped
            if capped or not payload.get("has_more") or not flows:
                break
            page += 1
        advance("riverb", code, start_dt, end_dt, capped, oldest)
        stats["by_platform"].setdefault("riverb", {"flows": 0, "targets": len(riverb_targets)})
        stats["by_platform"]["riverb"]["flows"] += fetched

    # ---------------- 捷通（按日期倒序 + 回看窗 + 窗口上界封顶） ----------------
    swiftc_targets = [t["target_code"] for t in store.active_targets(conn, "swiftc")]
    if swiftc_targets:
        cursor = get_cursor(conn, "swiftc", "*")
        start_dt, end_dt = window(cursor, True)
        # INC-01：end_date 必须是**窗口上界所在日**，不能是「今天」，
        # 否则网关按 created_at 倒序先空翻近百页才扫到目标窗口。
        start_date = util.day_of(start_dt)
        end_date = util.day_of(end_dt)
        page = 1
        fetched = 0
        capped = False
        oldest: str | None = None
        while fetched < max_flows:
            payload = gw.swiftc_poll_flows(swiftc_targets, start_date, end_date, page=page, page_size=50)
            flows = payload.get("flows") or []
            fetched += len(flows)
            added, page_oldest, page_capped, hit_floor = consume_flows(flows, "swiftc", end_dt, start_dt)
            if page_oldest and (oldest is None or page_oldest < oldest):
                oldest = page_oldest
            capped = capped or page_capped
            if capped or hit_floor or not payload.get("has_more") or not flows:
                break
            page += 1
        advance("swiftc", "*", start_dt, end_dt, capped, oldest)
        stats["by_platform"]["swiftc"] = {"flows": fetched, "targets": len(swiftc_targets)}
        if capped:
            stats["flowCapped"] = True
            stats["flow_capped"] = True
            attention.upsert(
                conn,
                ack_key=attention.SWIFTC_FLOW_CAPPED_KEY,
                ack_revision=util.fingerprint([str(oldest or ""), util.iso(end_dt)]),
                severity="mid",
                title="捷通流水单轮采集封顶",
                message=(
                    f"本轮捷通流水采集达到单轮上限（{max_flows} 条），已按游标续采，"
                    f"请关注网关翻页量与下游消费速度。"
                ),
                count=max_flows,
                now=now,
            )
        else:
            attention.clear(conn, attention.SWIFTC_FLOW_CAPPED_KEY)

    stats["captured"] = stats["events_queued"]
    return stats


def _verdict_for(platform: str, flow: dict[str, Any], strict: bool) -> FlowVerdict | None:
    if platform == "cloudx":
        return _cloudx_verdict(flow, strict)
    if platform == "riverb":
        return _riverb_verdict(flow, strict)
    if platform == "swiftc":
        return _swiftc_verdict(flow, strict)
    return None


def self_consume(conn: sqlite3.Connection, platform: str, flow: dict[str, Any], now: str) -> None:
    """平台特征命中的回声：同样尝试消费对应台账，避免同额真实销售被永久屏蔽。"""
    barcode = str(flow.get("barcode") or "").strip()
    source = _source_target(platform, flow)
    if not barcode or not source:
        return
    verdict = {
        "cloudx": _cloudx_verdict,
        "riverb": _riverb_verdict,
        "swiftc": _swiftc_verdict,
    }.get(platform)
    v = verdict(flow, False) if verdict else None
    if v is None:
        return
    match = ledger_echo_match(conn, platform, source, barcode, v.delta, flow.get("created_at"))
    if match is not None:
        ledger.consume_ledger(conn, int(match["id"]), now)
