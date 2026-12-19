# -*- coding: utf-8 -*-
"""售后部分/全额退款：多次累计轧差、责任归属回冲、乱序暂存与零尾差铁律。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import permissions
import transfers
from ledger import insert_ledger_entry, post_delta
from money import AmountError, fmt_minor, parse_decimal, round_minor, to_minor
from pricing import REFUND_REASONS, PricingError, assert_conserved, refund_deltas
from timeutil import parse_iso, to_iso


def _lines_of(row: sqlite3.Row) -> list[dict]:
    return json.loads(row["lines_json"] or "[]")


def _econ(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """复原原单结算经济学快照，供退款按累计比例精确回冲。"""
    decimals = int(row["currency_decimals"])
    delivery = json.loads(row["delivery_json"] or "{}")
    fee = to_minor(parse_decimal(delivery.get("customer_delivery_fee", "0"), "customer_delivery_fee"), decimals)
    rider_total = int(row["rider_earnings_minor"] or 0)
    comm = conn.execute(
        "SELECT COALESCE(SUM(platform_minor),0) AS p, COALESCE(SUM(agent_minor),0) AS a "
        "FROM commission_ledger WHERE order_id = ? AND entry_kind = 'SETTLEMENT'",
        (row["order_id"],),
    ).fetchone()
    pc = int(comm["p"])
    ac = int(comm["a"])
    sp = sa = 0
    for coupon in conn.execute(
        "SELECT platform_minor, agent_minor FROM order_coupons WHERE order_id = ?", (row["order_id"],)
    ).fetchall():
        sp += int(coupon["platform_minor"])
        sa += int(coupon["agent_minor"])
    return {
        "decimals": decimals,
        "fee": fee,
        "rider_total": rider_total,
        "pc": pc,
        "ac": ac,
        "sp": sp,
        "sa": sa,
        "net_total": int(row["net_goods_minor"]),
        "tax_total": int(row["tax_minor"]),
    }


def _cumulative_line_refunds(conn: sqlite3.Connection, order_id: str) -> dict[str, int]:
    out: dict[str, int] = {}
    rows = conn.execute(
        "SELECT line_id, COALESCE(SUM(amount_minor),0) AS s FROM refund_lines WHERE order_id = ? GROUP BY line_id",
        (order_id,),
    ).fetchall()
    for row in rows:
        out[str(row["line_id"])] = int(row["s"])
    return out


def _cumulative_delivery(conn: sqlite3.Connection, order_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(delivery_refund_minor),0) AS s FROM refunds WHERE order_id = ?", (order_id,)
    ).fetchone()
    return int(row["s"])


def _cumulative_parts(conn: sqlite3.Connection, order_id: str) -> dict:
    row = conn.execute(
        "SELECT COALESCE(SUM(platform_delta),0) AS p, COALESCE(SUM(agent_delta),0) AS a, "
        "COALESCE(SUM(net_refund_minor),0) AS n FROM refunds WHERE order_id = ?",
        (order_id,),
    ).fetchone()
    return {"pc": -int(row["p"]), "ac": -int(row["a"]), "net": int(row["n"])}


def _compute_cumulative(conn, row, econ, line_amounts: dict[str, int], extra_delivery: int):
    """按行累计回退额计算净额/税额累计值。"""
    lines = _lines_of(row)
    decimals = econ["decimals"]
    cum_net = 0
    cum_tax = 0
    cum_gross = 0
    for line in lines:
        line_id = line.get("line_id")
        eff = int(line["gross_minor"]) - int(line.get("merchant_discount_minor") or 0)
        net = int(line["net_minor"])
        cum_g = int(line_amounts.get(line_id, 0))
        if eff > 0:
            net_c = round_minor(Decimal(cum_g) * Decimal(net) / Decimal(eff))
        else:
            net_c = 0
        cum_net += net_c
        cum_tax += cum_g - net_c
        cum_gross += cum_g
    return cum_net, cum_tax, cum_gross


def request_refund(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None or str(row["status"]) != "COMPLETED":
        _stash_refund(conn, order_id, payload)
        return 202, {
            "ok": True,
            "refund_id": payload.get("refund_id"),
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_ORDER",
        }
    return _apply(conn, order_id, payload)


def _stash_refund(conn: sqlite3.Connection, order_id: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO pending_refunds(order_id, refund_id, payload_json, received_at) VALUES(?,?,?,?) "
        "ON CONFLICT(order_id, refund_id) DO UPDATE SET payload_json=excluded.payload_json, "
        "received_at=excluded.received_at",
        (
            order_id,
            payload.get("refund_id") or "",
            json.dumps(payload, ensure_ascii=False),
            payload.get("recorded_at") or "1970-01-01T00:00:00Z",
        ),
    )


def apply_pending_refunds(conn: sqlite3.Connection, order_id: str) -> None:
    rows = conn.execute(
        "SELECT refund_id, payload_json FROM pending_refunds WHERE order_id = ? ORDER BY received_at, rowid",
        (order_id,),
    ).fetchall()
    for row in rows:
        try:
            _apply(conn, order_id, json.loads(row["payload_json"]))
        finally:
            conn.execute(
                "DELETE FROM pending_refunds WHERE order_id = ? AND refund_id = ?",
                (order_id, row["refund_id"]),
            )


def _apply(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND", "order_id": order_id}
    if str(row["status"]) == "CANCELLED":
        return 409, {"ok": False, "error": "ORDER_CANCELLED", "order_id": order_id}
    if str(row["status"]) != "COMPLETED":
        _stash_refund(conn, order_id, payload)
        return 202, {"ok": True, "refund_id": payload.get("refund_id"), "order_id": order_id,
                     "duplicate": False, "status": "PENDING_ORDER"}

    refund_id = payload.get("refund_id")
    if not refund_id:
        return 400, {"ok": False, "error": "REFUND_ID_REQUIRED"}
    reason = payload.get("reason")
    if reason not in REFUND_REASONS:
        return 400, {"ok": False, "error": "INVALID_REASON", "reason": reason}

    dup = conn.execute(
        "SELECT * FROM refunds WHERE order_id = ? AND refund_id = ?", (order_id, refund_id)
    ).fetchone()
    if dup is not None:
        return 200, {"ok": True, "refund_id": refund_id, "order_id": order_id, "duplicate": True,
                     "status": str(dup["status"])}

    econ = _econ(conn, row)
    decimals = econ["decimals"]
    lines = _lines_of(row)
    line_map = {str(line.get("line_id")): line for line in lines}
    prev_line = _cumulative_line_refunds(conn, order_id)

    requested: dict[str, int] = {}
    try:
        raw_lines = payload.get("line_refunds") or []
        if raw_lines:
            for idx, item in enumerate(raw_lines):
                line_id = str(item.get("line_id"))
                if line_id not in line_map:
                    return 400, {"ok": False, "error": "LINE_NOT_FOUND", "line_id": line_id}
                amount = to_minor(parse_decimal(item.get("refund_amount"), f"line_refunds[{idx}]"), decimals)
                if amount < 0:
                    return 400, {"ok": False, "error": "INVALID_AMOUNT"}
                requested[line_id] = requested.get(line_id, 0) + amount
        else:
            items_amount = payload.get("refund_items_amount")
            if items_amount is None:
                return 400, {"ok": False, "error": "REFUND_SCOPE_REQUIRED"}
            total = to_minor(parse_decimal(items_amount, "refund_items_amount"), decimals)
            remaining = {}
            for line in lines:
                line_id = str(line.get("line_id"))
                eff = int(line["gross_minor"]) - int(line.get("merchant_discount_minor") or 0)
                left = eff - int(prev_line.get(line_id, 0))
                if left > 0:
                    remaining[line_id] = left
            if total > sum(remaining.values()):
                return 409, {"ok": False, "error": "OVER_REFUND", "detail": "退款额超过剩余可退商品额"}
            from money import allocate_proportional

            shares = allocate_proportional(total, [remaining[k] for k in remaining])
            for key, share in zip(remaining.keys(), shares):
                if share:
                    requested[key] = share
        delivery_refund = to_minor(
            parse_decimal(payload.get("refund_delivery_amount", "0"), "refund_delivery_amount"), decimals
        )
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}

    # 超退校验
    for line_id, amount in requested.items():
        line = line_map[line_id]
        eff = int(line["gross_minor"]) - int(line.get("merchant_discount_minor") or 0)
        if int(prev_line.get(line_id, 0)) + amount > eff:
            return 409, {"ok": False, "error": "OVER_REFUND", "line_id": line_id}

    new_line = dict(prev_line)
    for line_id, amount in requested.items():
        new_line[line_id] = int(new_line.get(line_id, 0)) + amount

    prev_delivery = _cumulative_delivery(conn, order_id)
    if delivery_refund < 0 or prev_delivery + delivery_refund > econ["fee"]:
        return 409, {"ok": False, "error": "OVER_REFUND", "detail": "配送费退款超额"}

    cum_net_new, cum_tax_new, _ = _compute_cumulative(conn, row, econ, new_line, delivery_refund)
    cum_net_prev, cum_tax_prev, _ = _compute_cumulative(conn, row, econ, prev_line, 0)
    net_refund = cum_net_new - cum_net_prev
    tax_refund = cum_tax_new - cum_tax_prev
    override_tax = payload.get("refund_tax_amount")
    if override_tax is not None:
        tax_refund = to_minor(parse_decimal(override_tax, "refund_tax_amount"), decimals)

    prev_parts = _cumulative_parts(conn, order_id)
    net_total = econ["net_total"] or 1
    fee = econ["fee"]

    def _cum(base: int, cum: int, den: int) -> int:
        if den <= 0:
            return 0
        return round_minor(Decimal(base) * Decimal(cum) / Decimal(den))

    cum_pc = _cum(econ["pc"], cum_net_new, net_total)
    cum_ac = _cum(econ["ac"], cum_net_new, net_total)
    cum_sp = _cum(econ["sp"], cum_net_new, net_total)
    cum_sa = _cum(econ["sa"], cum_net_new, net_total)
    cum_rider = _cum(econ["rider_total"], prev_delivery + delivery_refund, fee)
    prev_cum_rider = _cum(econ["rider_total"], prev_delivery, fee)

    # 用累计目标额求差，确保多次退款后 100% 精确归零
    pc_back = cum_pc - prev_parts["pc"]
    ac_back = cum_ac - prev_parts["ac"]
    sp_back = cum_sp - _cum(econ["sp"], prev_parts["net"], net_total)
    sa_back = cum_sa - _cum(econ["sa"], prev_parts["net"], net_total)
    rider_back = cum_rider - prev_cum_rider

    try:
        deltas = refund_deltas(
            reason=reason,
            net_refund=net_refund,
            tax_refund=tax_refund,
            delivery_refund=delivery_refund,
            pc_back=pc_back,
            ac_back=ac_back,
            sp_back=sp_back,
            sa_back=sa_back,
            rider_back=rider_back,
        )
    except PricingError as exc:
        return 400, {"ok": False, "error": "INVALID_REFUND", "detail": str(exc)}

    d_merchant, d_platform, d_agent = deltas.merchant, deltas.platform, deltas.agent
    d_rider, d_tax, d_customer = deltas.rider, deltas.tax, deltas.customer
    assert_conserved(deltas)

    occurred_at = payload.get("refunded_at") or payload.get("recorded_at") or row["ordered_at"]
    recorded_at = payload.get("recorded_at") or occurred_at
    funds_stage = str(row["funds_stage"])
    currency = str(row["settlement_currency"])
    period = str(row["period"])

    # 承债式过户后新发生的售后责任改由承接商家/代理承担
    assumed = transfers.assume_owner(conn, str(row["store_id"]), occurred_at)
    merchant_entity = assumed[0] if assumed else row["merchant_id"]
    agent_entity = (assumed[1] if assumed else row["agent_id"])

    entry_seq = insert_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="REFUND",
        period=period,
        currency=currency,
        merchant_id=merchant_entity,
        agent_id=agent_entity,
        rider_id=row["rider_id"],
        splits=_DeltaView(d_merchant, d_platform, d_agent, d_rider, d_tax, d_customer),
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"After-sale refund ({reason})",
        country=str(row["country"]),
    )
    for entity_id, entity_type, delta in (
        (merchant_entity, "MERCHANT", d_merchant),
        ("PLATFORM", "PLATFORM", d_platform),
        (agent_entity, "AGENT", d_agent),
        (row["rider_id"], "RIDER", d_rider),
        ("TAX_AUTHORITY", "TAX", d_tax),
    ):
        if entity_id and delta:
            post_delta(
                conn, entity_id, entity_type, currency, decimals, delta,
                order_id=order_id, entry_type="REFUND", occurred_at=occurred_at,
                recorded_at=recorded_at, funds_stage=funds_stage,
            )

    conn.execute(
        "INSERT INTO refunds(refund_id, order_id, reason, currency, decimals, total_refund_minor, "
        "goods_refund_minor, delivery_refund_minor, net_refund_minor, tax_refund_minor, merchant_delta, "
        "platform_delta, agent_delta, rider_delta, tax_delta, status, refunded_at, recorded_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'APPLIED', ?, ?)",
        (
            refund_id, order_id, reason, currency, decimals, -d_customer,
            sum(requested.values()), delivery_refund, net_refund, tax_refund,
            d_merchant, d_platform, d_agent, d_rider, d_tax, occurred_at, recorded_at,
        ),
    )
    for line_id, amount in requested.items():
        conn.execute(
            "INSERT INTO refund_lines(refund_id, order_id, line_id, amount_minor) VALUES(?,?,?,?)",
            (refund_id, order_id, line_id, amount),
        )

    conn.execute(
        "UPDATE orders SET gmv_refunded_minor = COALESCE(gmv_refunded_minor,0) + ? WHERE order_id = ?",
        (net_refund, order_id),
    )
    # 佣金回冲台账（供月度超额累进阶梯清算精确对账）
    if pc_back or ac_back:
        conn.execute(
            "INSERT INTO commission_ledger(order_id, refund_id, merchant_id, agent_id, period, country, "
            "currency, decimals, basis_minor, platform_minor, agent_minor, entry_kind, occurred_at, recorded_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?, 'REFUND_REVERSAL', ?, ?)",
            (
                order_id, refund_id, merchant_entity, agent_entity, period, row["country"],
                currency, decimals, -net_refund, -pc_back, -ac_back, occurred_at, recorded_at,
            ),
        )

    return 200, {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
    }


class _DeltaView:
    __slots__ = ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount", "customer_paid")

    def __init__(self, m, p, a, r, t, c):
        self.merchant_net = m
        self.platform_net = p
        self.agent_net = a
        self.rider_net = r
        self.tax_amount = t
        self.customer_paid = c


def list_refunds(conn: sqlite3.Connection, order_id: str, query: dict, actor: str | None) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND", "order_id": order_id}
    if not permissions.can_view(conn, actor, str(row["store_id"])):
        return 403, {"ok": False, "error": "FORBIDDEN"}
    decimals = int(row["currency_decimals"])
    rows = conn.execute(
        "SELECT * FROM refunds WHERE order_id = ? ORDER BY seq ASC", (order_id,)
    ).fetchall()
    refunds = [
        {
            "refund_id": str(item["refund_id"]),
            "reason": str(item["reason"]),
            "total_refund_to_customer": fmt_minor(int(item["total_refund_minor"]), decimals),
            "status": str(item["status"]),
            "refunded_at": item["refunded_at"],
        }
        for item in rows
    ]
    total = sum(int(item["total_refund_minor"]) for item in rows)
    return 200, {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(refunds),
        "refunded_total": fmt_minor(total, decimals),
        "refunds": refunds,
    }
