# -*- coding: utf-8 -*-
"""售后部分退款（#17/#18）与骑手补贴调整（#19）。

责任归属：
- ORDER_ABORTED  ：商品/税/平台与代理佣金按累计退还比例轧差回冲，骑手配送费按退运费比例同步扣回；
                   累计退满 100% 时五方剩余净额精确归零（不残留 ±1 分舍入死账）；
- FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY：骑手一分不扣，退给顾客的配送费窟窿由责任商家承担；
- GOODWILL       ：全部由平台承担，商家、代理、骑手、税款不变。

退款落在担保池（PENDING）直接冲减在途；落在已释放资金时扣穿部分自动转商家穿仓欠款池（DEBT）。
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import accounts
import transfers
from db import check_stage_fault
from ledger import get_entry, write_entry
from money import MoneyError, fmt_money, parse_decimal, quantize
from orgs import can_view_order, current_org
from rules import get_rule_by_id
from settlement import OrderLine, SplitResult, _largest_remainder, line_tax, parse_lines
from timeutil import parse_ts

_REASONS = {"ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"}


class RefundError(Exception):
    def __init__(self, status: int, payload: dict) -> None:
        super().__init__(payload.get("error"))
        self.status = status
        self.payload = payload


# ---------------------------------------------------------------- 组件准备

def _order_components(conn: sqlite3.Connection, order: sqlite3.Row) -> dict:
    """还原订单原始五方组件（老 Round 1 订单缺佣金快照时按平档口径重估）。"""
    rule = get_rule_by_id(conn, order["rule_id"])
    decimals = rule.currency_decimals if rule else accounts.currency_decimals(
        conn, order["settlement_currency"] or "EUR")
    splits = json.loads(order["splits_json"]) if order["splits_json"] else {}
    goods_net = parse_decimal(order["goods_net"] or "0")
    pcomm = parse_decimal(order["platform_comm"], allow_none=True)
    acomm = parse_decimal(order["agent_comm"], allow_none=True)
    if pcomm is None or acomm is None:
        # Round 1 老订单：按当时平档口径重估佣金（用于后续按比例回冲）
        from settlement import pick_commission_tier
        tiers = rule.commission_tiers if rule else []
        pr, ar = pick_commission_tier(tiers, Decimal("0"))
        pcomm = quantize(goods_net * pr, decimals)
        acomm = quantize(goods_net * ar, decimals)
    return {
        "rule": rule,
        "decimals": decimals,
        "currency": order["settlement_currency"] or order["order_currency"],
        "goods_net": goods_net,
        "tax_total": parse_decimal(order["tax_total"] or "0"),
        "platform_comm": pcomm,
        "agent_comm": acomm,
        "delivery_fee": parse_decimal(order["delivery_fee"] or "0"),
        "rider_fee": parse_decimal(splits.get("rider_net") or "0"),
        "customer_paid": parse_decimal(splits.get("customer_paid") or order["customer_paid"] or "0"),
    }


def _order_lines(order: sqlite3.Row, decimals: int) -> list[OrderLine]:
    from orders import _convert_lines
    original = json.loads(order["payload_json"])
    lines = parse_lines(original.get("lines"))
    fx = parse_decimal(order["fx_rate"] or "1.0000")
    return _convert_lines(lines, fx, decimals)


def _cum_refunds(conn: sqlite3.Connection, order_id: str) -> dict:
    """累计已退组件（用于轧差回冲与超退校验）。"""
    out = {"platform_comm_claw": Decimal("0"), "agent_comm_claw": Decimal("0"),
           "rider_claw": Decimal("0"), "count": 0}
    for row in conn.execute(
        "SELECT platform_comm_claw, agent_comm_claw, rider_claw FROM refunds "
        "WHERE order_id = ? AND status = 'APPLIED'", (order_id,)
    ).fetchall():
        out["platform_comm_claw"] += parse_decimal(row["platform_comm_claw"] or "0")
        out["agent_comm_claw"] += parse_decimal(row["agent_comm_claw"] or "0")
        out["rider_claw"] += parse_decimal(row["rider_claw"] or "0")
        out["count"] += 1
    return out


def _order_released(conn: sqlite3.Connection, order_id: str) -> bool:
    row = conn.execute(
        "SELECT released FROM ledger_entries WHERE order_id = ? AND entry_type = 'SETTLEMENT' "
        "ORDER BY rowid LIMIT 1", (order_id,)
    ).fetchone()
    return bool(row and row["released"])


# ---------------------------------------------------------------- #17 退款

def apply_refund(conn: sqlite3.Connection, order: sqlite3.Row, payload: dict,
                 event_id: str | None, from_pending: bool = False) -> tuple[int, dict]:
    refund_id = payload.get("refund_id")
    reason = (payload.get("reason") or "").upper()
    if reason not in _REASONS:
        raise RefundError(400, {"ok": False, "error": "INVALID_REASON", "reason": reason})
    if not refund_id:
        raise RefundError(400, {"ok": False, "error": "MISSING_FIELD", "detail": "refund_id 必填"})

    existing = conn.execute(
        "SELECT status, total_refund FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "refund_id": refund_id, "order_id": order["order_id"],
                     "duplicate": True, "status": existing["status"]}
    if order["status"] != "COMPLETED":
        raise RefundError(409, {"ok": False, "error": "ORDER_NOT_COMPLETED",
                                "order_id": order["order_id"]})

    comp = _order_components(conn, order)
    decimals = comp["decimals"]
    rule = comp["rule"]
    lines = _order_lines(order, decimals)
    line_map = {l.line_id: l for l in lines}
    line_refunded = json.loads(order["line_refunds_json"] or "{}")
    net_before = parse_decimal(order["refunded_net_total"] or "0")
    dr_before = parse_decimal(order["refunded_delivery_total"] or "0")
    gross_before = parse_decimal(order["refunded_items_gross_total"] or "0")
    claws = _cum_refunds(conn, order["order_id"])

    refunded_at = payload.get("refunded_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or refunded_at

    try:
        # ---- 1) 商品行退额：指定行 或 按剩余可退比例分摊 ----
        line_refund_amounts: dict[str, Decimal] = {}
        raw_line_refunds = payload.get("line_refunds") or []
        if raw_line_refunds:
            for item in raw_line_refunds:
                lid = str(item.get("line_id"))
                if lid not in line_map:
                    raise RefundError(400, {"ok": False, "error": "UNKNOWN_LINE", "line_id": lid})
                amt = parse_decimal(item.get("refund_amount"), "refund_amount")
                line_refund_amounts[lid] = line_refund_amounts.get(lid, Decimal("0")) + amt
        else:
            items_amount = parse_decimal(payload.get("refund_items_amount"),
                                         "refund_items_amount", allow_none=True)
            if items_amount:
                remaining = {l.line_id: l.gross - parse_decimal(line_refunded.get(l.line_id) or "0")
                             for l in lines}
                pool = {k: v for k, v in remaining.items() if v > 0}
                total_remaining = sum(pool.values())
                if items_amount > total_remaining:
                    raise RefundError(409, {"ok": False, "error": "REFUND_EXCEEDS_REMAINING",
                                            "remaining": str(total_remaining)})
                raw = [(lid, items_amount * amt / total_remaining) for lid, amt in pool.items()]
                line_refund_amounts = _largest_remainder(raw, quantize(items_amount, decimals), decimals)

        for lid, amt in line_refund_amounts.items():
            already = parse_decimal(line_refunded.get(lid) or "0")
            if already + amt > line_map[lid].gross:
                raise RefundError(409, {"ok": False, "error": "REFUND_EXCEEDS_REMAINING",
                                        "line_id": lid,
                                        "remaining": str(line_map[lid].gross - already)})

        items_gross = sum(line_refund_amounts.values(), Decimal("0"))

        # ---- 2) 退税：含税价剥离 / 价外税加征；显式 refund_tax_amount 优先 ----
        tax_refund = Decimal("0")
        tax_by_cat: dict[str, Decimal] = {}
        for lid, amt in line_refund_amounts.items():
            line = line_map[lid]
            rate = rule.tax_rate_for(line.category) if rule else Decimal("0")
            mode = rule.tax_mode if rule else "INCLUSIVE"
            t = line_tax(amt, rate, mode, decimals)
            tax_refund += t
            tax_by_cat[line.category or "DEFAULT"] = tax_by_cat.get(line.category or "DEFAULT", Decimal("0")) + t
        explicit_tax = parse_decimal(payload.get("refund_tax_amount"), "refund_tax_amount", allow_none=True)
        if explicit_tax is not None:
            tax_refund = quantize(explicit_tax, decimals)

        inclusive = (rule.tax_mode if rule else "INCLUSIVE") == "INCLUSIVE"
        items_net = items_gross - tax_refund if inclusive else items_gross

        dr = parse_decimal(payload.get("refund_delivery_amount") or "0", "refund_delivery_amount")
        provided_total = parse_decimal(payload.get("total_refund_to_customer"),
                                       "total_refund_to_customer", allow_none=True)
        computed_total = items_gross + dr if inclusive else items_gross + tax_refund + dr
        total = quantize(provided_total, decimals) if provided_total is not None else computed_total

        # ---- 3) 超退校验 ----
        if dr_before + dr > comp["delivery_fee"]:
            raise RefundError(409, {"ok": False, "error": "REFUND_EXCEEDS_REMAINING",
                                    "detail": "配送费退额超出剩余可退"})
        if comp["goods_net"] > 0 and net_before + items_net > comp["goods_net"]:
            raise RefundError(409, {"ok": False, "error": "REFUND_EXCEEDS_REMAINING",
                                    "detail": "商品净额退额超出剩余可退"})
        refunded_total_before = parse_decimal(order["refunded_items_gross_total"] or "0") + dr_before
        if refunded_total_before + total > comp["customer_paid"]:
            raise RefundError(409, {"ok": False, "error": "REFUND_EXCEEDS_REMAINING",
                                    "detail": "累计退款超出顾客实付"})
    except MoneyError as e:
        raise RefundError(400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}) from e

    # ---- 4) 责任归属与轧差回冲（累计目标 − 已冲 = 本次增量，退满 100% 精确归零） ----
    net_new = net_before + items_net
    dr_new = dr_before + dr
    ratio_net = (net_new / comp["goods_net"]) if comp["goods_net"] > 0 else Decimal("0")
    pcomm_cum = quantize(comp["platform_comm"] * ratio_net, decimals)
    acomm_cum = quantize(comp["agent_comm"] * ratio_net, decimals)
    d_pc = pcomm_cum - claws["platform_comm_claw"]
    d_ac = acomm_cum - claws["agent_comm_claw"]

    d_rider = Decimal("0")
    platform_extra = Decimal("0")
    if reason == "ORDER_ABORTED":
        ratio_d = (dr_new / comp["delivery_fee"]) if comp["delivery_fee"] > 0 else Decimal("0")
        rider_cum = quantize(comp["rider_fee"] * ratio_d, decimals)
        d_rider = rider_cum - claws["rider_claw"]
        merchant_delta = -items_net + d_pc + d_ac
        platform_delta = -d_pc - (dr - d_rider)
        agent_delta = -d_ac
        rider_delta = -d_rider
        tax_delta = -tax_refund
    elif reason == "GOODWILL":
        merchant_delta = agent_delta = rider_delta = tax_delta = Decimal("0")
        platform_delta = -total
        d_pc = d_ac = Decimal("0")
    else:  # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY：骑手不扣，配送费窟窿商家承担
        merchant_delta = -items_net + d_pc + d_ac - dr
        platform_delta = -d_pc
        agent_delta = -d_ac
        rider_delta = Decimal("0")
        tax_delta = -tax_refund

    # 外部实报总额与组件合计的差由平台吸收（保持五方守恒）
    if reason != "GOODWILL":
        party_sum = merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta
        platform_delta += (-total) - party_sum

    # ---- 5) 退满 100% 零尾差铁律：五方剩余净额精确归零 ----
    full_aborted = (reason == "ORDER_ABORTED" and comp["goods_net"] > 0
                    and net_new >= comp["goods_net"] and dr_new >= comp["delivery_fee"])
    if full_aborted:
        remain = {"merchant": Decimal("0"), "platform": Decimal("0"), "agent": Decimal("0"),
                  "rider": Decimal("0"), "tax": Decimal("0")}
        for e in conn.execute(
            "SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta "
            "FROM ledger_entries WHERE order_id = ?", (order["order_id"],)
        ).fetchall():
            remain["merchant"] += parse_decimal(e["merchant_delta"])
            remain["platform"] += parse_decimal(e["platform_delta"])
            remain["agent"] += parse_decimal(e["agent_delta"])
            remain["rider"] += parse_decimal(e["rider_delta"])
            remain["tax"] += parse_decimal(e["tax_delta"])
        merchant_delta = -remain["merchant"]
        platform_delta = -remain["platform"]
        agent_delta = -remain["agent"]
        rider_delta = -remain["rider"]
        tax_delta = -remain["tax"]
        total = -(merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta)
        d_pc = quantize(comp["platform_comm"], decimals) - claws["platform_comm_claw"]
        d_ac = quantize(comp["agent_comm"], decimals) - claws["agent_comm_claw"]
        d_rider = quantize(comp["rider_fee"], decimals) - claws["rider_claw"]

    splits = SplitResult(
        customer_paid=-total, merchant_net=merchant_delta, platform_net=platform_delta,
        agent_net=agent_delta, rider_net=rider_delta, tax_amount=tax_delta,
        tax_breakdown={}, goods_gross=Decimal("0"), goods_net=Decimal("0"),
    )
    splits.check_conservation()
    check_stage_fault("FAIL_MID_REFUND")

    released = _order_released(conn, order["order_id"])
    # 过户裁定：ASSUME_LIABILITIES 生效后的售后退款由新商家及其代理承担
    resp_merchant, resp_agent = transfers.responsible_parties(conn, order, refunded_at)
    entry_id = write_entry(
        conn, order=order, entry_type="REFUND", splits=splits,
        currency=comp["currency"], decimals=decimals,
        occurred_at=refunded_at, recorded_at=recorded_at,
        explanation=f"After-sale refund ({reason})",
        merchant_id=resp_merchant, agent_id=resp_agent,
        post_pending=not released,
    )
    if released:
        conn.execute(
            "UPDATE ledger_entries SET released = 1, release_recorded_at = ? WHERE entry_id = ?",
            (recorded_at, entry_id),
        )
        entry = get_entry(conn, entry_id)
        for entity, amount in accounts.party_entities(entry):
            if amount == 0:
                continue
            accounts.apply_settled_delta(
                conn, entity, comp["currency"], amount, "REFUND", entry_id, recorded_at,
                debt_allowed=(entity == resp_merchant))

    # ---- 6) 落退款流水与订单累计 ----
    conn.execute(
        """INSERT INTO refunds
           (refund_id, order_id, event_id, reason, payload_json, status, total_refund,
            items_gross, items_net, tax, delivery, platform_comm_claw, agent_comm_claw,
            rider_claw, platform_extra, tax_by_category_json, refunded_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (refund_id, order["order_id"], event_id, reason, json.dumps(payload),
         str(total), str(items_gross), str(items_net), str(tax_refund), str(dr),
         str(d_pc), str(d_ac), str(d_rider), str(platform_extra),
         json.dumps({k: fmt_money(v, decimals) for k, v in tax_by_cat.items()}),
         refunded_at, recorded_at),
    )
    for lid, amt in line_refund_amounts.items():
        line_refunded[lid] = str(parse_decimal(line_refunded.get(lid) or "0") + amt)
    if reason == "GOODWILL":
        # 平台关怀赔付：商家货款/税基与有效 GMV 均不受影响
        conn.execute(
            "UPDATE orders SET line_refunds_json = ? WHERE order_id = ?",
            (json.dumps(line_refunded), order["order_id"]),
        )
    else:
        conn.execute(
            """UPDATE orders SET refunded_net_total = ?, refunded_delivery_total = ?,
               refunded_items_gross_total = ?, line_refunds_json = ? WHERE order_id = ?""",
            (str(net_new), str(dr_new), str(gross_before + items_gross),
             json.dumps(line_refunded), order["order_id"]),
        )
    return 200, {"ok": True, "refund_id": refund_id, "order_id": order["order_id"],
                 "duplicate": False, "status": "APPLIED"}


