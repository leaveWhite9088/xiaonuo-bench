# -*- coding: utf-8 -*-
"""订单域服务：创建（含联合券）、完单、分阶段取消、乱序暂存汇合与 explain 解释。"""
from __future__ import annotations

import json
import sqlite3

import campaigns
import contracts
import fx
import permissions
from ledger import PLATFORM_ENTITY, apply_settlement, post_delta, insert_ledger_entry
from money import AmountError, fmt_minor, parse_decimal, scale_minor, to_minor
from pricing import (
    CANCEL_STAGES,
    FAULT_PARTIES,
    LineTax,
    OrderTaxResult,
    PricingError,
    assert_conserved,
    assemble_cancellation_split,
    assemble_completion_split,
    compute_order_tax,
    delivery_fee,
    rider_earnings,
)
from rules_engine import load_rule, progressive_commission, resolve_rule
from decimal import Decimal
from timeutil import parse_iso, period_of, to_iso

SPLIT_KEYS = ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")


class _DeltaView:
    """把五方差额包装成与 SplitResult 同形的对象，便于复用总账写入。"""

    __slots__ = ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount", "customer_paid")

    def __init__(self, m: int, p: int, a: int, r: int, t: int, c: int) -> None:
        self.merchant_net = m
        self.platform_net = p
        self.agent_net = a
        self.rider_net = r
        self.tax_amount = t
        self.customer_paid = c


# --------------------------------------------------------------------------- 工具
def _tax_result_from_row(row: sqlite3.Row) -> OrderTaxResult:
    lines = json.loads(row["lines_json"] or "[]")
    result = OrderTaxResult()
    for item in lines:
        result.lines.append(LineTax(**item))
    result.net_total = int(row["net_goods_minor"])
    result.tax_total = int(row["tax_minor"])
    result.goods_gross_minor = int(row["goods_gross_minor"])
    result.gross_total = int(row["goods_gross_minor"])
    result.effective_gross_total = sum(line.effective_gross_minor for line in result.lines)
    result.tax_breakdown = {
        str(k): int(v) for k, v in (json.loads(row["tax_breakdown_json"] or "{}")).items()
    }
    return result


def _effective_gmv(conn: sqlite3.Connection, merchant_id: str | None, period: str | None, exclude_order: str | None = None) -> int:
    """商家当月**有效不含税商品成交额**（已扣减退款后的净值）。"""
    if not merchant_id or not period:
        return 0
    sql = (
        "SELECT COALESCE(SUM(MAX(gmv_net_minor - COALESCE(gmv_refunded_minor, 0), 0)), 0) AS s "
        "FROM orders WHERE merchant_id = ? AND period = ? AND status = 'COMPLETED'"
    )
    params: list = [merchant_id, period]
    if exclude_order:
        sql += " AND order_id <> ?"
        params.append(exclude_order)
    row = conn.execute(sql, params).fetchone()
    return int(row["s"])


def _policy_rule(conn: sqlite3.Connection, row: sqlite3.Row, rule: dict) -> dict:
    merged = dict(rule)
    tiers = json.loads(row["commission_tiers_json"] or "[]") if "commission_tiers_json" in row.keys() else []
    if tiers:
        merged["commission_tiers"] = tiers
    if "delay_days" in row.keys() and row["delay_days"] is not None:
        merged["settlement_delay_days"] = int(row["delay_days"])
    return merged


def _commission_base(row: sqlite3.Row, rule: dict) -> int:
    ext = rule.get("ext_config") or {}
    mode = str(ext.get("commission_base_mode") or "NET_EX_TAX").upper()
    net = int(row["net_goods_minor"])
    if mode == "GROSS_EX_TAX":
        return net + int(row["coupon_merchant_minor"] or 0)
    return net


def _splits_from_row(row: sqlite3.Row) -> dict:
    return json.loads(row["splits_json"] or "{}")


def _render_splits(decimals: int, splits: dict) -> dict[str, str]:
    return {key: fmt_minor(int(splits.get(key, 0)), decimals) for key in SPLIT_KEYS}