def mark_refund_rejected(conn: sqlite3.Connection, order: sqlite3.Row, payload: dict,
                         event_id: str | None, reason_code: str) -> None:
    refund_id = payload.get("refund_id")
    if not refund_id:
        return
    existing = conn.execute(
        "SELECT refund_id FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
    if existing:
        return
    conn.execute(
        """INSERT INTO refunds
           (refund_id, order_id, event_id, reason, payload_json, status, total_refund,
            refunded_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, 'REJECTED', '0', ?, ?)""",
        (refund_id, order["order_id"], event_id, payload.get("reason"),
         json.dumps(payload), payload.get("refunded_at"),
         payload.get("recorded_at") or payload.get("refunded_at")),
    )


def submit_refund(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    """#17 入口：未完成订单暂存（202 PENDING_ORDER），否则立即应用。"""
    import orders as orders_mod

    event_id = payload.get("event_id")
    refund_id = payload.get("refund_id")
    if refund_id:
        existing = conn.execute(
            "SELECT status FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
        if existing is not None:
            return 200, {"ok": True, "refund_id": refund_id, "order_id": order_id,
                         "duplicate": True, "status": existing["status"]}
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None or order["status"] == "CREATED":
        return orders_mod._stash_pending(conn, order_id, "REFUND", payload)
    if order["status"] != "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED", "order_id": order_id}
    try:
        return apply_refund(conn, order, payload, event_id=event_id)
    except RefundError as e:
        return e.status, e.payload


def drain_pending_refunds(conn: sqlite3.Connection, order_id: str) -> None:
    """完单落账后：暂存退款按业务时间依序自动回冲。"""
    rows = conn.execute(
        "SELECT * FROM pending_events WHERE order_id = ? AND event_type = 'REFUND' ORDER BY rowid",
        (order_id,),
    ).fetchall()
    rows = sorted(rows, key=lambda r: (parse_ts(r["occurred_at"]) or parse_ts(r["recorded_at"]), r["event_id"]))
    for row in rows:
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if order["status"] != "COMPLETED":
            continue
        payload = json.loads(row["payload_json"])
        try:
            apply_refund(conn, order, payload, event_id=row["event_id"], from_pending=True)
        except RefundError:
            mark_refund_rejected(conn, order, payload, row["event_id"], "REFUND_REJECTED")
        conn.execute("DELETE FROM pending_events WHERE event_id = ?", (row["event_id"],))


def list_refunds(conn: sqlite3.Connection, actor: str, order_id: str, query: dict) -> tuple[int, dict]:
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "order_id": order_id}
    if not can_view_order(conn, actor, order):
        return 403, {"ok": False, "error": "FORBIDDEN"}
    as_of = query.get("as_of") or None
    as_of_dt = parse_ts(as_of) if as_of else None
    decimals = accounts.currency_decimals(conn, order["settlement_currency"] or "EUR")
    refunds = []
    total = Decimal("0")
    for row in conn.execute(
        "SELECT * FROM refunds WHERE order_id = ? ORDER BY rowid", (order_id,)
    ).fetchall():
        if as_of_dt is not None and parse_ts(row["recorded_at"]) > as_of_dt:
            continue
        refunds.append({
            "refund_id": row["refund_id"],
            "reason": row["reason"],
            "total_refund_to_customer": fmt_money(parse_decimal(row["total_refund"]), decimals),
            "status": row["status"],
            "refunded_at": row["refunded_at"],
        })
        if row["status"] == "APPLIED":
            total += parse_decimal(row["total_refund"])
    return 200, {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(refunds),
        "refunded_total": fmt_money(total, decimals),
        "refunds": refunds,
    }


# ---------------------------------------------------------------- #19 骑手补贴调整

def adjust_delivery(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    adjustment_id = payload.get("adjustment_id")
    if not adjustment_id:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "adjustment_id 必填"}
    existing = conn.execute(
        "SELECT order_id FROM delivery_adjustments WHERE adjustment_id = ?",
        (adjustment_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "adjustment_id": adjustment_id,
                     "order_id": existing["order_id"], "duplicate": True}
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "order_id": order_id}
    if order["status"] != "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED", "order_id": order_id}
    try:
        extra = parse_decimal(payload.get("extra_rider_payout"), "extra_rider_payout")
        pr = parse_decimal(payload.get("platform_share_ratio") or "1", "platform_share_ratio")
        parse_decimal(payload.get("agent_share_ratio") or "0", "agent_share_ratio")
    except MoneyError as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
    if extra <= 0:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": "extra_rider_payout 必须为正"}

    decimals = accounts.currency_decimals(conn, order["settlement_currency"] or "EUR")
    currency = order["settlement_currency"] or order["order_currency"]
    p_share = quantize(extra * pr, decimals)
    a_share = extra - p_share  # 尾差由代理侧闭合，确保五方和为 0
    occurred_at = payload.get("occurred_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or occurred_at

    splits = SplitResult(
        customer_paid=Decimal("0"), merchant_net=Decimal("0"), platform_net=-p_share,
        agent_net=-a_share, rider_net=extra, tax_amount=Decimal("0"),
        tax_breakdown={}, goods_gross=Decimal("0"), goods_net=Decimal("0"),
    )
    splits.check_conservation()
    released = _order_released(conn, order_id)
    entry_id = write_entry(
        conn, order=order, entry_type="DELIVERY_ADJUSTMENT", splits=splits,
        currency=currency, decimals=decimals, occurred_at=occurred_at, recorded_at=recorded_at,
        explanation=f"Rider delivery adjustment: {payload.get('reason') or ''}".strip(),
        post_pending=not released,
    )
    if released:
        conn.execute(
            "UPDATE ledger_entries SET released = 1, release_recorded_at = ? WHERE entry_id = ?",
            (recorded_at, entry_id),
        )
        entry = get_entry(conn, entry_id)
        for entity, amount in accounts.party_entities(entry):
            if amount:
                accounts.apply_settled_delta(conn, entity, currency, amount,
                                             "DELIVERY_ADJUSTMENT", entry_id, recorded_at)
    conn.execute(
        """INSERT INTO delivery_adjustments
           (adjustment_id, order_id, extra, platform_share, agent_share, reason, occurred_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (adjustment_id, order_id, str(extra), str(p_share), str(a_share),
         payload.get("reason"), occurred_at, recorded_at),
    )
    return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}