def _quick_gross(payload: dict, rule: dict) -> int:
    decimals = int(rule["currency_decimals"])
    total = 0
    for line in payload.get("lines") or []:
        try:
            total += to_minor(parse_decimal(line.get("unit_price"), "unit_price") * int(line.get("qty", 1)), decimals)
        except Exception:
            return 0
    return total


# --------------------------------------------------------------------------- 创建
def create_order(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    order_id = payload.get("order_id")
    country = payload.get("country")
    store_id = payload.get("store_id")
    if not order_id or not country or not store_id:
        return 400, {"ok": False, "error": "INVALID_ORDER", "detail": "order_id/country/store_id 必填"}

    existing = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": str(existing["status"])}

    ordered_at = payload.get("ordered_at") or payload.get("recorded_at")
    if not ordered_at:
        return 400, {"ok": False, "error": "ORDERED_AT_REQUIRED"}
    try:
        parse_iso(ordered_at, "ordered_at")
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}
    recorded_at = payload.get("recorded_at") or ordered_at

    store = permissions.fetch_node(conn, store_id)
    if store is None:
        return 404, {"ok": False, "error": "STORE_NOT_FOUND", "store_id": store_id}
    status = permissions.store_status_at(conn, store_id, ordered_at)
    if status != "ACTIVE":
        return 409, {"ok": False, "error": "STORE_NOT_OPEN", "store_id": store_id, "status": status}

    rule = resolve_rule(conn, country, ordered_at)
    if rule is None:
        return 404, {"ok": False, "error": "RULE_NOT_FOUND", "country": country, "at": ordered_at}

    delivery = payload.get("delivery_pricing") or {}
    if not isinstance(delivery, dict):
        return 400, {"ok": False, "error": "INVALID_DELIVERY_PRICING"}
    try:
        for field in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge",
                      "weather_surcharge", "night_surcharge"):
            if field in delivery and parse_decimal(delivery[field], field) < 0:
                return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": f"{field} 不能为负"}
        if payload.get("customer_paid") is not None and parse_decimal(payload["customer_paid"], "customer_paid") < 0:
            return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": "customer_paid 不能为负"}
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}

    chain = permissions.lineage(conn, store_id, ordered_at)
    merchant_id = chain[1] if len(chain) >= 3 else None
    agent_id = chain[2] if len(chain) >= 4 else None

    policy = contracts.effective_policy(conn, store_id, merchant_id, rule, ordered_at)

    try:
        coupons = campaigns.resolve_coupons(
            conn, payload.get("coupons") or [], ordered_at, _quick_gross(payload, rule)
        )
    except campaigns.CampaignError as exc:
        return 409, {"ok": False, "error": "COUPON_UNUSABLE", "detail": str(exc)}

    try:
        tax, allocation = compute_order_tax(payload, rule, coupons)
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}
    except PricingError as exc:
        return 400, {"ok": False, "error": "INVALID_ORDER", "detail": str(exc)}

    # 硬预算上限：平台+代理出资计入预算消耗，不足直接 409（原子条件更新，绝无扣穿）
    try:
        for idx, coupon in enumerate(coupons):
            if allocation.applied[idx] if idx < len(allocation.applied) else False:
                campaigns.consume_budget(
                    conn, coupon.get("campaign_id"), int(coupon["_platform_minor"]) + int(coupon["_agent_minor"])
                )
    except campaigns.BudgetExhausted as exc:
        return 409, {"ok": False, "error": "CAMPAIGN_BUDGET_EXHAUSTED", "detail": str(exc)}

    order_currency = payload.get("order_currency") or rule["settlement_currency"]
    fx_input = payload.get("fx_rate")
    try:
        if fx_input is not None:
            fx_rate_used = format(parse_decimal(fx_input, "fx_rate"), "f")
        elif str(order_currency) != str(rule["settlement_currency"]):
            # 跨境订单：锁定不晚于下单日的最新已记录中间牌价
            rate = fx.resolve_rate(conn, order_currency, rule["settlement_currency"], str(ordered_at)[:10])
            if rate is None:
                return 409, {"ok": False, "error": "FX_RATE_NOT_FOUND",
                             "base": order_currency, "quote": rule["settlement_currency"]}
            fx_rate_used = format(rate, "f")
        else:
            fx_rate_used = "1.0000"
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}

    rider = permissions.rider_profile_at(conn, payload.get("rider_id"), ordered_at)
    rider_id = payload.get("rider_id")
    decimals = int(rule["currency_decimals"])

    conn.execute(
        "INSERT INTO orders(order_id, country, store_id, rider_id, order_currency, channel, status, "
        "create_event_id, payload_json, delivery_json, lines_json, rule_id, settlement_currency, "
        "currency_decimals, tax_mode, merchant_id, agent_id, rider_tier, net_goods_minor, tax_minor, "
        "goods_gross_minor, tax_breakdown_json, ordered_at, recorded_at, funds_stage, period, "
        "commission_tiers_json, delay_days, coupon_discount_minor, coupon_merchant_minor, "
        "coupon_subsidy_minor, gmv_refunded_minor, commission_base_minor, fx_rate_used) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            order_id, country, store_id, rider_id,
            order_currency,
            payload.get("channel"), "CREATED", payload.get("event_id"),
            json.dumps(payload, ensure_ascii=False),
            json.dumps(delivery, ensure_ascii=False),
            json.dumps([line.__dict__ for line in tax.lines], ensure_ascii=False),
            rule["rule_id"], rule["settlement_currency"], decimals, rule["tax_mode"],
            merchant_id, agent_id, rider["tier"],
            tax.net_total, tax.tax_total, tax.gross_total,
            json.dumps(tax.tax_breakdown, ensure_ascii=False),
            ordered_at, recorded_at, "CREATED", period_of(parse_iso(ordered_at)),
            json.dumps(policy["commission_tiers"], ensure_ascii=False),
            int(policy["settlement_delay_days"]),
            allocation.total_discount, allocation.merchant_borne,
            allocation.platform_subsidy + allocation.agent_subsidy,
            0, 0, fx_rate_used,
        ),
    )
    conn.executemany(
        "INSERT INTO order_lines(order_id, line_no, line_id, sku, category, unit_price, qty, tax_rate, "
        "gross_minor, net_minor, tax_minor) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        [
            (order_id, line.line_no, line.line_id, line.sku, line.category, line.unit_price, line.qty,
             line.tax_rate, line.gross_minor, line.net_minor, line.tax_minor)
            for line in tax.lines
        ],
    )
    for coupon in coupons:
        conn.execute(
            "INSERT INTO order_coupons(order_id, coupon_id, campaign_id, discount_minor, platform_minor, "
            "agent_minor, merchant_minor) VALUES(?,?,?,?,?,?,?)",
            (
                order_id, coupon.get("coupon_id"), coupon.get("campaign_id"),
                int(coupon["_discount_minor"]), int(coupon["_platform_minor"]),
                int(coupon["_agent_minor"]), int(coupon["_merchant_minor"]),
            ),
        )
    campaigns.mark_coupons_used(conn, coupons, order_id)

    response_status = "CREATED"
    for event_type in ("complete", "cancel"):
        pending = conn.execute(
            "SELECT payload_json FROM pending_events WHERE order_id = ? AND event_type = ?",
            (order_id, event_type),
        ).fetchone()
        if pending is None:
            continue
        stashed = json.loads(pending["payload_json"])
        if event_type == "complete":
            _do_complete(conn, order_id, stashed)
        else:
            _do_cancel(conn, order_id, stashed)
        current = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        response_status = str(current["status"])
        conn.execute("DELETE FROM pending_events WHERE order_id = ? AND event_type = ?", (order_id, event_type))

    return 200, {"ok": True, "order_id": order_id, "duplicate": False, "status": response_status}


# --------------------------------------------------------------------------- 完单
def complete_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        _stash_pending(conn, order_id, "complete", payload)
        return 200, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
    return _do_complete(conn, order_id, payload)


def _stash_pending(conn: sqlite3.Connection, order_id: str, event_type: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO pending_events(order_id, event_type, payload_json, event_id, received_at) "
        "VALUES(?,?,?,?,?) ON CONFLICT(order_id, event_type) DO UPDATE SET "
        "payload_json = excluded.payload_json, event_id = excluded.event_id, received_at = excluded.received_at",
        (
            order_id, event_type, json.dumps(payload, ensure_ascii=False), payload.get("event_id"),
            payload.get("recorded_at") or payload.get("received_at") or "1970-01-01T00:00:00Z",
        ),
    )


def _do_complete(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        _stash_pending(conn, order_id, "complete", payload)
        return 200, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
    if str(row["status"]) == "CANCELLED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED", "order_id": order_id}
    if str(row["status"]) == "COMPLETED":
        decimals = int(row["currency_decimals"])
        return 200, {
            "ok": True, "order_id": order_id, "duplicate": True, "status": "COMPLETED",
            "settlement_currency": row["settlement_currency"],
            "splits": _render_splits(decimals, _splits_from_row(row)),
        }

    rule = load_rule(conn, str(row["rule_id"]))
    if rule is None:
        return 500, {"ok": False, "error": "RULE_MISSING", "order_id": order_id}
    decimals = int(row["currency_decimals"])
    policy_rule = _policy_rule(conn, row, rule)
    tax = _tax_result_from_row(row)
    delivery = json.loads(row["delivery_json"] or "{}")
    rider_id = payload.get("rider_id") or row["rider_id"]
    rider = permissions.rider_profile_at(conn, rider_id, row["ordered_at"])
    tier = rider["tier"] or str(row["rider_tier"] or "STANDARD")
    period = str(row["period"] or period_of(parse_iso(str(row["ordered_at"]))))
    prior = _effective_gmv(conn, row["merchant_id"], period, exclude_order=order_id)
    base = _commission_base(row, rule)

    try:
        rider_total = rider_earnings(delivery, tier, rule, decimals)
        pc, ac = progressive_commission(policy_rule, prior, base, decimals)
        allocation_dummy = _allocation_from_row(conn, row, tax)
        splits = assemble_completion_split(
            tax=tax,
            allocation=allocation_dummy,
            fee=delivery_fee(delivery, decimals),
            rider=rider_total,
            platform_commission=pc,
            agent_commission=ac,
            customer_paid_input=(json.loads(row["payload_json"]).get("customer_paid") if row["payload_json"] else None),
            decimals=decimals,
        )
    except (AmountError, PricingError) as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}

    assert_conserved(splits)
    occurred_at = payload.get("completed_at") or payload.get("recorded_at") or row["ordered_at"]
    recorded_at = payload.get("recorded_at") or occurred_at

    entry_seq = apply_settlement(
        conn,
        order_id=order_id,
        country=str(row["country"]),
        currency=str(row["settlement_currency"]),
        decimals=decimals,
        delay_days=int(policy_rule["settlement_delay_days"]),
        splits=splits,
        merchant_id=row["merchant_id"],
        agent_id=row["agent_id"],
        rider_id=rider_id,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        entry_type="SETTLEMENT",
        period=period,
        explanation="Order completion settlement",
    )
    _record_commission(conn, order_id, None, row, period, base, pc, ac, "SETTLEMENT", occurred_at, recorded_at)
    conn.execute(
        "UPDATE orders SET status='COMPLETED', splits_json=?, customer_paid_minor=?, settlement_at=?, "
        "funds_stage='PENDING', gmv_net_minor=?, commission_base_minor=?, completed_at=?, rider_tier=?, "
        "rider_earnings_minor=? WHERE order_id=?",
        (json.dumps(splits.as_dict(), ensure_ascii=False), splits.customer_paid, occurred_at,
         int(row["net_goods_minor"]), base, occurred_at, tier, rider_total, order_id),
    )

    # 乱序先到的退款在完单落账后依序回冲
    import refunds as refunds_module

    refunds_module.apply_pending_refunds(conn, order_id)

    return 200, {
        "ok": True, "order_id": order_id, "duplicate": False, "status": "COMPLETED",
        "settlement_currency": row["settlement_currency"],
        "splits": _render_splits(decimals, splits.as_dict()),
    }


def _allocation_from_row(conn: sqlite3.Connection, row: sqlite3.Row, tax: OrderTaxResult):
    """从落库的券明细复原三方出资分摊，供完单分账扣减平台/代理补贴。"""
    from pricing import CouponAllocation

    platform_subsidy = 0
    agent_subsidy = 0
    for coupon in conn.execute(
        "SELECT platform_minor, agent_minor FROM order_coupons WHERE order_id = ?", (row["order_id"],)
    ).fetchall():
        platform_subsidy += int(coupon["platform_minor"])
        agent_subsidy += int(coupon["agent_minor"])
    return CouponAllocation(
        line_coupon=[line.coupon_minor for line in tax.lines],
        line_merchant=[line.merchant_discount_minor for line in tax.lines],
        total_discount=int(row["coupon_discount_minor"] or 0),
        platform_subsidy=platform_subsidy,
        agent_subsidy=agent_subsidy,
        merchant_borne=int(row["coupon_merchant_minor"] or 0),
    )


def _record_commission(conn, order_id, refund_id, row, period, basis, pc, ac, kind, occurred_at, recorded_at):
    conn.execute(
        "INSERT INTO commission_ledger(order_id, refund_id, merchant_id, agent_id, period, country, currency, "
        "decimals, basis_minor, platform_minor, agent_minor, entry_kind, occurred_at, recorded_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            order_id, refund_id, row["merchant_id"], row["agent_id"], period, row["country"],
            row["settlement_currency"], int(row["currency_decimals"]), int(basis), int(pc), int(ac),
            kind, occurred_at, recorded_at,
        ),
    )


# --------------------------------------------------------------------------- 取消
def cancel_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        _stash_pending(conn, order_id, "cancel", payload)
        return 202, {"ok": True, "order_id": order_id, "status": "PENDING_CREATE"}
    return _do_cancel(conn, order_id, payload)


def _do_cancel(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        _stash_pending(conn, order_id, "cancel", payload)
        return 202, {"ok": True, "order_id": order_id, "status": "PENDING_CREATE"}
    if str(row["status"]) == "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED", "order_id": order_id}
    if str(row["status"]) == "CANCELLED":
        decimals = int(row["currency_decimals"])
        return 200, {
            "ok": True, "order_id": order_id, "duplicate": True, "status": "CANCELLED",
            "splits": _render_splits(decimals, _splits_from_row(row)),
        }

    stage = payload.get("stage")
    fault_party = payload.get("fault_party")
    if stage not in CANCEL_STAGES:
        return 400, {"ok": False, "error": "INVALID_STAGE", "stage": stage}
    if fault_party not in FAULT_PARTIES:
        return 400, {"ok": False, "error": "INVALID_FAULT_PARTY", "fault_party": fault_party}

    rule = load_rule(conn, str(row["rule_id"]))
    if rule is None:
        return 500, {"ok": False, "error": "RULE_MISSING", "order_id": order_id}
    decimals = int(row["currency_decimals"])
    policy_rule = _policy_rule(conn, row, rule)
    tax = _tax_result_from_row(row)
    delivery = json.loads(row["delivery_json"] or "{}")
    period = str(row["period"] or period_of(parse_iso(str(row["ordered_at"]))))
    prior = _effective_gmv(conn, row["merchant_id"], period)
    ratio = Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")
    withheld_net = scale_minor(Decimal(tax.net_total), ratio)

    try:
        rider_total = rider_earnings(delivery, str(row["rider_tier"] or "STANDARD"), rule, decimals)
        pc_w, ac_w = progressive_commission(policy_rule, prior, withheld_net, decimals)
        splits = assemble_cancellation_split(
            tax=tax, delivery=delivery, rider_tier=str(row["rider_tier"] or "STANDARD"), rule=rule,
            stage=stage, fault_party=fault_party, rider_total=rider_total,
            withheld_platform_commission=pc_w, withheld_agent_commission=ac_w, decimals=decimals,
        )
    except (AmountError, PricingError) as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}

    assert_conserved(splits)
    occurred_at = payload.get("cancelled_at") or payload.get("recorded_at") or row["ordered_at"]
    recorded_at = payload.get("recorded_at") or occurred_at

    apply_settlement(
        conn,
        order_id=order_id,
        country=str(row["country"]),
        currency=str(row["settlement_currency"]),
        decimals=decimals,
        delay_days=int(policy_rule["settlement_delay_days"]),
        splits=splits,
        merchant_id=row["merchant_id"],
        agent_id=row["agent_id"],
        rider_id=row["rider_id"],
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        entry_type="CANCELLATION",
        period=period,
        explanation=f"Order cancellation ({stage}/{fault_party})",
    )
    funds_stage = "PENDING" if splits.customer_paid != 0 else "RELEASED"
    conn.execute(
        "UPDATE orders SET status='CANCELLED', splits_json=?, customer_paid_minor=?, settlement_at=?, "
        "funds_stage=?, cancelled_at=?, cancel_stage=?, cancel_fault=? WHERE order_id=?",
        (json.dumps(splits.as_dict(), ensure_ascii=False), splits.customer_paid, occurred_at,
         funds_stage, occurred_at, stage, fault_party, order_id),
    )

    # 无责取消（备餐前 / 平台责任）：券退回可用状态并退还活动预算
    if stage == "BEFORE_ACCEPT" or fault_party == "PLATFORM":
        _release_order_coupons(conn, order_id)

    return 200, {
        "ok": True, "order_id": order_id, "duplicate": False, "status": "CANCELLED",
        "splits": _render_splits(decimals, splits.as_dict()),
    }


def _release_order_coupons(conn: sqlite3.Connection, order_id: str) -> None:
    rows = conn.execute(
        "SELECT coupon_id, campaign_id, platform_minor, agent_minor FROM order_coupons WHERE order_id = ?",
        (order_id,),
    ).fetchall()
    for row in rows:
        campaigns.refund_budget(
            conn, row["campaign_id"], int(row["platform_minor"]) + int(row["agent_minor"])
        )
    campaigns.release_coupons(conn, order_id)


# --------------------------------------------------------------------------- 解释
def explain_order(conn: sqlite3.Connection, order_id: str, actor: str | None, as_of: str | None) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND", "order_id": order_id}
    if not permissions.can_view(conn, actor, str(row["store_id"])):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = int(row["currency_decimals"])
    store_id = str(row["store_id"])
    chain_now = permissions.lineage(conn, store_id)
    current_merchant = chain_now[1] if len(chain_now) >= 3 else None
    current_agent = chain_now[2] if len(chain_now) >= 4 else None

    entries = conn.execute(
        "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY seq ASC", (order_id,)
    ).fetchall()
    ledger = [
        {
            "entry_id": f"LE_{int(entry['seq']):04d}",
            "order_id": str(entry["order_id"]),
            "entry_type": str(entry["entry_type"]),
            "period": entry["period"],
            "currency": entry["currency"],
            "merchant_id": entry["merchant_id"],
            "agent_id": entry["agent_id"],
            "rider_id": entry["rider_id"],
            "merchant_delta": fmt_minor(int(entry["merchant_delta"]), decimals),
            "platform_delta": fmt_minor(int(entry["platform_delta"]), decimals),
            "agent_delta": fmt_minor(int(entry["agent_delta"]), decimals),
            "rider_delta": fmt_minor(int(entry["rider_delta"]), decimals),
            "tax_delta": fmt_minor(int(entry["tax_delta"]), decimals),
            "customer_cash_delta": fmt_minor(int(entry["customer_cash_delta"]), decimals),
            "occurred_at": entry["occurred_at"],
            "recorded_at": entry["recorded_at"],
            "explanation": entry["explanation"],
        }
        for entry in entries
    ]

    tax_breakdown_raw = json.loads(row["tax_breakdown_json"] or "{}")
    splits_raw = _splits_from_row(row)
    status = str(row["status"])
    funds_stage = str(row["funds_stage"])
    if status == "CREATED":
        funds_stage = "CREATED"

    return 200, {
        "ok": True,
        "order_id": order_id,
        "status": status,
        "funds_stage": funds_stage,
        "as_of": as_of,
        "settlement_currency": row["settlement_currency"],
        "fx_rate_used": (row["fx_rate_used"] if "fx_rate_used" in row.keys() else None) or "1.0000",
        "rule_id_used": row["rule_id"],
        "attribution": {
            "store_id": store_id,
            "merchant_id_at_occurrence": row["merchant_id"],
            "agent_id_at_occurrence": row["agent_id"],
            "current_merchant_id": current_merchant,
            "current_agent_id": current_agent,
        },
        "tax_breakdown": {key: fmt_minor(int(value), decimals) for key, value in tax_breakdown_raw.items()},
        "net_splits": (
            _render_splits(decimals, splits_raw)
            if splits_raw
            else {k: fmt_minor(0, decimals) for k in SPLIT_KEYS}
        ),
        "ledger_entries": ledger,
    }


# --------------------------------------------------------------------------- 骑手补贴调整
def adjust_delivery(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    """已完单追加恶劣天气/夜间/改派补贴：平台与代理按比例共担，五方变动和为 0。"""
    adjustment_id = payload.get("adjustment_id")
    if not adjustment_id:
        return 400, {"ok": False, "error": "ADJUSTMENT_ID_REQUIRED"}
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND", "order_id": order_id}
    if str(row["status"]) != "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED", "order_id": order_id}
    dup = conn.execute(
        "SELECT * FROM delivery_adjustments WHERE adjustment_id = ?", (adjustment_id,)
    ).fetchone()
    if dup is not None:
        return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id, "duplicate": True}

    decimals = int(row["currency_decimals"])
    try:
        extra = to_minor(parse_decimal(payload.get("extra_rider_payout", "0"), "extra_rider_payout"), decimals)
        p_ratio = parse_decimal(payload.get("platform_share_ratio", "0"), "platform_share_ratio")
        a_ratio = parse_decimal(payload.get("agent_share_ratio", "0"), "agent_share_ratio")
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}
    if extra < 0:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": "extra_rider_payout 不能为负"}
    if p_ratio < 0 or a_ratio < 0 or (p_ratio + a_ratio) != 1:
        return 400, {"ok": False, "error": "INVALID_SHARE", "detail": "平台与代理共担比例之和必须为 1"}

    platform_share = int((Decimal(extra) * p_ratio).to_integral_value(rounding="ROUND_HALF_UP"))
    agent_share = extra - platform_share
    occurred_at = payload.get("occurred_at") or payload.get("recorded_at") or row["ordered_at"]
    recorded_at = payload.get("recorded_at") or occurred_at
    currency = str(row["settlement_currency"])

    delta = _DeltaView(0, -platform_share, -agent_share, extra, 0, 0)
    insert_ledger_entry(
        conn,
        order_id=order_id,
        entry_type="DELIVERY_ADJUSTMENT",
        period=str(row["period"]),
        currency=currency,
        merchant_id=row["merchant_id"],
        agent_id=row["agent_id"],
        rider_id=row["rider_id"],
        splits=delta,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Rider payout adjustment: {payload.get('reason') or ''}".strip(),
    )
    if row["rider_id"] and extra:
        post_delta(conn, row["rider_id"], "RIDER", currency, decimals, extra, order_id=order_id,
                   entry_type="DELIVERY_ADJUSTMENT", occurred_at=occurred_at, recorded_at=recorded_at,
                   funds_stage=str(row["funds_stage"]))
    if platform_share:
        post_delta(conn, "PLATFORM", "PLATFORM", currency, decimals, -platform_share, order_id=order_id,
                   entry_type="DELIVERY_ADJUSTMENT", occurred_at=occurred_at, recorded_at=recorded_at,
                   funds_stage="RELEASED")
    if agent_share and row["agent_id"]:
        post_delta(conn, row["agent_id"], "AGENT", currency, decimals, -agent_share, order_id=order_id,
                   entry_type="DELIVERY_ADJUSTMENT", occurred_at=occurred_at, recorded_at=recorded_at,
                   funds_stage="RELEASED")

    conn.execute(
        "INSERT INTO delivery_adjustments(adjustment_id, order_id, currency, decimals, extra_minor, "
        "platform_minor, agent_minor, reason, occurred_at, recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (adjustment_id, order_id, currency, decimals, extra, platform_share, agent_share,
         payload.get("reason"), occurred_at, recorded_at),
    )
    return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}
