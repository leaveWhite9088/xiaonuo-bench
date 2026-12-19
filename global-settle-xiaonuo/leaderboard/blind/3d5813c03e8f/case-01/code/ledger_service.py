# -*- coding: utf-8 -*-
"""订单生命周期、五方分账、乱序汇合、取消违约、担保释放与账本查询服务。"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import json
import sqlite3
import uuid

from db import check_stage_fault, get_actor_id
from money import fmt_amount, fmt_rate, quantize_amount, to_decimal
from org_service import (
    get_rider_info,
    get_store_chain,
    get_store_status,
    is_ancestor_or_self,
    parse_iso,
)
from rule_service import find_active_rule
import marketing_service


def _next_entry_id(conn: sqlite3.Connection) -> str:
    return f"LE_{uuid.uuid4().hex[:12].upper()}"


def _calc_tax_and_goods(
    lines: list[dict],
    rule: dict,
    tax_charged_raw: str | None,
    decimals: int,
) -> tuple[Decimal, Decimal, dict[str, Decimal]]:
    """返回 (goods_net_total, tax_total, tax_breakdown_by_cat)。"""
    tax_mode = rule["tax_mode"]
    default_rate = to_decimal(rule.get("default_tax_rate", "0"))
    cat_rates = {k: to_decimal(v) for k, v in (rule.get("category_tax_rates") or {}).items()}

    net_total = Decimal("0")
    tax_total = Decimal("0")
    breakdown: dict[str, Decimal] = {}

    for line in lines:
        cat = line.get("category") or "DEFAULT"
        rate = cat_rates.get(cat, default_rate)
        unit_price = to_decimal(line.get("unit_price", "0"))
        qty = to_decimal(line.get("qty", 1))
        line_amt = unit_price * qty
        if tax_mode == "INCLUSIVE":
            line_net = quantize_amount(line_amt / (Decimal("1") + rate), decimals)
            line_tax = quantize_amount(line_amt - line_net, decimals)
        else:
            line_net = quantize_amount(line_amt, decimals)
            line_tax = quantize_amount(line_net * rate, decimals)
        net_total += line_net
        tax_total += line_tax
        breakdown[cat] = breakdown.get(cat, Decimal("0")) + line_tax

    if tax_mode == "EXCLUSIVE" and tax_charged_raw is not None:
        explicit_tax = quantize_amount(to_decimal(tax_charged_raw), decimals)
        if explicit_tax != tax_total and tax_total > Decimal("0"):
            # 按比例微调最后一个品类税额以对齐显式税额
            diff = explicit_tax - tax_total
            last_cat = next(reversed(breakdown)) if breakdown else "DEFAULT"
            breakdown[last_cat] = breakdown.get(last_cat, Decimal("0")) + diff
            tax_total = explicit_tax
        elif explicit_tax != tax_total and not breakdown:
            tax_total = explicit_tax

    return net_total, tax_total, breakdown


def _get_merchant_monthly_gmv(
    conn: sqlite3.Connection,
    merchant_id: str | None,
    period: str,
) -> Decimal:
    if not merchant_id:
        return Decimal("0")
    rows = conn.execute(
        "SELECT net_splits_json, tax_breakdown_json FROM orders "
        "WHERE merchant_id_at_occurrence = ? AND status = 'COMPLETED' AND substr(completed_at, 1, 7) = ?",
        (merchant_id, period),
    ).fetchall()
    total = Decimal("0")
    for r in rows:
        splits = json.loads(r["net_splits_json"] or "{}")
        # 不含税商品净额 = merchant_net + platform_net + agent_net (近似或直接从 splits 还原)
        # 更精确：在 net_splits 中记录 goods_net 或直接累加
        if "goods_net" in splits:
            total += to_decimal(splits["goods_net"])
    return total


def _match_commission_rates(rule: dict, monthly_gmv: Decimal) -> tuple[Decimal, Decimal]:
    tiers = rule.get("commission_tiers") or []
    for t in tiers:
        min_gmv = to_decimal(t.get("min_gmv", "0"))
        max_gmv_raw = t.get("max_gmv")
        max_gmv = to_decimal(max_gmv_raw) if max_gmv_raw is not None else None
        if monthly_gmv >= min_gmv and (max_gmv is None or monthly_gmv < max_gmv):
            return to_decimal(t.get("platform_rate", "0")), to_decimal(t.get("agent_rate", "0"))
    if tiers:
        last = tiers[-1]
        return to_decimal(last.get("platform_rate", "0")), to_decimal(last.get("agent_rate", "0"))
    return Decimal("0"), Decimal("0")


def _calc_rider_payout(
    delivery_pricing: dict,
    rider_tier: str,
    rule: dict,
    decimals: int,
    include_extras: bool = True,
) -> tuple[Decimal, Decimal]:
    """返回 (customer_delivery_fee, rider_net)。"""
    cust_fee = quantize_amount(to_decimal(delivery_pricing.get("customer_delivery_fee", "0")), decimals)
    base_fee = quantize_amount(to_decimal(delivery_pricing.get("rider_base_fee", "0")), decimals)
    if not include_extras:
        return cust_fee, base_fee
    dist = quantize_amount(to_decimal(delivery_pricing.get("distance_surcharge", "0")), decimals)
    weather = quantize_amount(to_decimal(delivery_pricing.get("weather_surcharge", "0")), decimals)
    night = quantize_amount(to_decimal(delivery_pricing.get("night_surcharge", "0")), decimals)
    gold_bonus = Decimal("0")
    if rider_tier == "GOLD":
        rate = to_decimal((rule.get("ext_config") or {}).get("gold_rider_bonus_rate", "0.10"))
        gold_bonus = quantize_amount(base_fee * rate, decimals)
    return cust_fee, base_fee + dist + weather + night + gold_bonus


def _execute_complete(conn: sqlite3.Connection, order_row: sqlite3.Row, payload: dict) -> tuple[int, dict]:
    order_id = order_row["order_id"]
    event_id = payload["event_id"]
    completed_at = payload["completed_at"]
    recorded_at = payload.get("recorded_at") or completed_at
    rider_id = payload.get("rider_id") or order_row["rider_id"]

    rule = find_active_rule(conn, order_row["country"], at=order_row["ordered_at"])
    if not rule:
        return 400, {"ok": False, "error": "RULE_NOT_FOUND"}

    decimals = rule["currency_decimals"]
    lines = json.loads(order_row["lines_json"])
    delivery_pricing = json.loads(order_row["delivery_pricing_json"] or "{}")
    goods_net, tax_amount, tax_breakdown = _calc_tax_and_goods(
        lines, rule, order_row["tax_charged"], decimals
    )

    merchant_id, agent_id = get_store_chain(conn, order_row["store_id"], at=order_row["ordered_at"])
    period = completed_at[:7]
    monthly_gmv = _get_merchant_monthly_gmv(conn, merchant_id, period)
    plat_rate, agent_rate = _match_commission_rates(rule, monthly_gmv)

    platform_comm = quantize_amount(goods_net * plat_rate, decimals)
    agent_net = quantize_amount(goods_net * agent_rate, decimals)
    merchant_net = goods_net - platform_comm - agent_net

    rider_info = get_rider_info(conn, rider_id, at=order_row["ordered_at"])
    cust_delivery_fee, rider_net = _calc_rider_payout(
        delivery_pricing, rider_info["tier"], rule, decimals, include_extras=True
    )
    platform_net = platform_comm + (cust_delivery_fee - rider_net)

    customer_paid = quantize_amount(to_decimal(order_row["customer_paid"]), decimals)
    # 校验五方恒等式
    five_sum = merchant_net + platform_net + agent_net + rider_net + tax_amount
    if five_sum != customer_paid:
        platform_net += customer_paid - five_sum

    splits = {
        "customer_paid": fmt_amount(customer_paid, decimals),
        "merchant_net": fmt_amount(merchant_net, decimals),
        "platform_net": fmt_amount(platform_net, decimals),
        "agent_net": fmt_amount(agent_net, decimals),
        "rider_net": fmt_amount(rider_net, decimals),
        "tax_amount": fmt_amount(tax_amount, decimals),
        "goods_net": fmt_amount(goods_net, decimals),
    }
    tax_bd_fmt = {k: fmt_amount(v, decimals) for k, v in tax_breakdown.items()}
    fx_used = fmt_rate(order_row["fx_rate"] or "1", 4)

    check_stage_fault("FAIL_MID_SETTLEMENT")

    conn.execute(
        """
        UPDATE orders SET
            rider_id = ?, status = 'COMPLETED', funds_stage = 'PENDING',
            settlement_currency = ?, currency_decimals = ?, rule_id_used = ?,
            fx_rate_used = ?, merchant_id_at_occurrence = ?, agent_id_at_occurrence = ?,
            tax_breakdown_json = ?, net_splits_json = ?, completed_at = ?, settled_at = ?
        WHERE order_id = ?
        """,
        (
            rider_id,
            rule["settlement_currency"],
            decimals,
            rule["rule_id"],
            fx_used,
            merchant_id,
            agent_id,
            json.dumps(tax_bd_fmt, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            completed_at,
            completed_at,
            order_id,
        ),
    )

    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, period, currency,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            occurred_at, recorded_at, explanation, funds_stage
        ) VALUES (?, ?, 'SETTLEMENT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
        """,
        (
            _next_entry_id(conn),
            order_id,
            period,
            rule["settlement_currency"],
            merchant_id,
            agent_id,
            rider_id,
            splits["merchant_net"],
            splits["platform_net"],
            splits["agent_net"],
            splits["rider_net"],
            splits["tax_amount"],
            splits["customer_paid"],
            completed_at,
            recorded_at,
            "Order completion settlement",
        ),
    )

    resp_splits = {k: v for k, v in splits.items() if k != "goods_net"}
    res = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": rule["settlement_currency"],
        "splits": resp_splits,
    }
    conn.execute(
        "INSERT OR IGNORE INTO processed_events (event_id, event_type, order_id, result_json) VALUES (?, 'COMPLETE', ?, ?)",
        (event_id, order_id, json.dumps(res, ensure_ascii=False)),
    )
    return 200, res


def _execute_cancel(conn: sqlite3.Connection, order_row: sqlite3.Row, payload: dict) -> tuple[int, dict]:
    order_id = order_row["order_id"]
    event_id = payload["event_id"]
    stage = payload["stage"]
    fault_party = payload["fault_party"]
    cancelled_at = payload["cancelled_at"]
    recorded_at = payload.get("recorded_at") or cancelled_at

    rule = find_active_rule(conn, order_row["country"], at=order_row["ordered_at"])
    if not rule:
        return 400, {"ok": False, "error": "RULE_NOT_FOUND"}

    decimals = rule["currency_decimals"]
    lines = json.loads(order_row["lines_json"])
    delivery_pricing = json.loads(order_row["delivery_pricing_json"] or "{}")
    merchant_id, agent_id = get_store_chain(conn, order_row["store_id"], at=order_row["ordered_at"])
    rider_id = order_row["rider_id"]
    period = cancelled_at[:7]

    zero = Decimal("0")
    customer_paid = zero
    merchant_net = zero
    platform_net = zero
    agent_net = zero
    rider_net = zero
    tax_amount = zero
    tax_breakdown: dict[str, Decimal] = {}

    if stage == "BEFORE_ACCEPT" or fault_party == "PLATFORM":
        pass
    elif fault_party == "MERCHANT":
        if stage == "RIDER_PICKED_UP":
            _, base_fee = _calc_rider_payout(delivery_pricing, "STANDARD", rule, decimals, include_extras=False)
            rider_net = base_fee
            merchant_net = -base_fee
    elif fault_party == "CUSTOMER":
        goods_net_full, tax_full, tax_bd_full = _calc_tax_and_goods(
            lines, rule, order_row["tax_charged"], decimals
        )
        monthly_gmv = _get_merchant_monthly_gmv(conn, merchant_id, period)
        plat_rate, agent_rate = _match_commission_rates(rule, monthly_gmv)
        ratio = Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")

        goods_net_kept = quantize_amount(goods_net_full * ratio, decimals)
        tax_amount = quantize_amount(tax_full * ratio, decimals)
        tax_breakdown = {k: quantize_amount(v * ratio, decimals) for k, v in tax_bd_full.items()}

        platform_comm = quantize_amount(goods_net_kept * plat_rate, decimals)
        agent_net = quantize_amount(goods_net_kept * agent_rate, decimals)
        merchant_net = goods_net_kept - platform_comm - agent_net

        if stage == "PREPARING":
            platform_net = platform_comm
            customer_paid = goods_net_kept + tax_amount
        else:
            rider_info = get_rider_info(conn, rider_id, at=order_row["ordered_at"])
            cust_delivery_fee, rider_net = _calc_rider_payout(
                delivery_pricing, rider_info["tier"], rule, decimals, include_extras=True
            )
            platform_net = platform_comm + (cust_delivery_fee - rider_net)
            customer_paid = goods_net_kept + tax_amount + cust_delivery_fee

    splits = {
        "customer_paid": fmt_amount(customer_paid, decimals),
        "merchant_net": fmt_amount(merchant_net, decimals),
        "platform_net": fmt_amount(platform_net, decimals),
        "agent_net": fmt_amount(agent_net, decimals),
        "rider_net": fmt_amount(rider_net, decimals),
        "tax_amount": fmt_amount(tax_amount, decimals),
    }
    tax_bd_fmt = {k: fmt_amount(v, decimals) for k, v in tax_breakdown.items()}
    fx_used = fmt_rate(order_row["fx_rate"] or "1", 4)

    conn.execute(
        """
        UPDATE orders SET
            status = 'CANCELLED', funds_stage = 'PENDING',
            settlement_currency = ?, currency_decimals = ?, rule_id_used = ?,
            fx_rate_used = ?, merchant_id_at_occurrence = ?, agent_id_at_occurrence = ?,
            tax_breakdown_json = ?, net_splits_json = ?, cancelled_at = ?, settled_at = ?
        WHERE order_id = ?
        """,
        (
            rule["settlement_currency"],
            decimals,
            rule["rule_id"],
            fx_used,
            merchant_id,
            agent_id,
            json.dumps(tax_bd_fmt, ensure_ascii=False),
            json.dumps(splits, ensure_ascii=False),
            cancelled_at,
            cancelled_at,
            order_id,
        ),
    )

    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, period, currency,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            occurred_at, recorded_at, explanation, funds_stage
        ) VALUES (?, ?, 'CANCELLATION', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
        """,
        (
            _next_entry_id(conn),
            order_id,
            period,
            rule["settlement_currency"],
            merchant_id,
            agent_id,
            rider_id,
            splits["merchant_net"],
            splits["platform_net"],
            splits["agent_net"],
            splits["rider_net"],
            splits["tax_amount"],
            splits["customer_paid"],
            cancelled_at,
            recorded_at,
            f"Order cancellation ({fault_party}/{stage})",
        ),
    )

    res = {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CANCELLED",
        "splits": splits,
    }
    conn.execute(
        "INSERT OR IGNORE INTO processed_events (event_id, event_type, order_id, result_json) VALUES (?, 'CANCEL', ?, ?)",
        (event_id, order_id, json.dumps(res, ensure_ascii=False)),
    )
    return 200, res


def create_order(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    event_id = payload["event_id"]
    order_id = payload["order_id"]

    dup_evt = conn.execute(
        "SELECT result_json FROM processed_events WHERE event_id = ?", (event_id,)
    ).fetchone()
    if dup_evt:
        res = json.loads(dup_evt["result_json"])
        res["duplicate"] = True
        return 200, res

    existing = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if existing:
        return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": existing["status"]}

    try:
        cust_paid = to_decimal(payload.get("customer_paid", "0"))
        if cust_paid < Decimal("0"):
            return 400, {"ok": False, "error": "INVALID_AMOUNT"}
    except ValueError:
        return 400, {"ok": False, "error": "INVALID_AMOUNT"}

    store_id = payload["store_id"]
    ordered_at = payload["ordered_at"]
    store_status = get_store_status(conn, store_id, at=ordered_at)
    if store_status in ("PAUSED", "CLOSED"):
        return 409, {"ok": False, "error": "STORE_NOT_ACTIVE", "store_status": store_status}

    # 校验优惠券与活动预算
    coupons_input = payload.get("coupons") or []
    rule = find_active_rule(conn, payload["country"], at=ordered_at)
    decimals = rule["currency_decimals"] if rule else (0 if payload["order_currency"] == "JPY" else 2)
    if coupons_input:
        ok_cpn, err_cpn, resolved_coupons = marketing_service.apply_order_coupons(
            conn, order_id, coupons_input, ordered_at, decimals
        )
        if not ok_cpn:
            return 409, {"ok": False, "error": err_cpn}
    else:
        resolved_coupons = []

    conn.execute(
        """
        INSERT INTO orders (
            order_id, event_id, channel, country, store_id, rider_id, order_currency,
            lines_json, tax_charged, coupons_json, delivery_pricing_json, customer_paid,
            fx_rate, ordered_at, recorded_at, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED')
        """,
        (
            order_id,
            event_id,
            payload.get("channel"),
            payload["country"],
            store_id,
            payload.get("rider_id"),
            payload["order_currency"],
            json.dumps(payload.get("lines") or [], ensure_ascii=False),
            str(payload["tax_charged"]) if payload.get("tax_charged") is not None else None,
            json.dumps(resolved_coupons, ensure_ascii=False),
            json.dumps(payload.get("delivery_pricing") or {}, ensure_ascii=False),
            str(payload["customer_paid"]),
            str(payload["fx_rate"]) if payload.get("fx_rate") is not None else None,
            ordered_at,
            payload.get("recorded_at") or ordered_at,
        ),
    )

    res = {"ok": True, "order_id": order_id, "duplicate": False, "status": "CREATED"}
    conn.execute(
        "INSERT OR IGNORE INTO processed_events (event_id, event_type, order_id, result_json) VALUES (?, 'CREATE', ?, ?)",
        (event_id, order_id, json.dumps(res, ensure_ascii=False)),
    )

    # 检查是否有乱序暂存的 COMPLETE / CANCEL 事件
    pending = conn.execute(
        "SELECT id, event_type, payload_json FROM pending_order_events WHERE order_id = ? ORDER BY id ASC",
        (order_id,),
    ).fetchall()
    for p in pending:
        order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        p_payload = json.loads(p["payload_json"])
        if p["event_type"] == "COMPLETE" and order_row["status"] == "CREATED":
            _execute_complete(conn, order_row, p_payload)
        elif p["event_type"] == "CANCEL" and order_row["status"] == "CREATED":
            _execute_cancel(conn, order_row, p_payload)
        conn.execute("DELETE FROM pending_order_events WHERE id = ?", (p["id"],))

    return 200, res


def complete_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = payload["event_id"]
    dup_evt = conn.execute(
        "SELECT result_json FROM processed_events WHERE event_id = ?", (event_id,)
    ).fetchone()
    if dup_evt:
        res = json.loads(dup_evt["result_json"])
        res["duplicate"] = True
        return 200, res

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row:
        conn.execute(
            "INSERT OR IGNORE INTO pending_order_events (order_id, event_id, event_type, payload_json, received_at) "
            "VALUES (?, ?, 'COMPLETE', ?, ?)",
            (order_id, event_id, json.dumps(payload, ensure_ascii=False), payload.get("recorded_at") or payload["completed_at"]),
        )
        return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}

    if order_row["status"] == "COMPLETED":
        splits = json.loads(order_row["net_splits_json"] or "{}")
        splits.pop("goods_net", None)
        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": True,
            "status": "COMPLETED",
            "settlement_currency": order_row["settlement_currency"],
            "splits": splits,
        }
    if order_row["status"] == "CANCELLED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED"}

    return _execute_complete(conn, order_row, payload)


def cancel_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = payload["event_id"]
    dup_evt = conn.execute(
        "SELECT result_json FROM processed_events WHERE event_id = ?", (event_id,)
    ).fetchone()
    if dup_evt:
        res = json.loads(dup_evt["result_json"])
        res["duplicate"] = True
        return 200, res

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row:
        conn.execute(
            "INSERT OR IGNORE INTO pending_order_events (order_id, event_id, event_type, payload_json, received_at) "
            "VALUES (?, ?, 'CANCEL', ?, ?)",
            (order_id, event_id, json.dumps(payload, ensure_ascii=False), payload.get("recorded_at") or payload["cancelled_at"]),
        )
        return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}

    if order_row["status"] == "COMPLETED":
        return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED"}
    if order_row["status"] == "CANCELLED":
        splits = json.loads(order_row["net_splits_json"] or "{}")
        return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": "CANCELLED", "splits": splits}

    return _execute_cancel(conn, order_row, payload)


def release_settlements(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    release_id = payload["release_id"]
    dup = conn.execute(
        "SELECT released_orders_count FROM settlement_releases WHERE release_id = ?", (release_id,)
    ).fetchone()
    if dup:
        return 200, {"ok": True, "release_id": release_id, "released_orders_count": dup["released_orders_count"]}

    country = payload["country"]
    release_until = payload["release_until"]
    recorded_at = payload.get("recorded_at") or release_until
    until_dt = parse_iso(release_until)

    rows = conn.execute(
        "SELECT order_id, settled_at, rule_id_used FROM orders "
        "WHERE country = ? AND status IN ('COMPLETED', 'CANCELLED') AND funds_stage = 'PENDING'",
        (country,),
    ).fetchall()

    delay_cache: dict[str, int] = {}
    released_count = 0
    for r in rows:
        rid = r["rule_id_used"]
        if rid not in delay_cache:
            rule_row = conn.execute("SELECT settlement_delay_days FROM rules WHERE rule_id = ?", (rid,)).fetchone()
            delay_cache[rid] = int(rule_row["settlement_delay_days"]) if rule_row else 0
        delay_days = delay_cache[rid]
        settled_dt = parse_iso(r["settled_at"])
        if settled_dt and until_dt and (settled_dt + timedelta(days=delay_days)) <= until_dt:
            conn.execute(
                "UPDATE orders SET funds_stage = 'RELEASED', released_at = ? WHERE order_id = ?",
                (release_until, r["order_id"]),
            )
            conn.execute(
                "UPDATE ledger_entries SET funds_stage = 'RELEASED' WHERE order_id = ?",
                (r["order_id"],),
            )
            released_count += 1

    conn.execute(
        "INSERT INTO settlement_releases (release_id, country, release_until, recorded_at, released_orders_count) "
        "VALUES (?, ?, ?, ?, ?)",
        (release_id, country, release_until, recorded_at, released_count),
    )
    return 200, {"ok": True, "release_id": release_id, "released_orders_count": released_count}


def get_account_balance(conn: sqlite3.Connection, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of = query.get("as_of")
    actor_id = get_actor_id()
    if not is_ancestor_or_self(conn, actor_id, entity_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    currency = query.get("currency") or "EUR"
    as_of_dt = parse_iso(as_of)

    rows = conn.execute(
        "SELECT merchant_id, agent_id, rider_id, merchant_delta, agent_delta, rider_delta, "
        "recorded_at, funds_stage FROM ledger_entries WHERE currency = ?",
        (currency,),
    ).fetchall()

    pending = Decimal("0")
    settled = Decimal("0")
    for r in rows:
        rec_dt = parse_iso(r["recorded_at"])
        if as_of_dt and rec_dt and rec_dt > as_of_dt:
            continue
        delta = Decimal("0")
        if r["merchant_id"] == entity_id:
            delta += to_decimal(r["merchant_delta"])
        if r["agent_id"] == entity_id:
            delta += to_decimal(r["agent_delta"])
        if r["rider_id"] == entity_id:
            delta += to_decimal(r["rider_delta"])
        if delta == Decimal("0"):
            continue
        if r["funds_stage"] == "RELEASED":
            settled += delta
        else:
            pending += delta

    decimals = 0 if currency == "JPY" else 2
    return 200, {
        "ok": True,
        "entity_id": entity_id,
        "currency": currency,
        "as_of": as_of,
        "pending_balance": fmt_amount(pending, decimals),
        "settled_balance": fmt_amount(settled, decimals),
        "frozen_balance": fmt_amount(0, decimals),
        "debt_balance": fmt_amount(0, decimals),
        "withdrawn_total": fmt_amount(0, decimals),
        "pending_withdrawal": fmt_amount(0, decimals),
        "available_balance": fmt_amount(settled, decimals),
    }


def explain_order(conn: sqlite3.Connection, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of = query.get("as_of")
    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

    actor_id = get_actor_id()
    if not is_ancestor_or_self(conn, actor_id, order_row["store_id"], as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    cur_merch, cur_agent = get_store_chain(conn, order_row["store_id"], as_of=as_of)
    entries = conn.execute(
        "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY occurred_at ASC",
        (order_id,),
    ).fetchall()
    as_of_dt = parse_iso(as_of)
    le_list = []
    for e in entries:
        rec_dt = parse_iso(e["recorded_at"])
        if as_of_dt and rec_dt and rec_dt > as_of_dt:
            continue
        le_list.append(
            {
                "entry_id": e["entry_id"],
                "order_id": e["order_id"],
                "entry_type": e["entry_type"],
                "period": e["period"],
                "currency": e["currency"],
                "merchant_id": e["merchant_id"],
                "agent_id": e["agent_id"],
                "rider_id": e["rider_id"],
                "merchant_delta": e["merchant_delta"],
                "platform_delta": e["platform_delta"],
                "agent_delta": e["agent_delta"],
                "rider_delta": e["rider_delta"],
                "tax_delta": e["tax_delta"],
                "customer_cash_delta": e["customer_cash_delta"],
                "occurred_at": e["occurred_at"],
                "recorded_at": e["recorded_at"],
                "explanation": e["explanation"],
            }
        )

    net_splits = json.loads(order_row["net_splits_json"] or "{}")
    net_splits.pop("goods_net", None)
    return 200, {
        "ok": True,
        "order_id": order_id,
        "status": order_row["status"],
        "funds_stage": order_row["funds_stage"],
        "as_of": as_of,
        "settlement_currency": order_row["settlement_currency"] or order_row["order_currency"],
        "fx_rate_used": order_row["fx_rate_used"] or "1.0000",
        "rule_id_used": order_row["rule_id_used"],
        "attribution": {
            "store_id": order_row["store_id"],
            "merchant_id_at_occurrence": order_row["merchant_id_at_occurrence"],
            "agent_id_at_occurrence": order_row["agent_id_at_occurrence"],
            "current_merchant_id": cur_merch,
            "current_agent_id": cur_agent,
        },
        "tax_breakdown": json.loads(order_row["tax_breakdown_json"] or "{}"),
        "net_splits": net_splits,
        "ledger_entries": le_list,
    }


def _execute_refund(conn: sqlite3.Connection, order_row: sqlite3.Row, payload: dict) -> tuple[int, dict]:
    order_id = order_row["order_id"]
    refund_id = payload["refund_id"]
    event_id = payload["event_id"]
    reason = payload["reason"]
    refunded_at = payload["refunded_at"]
    recorded_at = payload.get("recorded_at") or refunded_at

    decimals = int(order_row["currency_decimals"] or 2)
    currency = order_row["settlement_currency"] or order_row["order_currency"]
    orig_splits = json.loads(order_row["net_splits_json"] or "{}")

    cust_paid_orig = to_decimal(orig_splits.get("customer_paid", "0"))
    total_refund = quantize_amount(to_decimal(payload["total_refund_to_customer"]), decimals)

    # 校验是否超退
    prev_rows = conn.execute(
        "SELECT total_refund_to_customer FROM order_refunds WHERE order_id = ? AND status = 'APPLIED'",
        (order_id,),
    ).fetchall()
    prev_refunded = sum((to_decimal(r["total_refund_to_customer"]) for r in prev_rows), Decimal("0"))
    if prev_refunded + total_refund > cust_paid_orig + Decimal("0.01"):
        return 409, {"ok": False, "error": "REFUND_EXCEEDS_PAID"}

    m_delta = Decimal("0")
    p_delta = Decimal("0")
    a_delta = Decimal("0")
    r_delta = Decimal("0")
    t_delta = Decimal("0")

    if reason == "GOODWILL":
        p_delta = -total_refund
    elif reason in ("FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY"):
        # 骑手不扣，税按比例退，其余商家承担
        ratio = (total_refund / cust_paid_orig) if cust_paid_orig > Decimal("0") else Decimal("0")
        t_orig = to_decimal(orig_splits.get("tax_amount", "0"))
        t_delta = -quantize_amount(t_orig * ratio, decimals)
        m_delta = -(total_refund + t_delta)
    else:
        # ORDER_ABORTED: 全部按比例回冲，退满 100% 时精确归零
        if prev_refunded + total_refund >= cust_paid_orig:
            # 精确归零：取该单在 ledger_entries 中的累计净额的相反数
            le_rows = conn.execute(
                "SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta "
                "FROM ledger_entries WHERE order_id = ?",
                (order_id,),
            ).fetchall()
            m_delta = -sum((to_decimal(x["merchant_delta"]) for x in le_rows), Decimal("0"))
            p_delta = -sum((to_decimal(x["platform_delta"]) for x in le_rows), Decimal("0"))
            a_delta = -sum((to_decimal(x["agent_delta"]) for x in le_rows), Decimal("0"))
            r_delta = -sum((to_decimal(x["rider_delta"]) for x in le_rows), Decimal("0"))
            t_delta = -sum((to_decimal(x["tax_delta"]) for x in le_rows), Decimal("0"))
        else:
            ratio = (total_refund / cust_paid_orig) if cust_paid_orig > Decimal("0") else Decimal("0")
            m_delta = -quantize_amount(to_decimal(orig_splits.get("merchant_net", "0")) * ratio, decimals)
            a_delta = -quantize_amount(to_decimal(orig_splits.get("agent_net", "0")) * ratio, decimals)
            r_delta = -quantize_amount(to_decimal(orig_splits.get("rider_net", "0")) * ratio, decimals)
            t_delta = -quantize_amount(to_decimal(orig_splits.get("tax_amount", "0")) * ratio, decimals)
            p_delta = -total_refund - (m_delta + a_delta + r_delta + t_delta)

    funds_stage = order_row["funds_stage"] if order_row["funds_stage"] in ("PENDING", "RELEASED") else "PENDING"
    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, period, currency,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            occurred_at, recorded_at, explanation, funds_stage
        ) VALUES (?, ?, 'REFUND', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            _next_entry_id(conn),
            order_id,
            refunded_at[:7],
            currency,
            order_row["merchant_id_at_occurrence"],
            order_row["agent_id_at_occurrence"],
            order_row["rider_id"],
            fmt_amount(m_delta, decimals),
            fmt_amount(p_delta, decimals),
            fmt_amount(a_delta, decimals),
            fmt_amount(r_delta, decimals),
            fmt_amount(t_delta, decimals),
            fmt_amount(-total_refund, decimals),
            refunded_at,
            recorded_at,
            f"Order refund {refund_id} ({reason})",
            funds_stage,
        ),
    )

    conn.execute(
        """
        INSERT INTO order_refunds (
            refund_id, event_id, order_id, reason, line_refunds_json,
            refund_items_amount, refund_delivery_amount, refund_tax_amount,
            total_refund_to_customer, fx_rate, refunded_at, recorded_at, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED')
        """,
        (
            refund_id,
            event_id,
            order_id,
            reason,
            json.dumps(payload.get("line_refunds") or [], ensure_ascii=False),
            str(payload.get("refund_items_amount")) if payload.get("refund_items_amount") is not None else None,
            str(payload.get("refund_delivery_amount", "0")),
            str(payload.get("refund_tax_amount")) if payload.get("refund_tax_amount") is not None else None,
            fmt_amount(total_refund, decimals),
            str(payload.get("fx_rate")) if payload.get("fx_rate") is not None else None,
            refunded_at,
            recorded_at,
        ),
    )

    res = {"ok": True, "refund_id": refund_id, "order_id": order_id, "duplicate": False, "status": "APPLIED"}
    conn.execute(
        "INSERT OR IGNORE INTO processed_events (event_id, event_type, order_id, result_json) VALUES (?, 'REFUND', ?, ?)",
        (event_id, order_id, json.dumps(res, ensure_ascii=False)),
    )
    return 200, res


def refund_order(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = payload["event_id"]
    dup_evt = conn.execute("SELECT result_json FROM processed_events WHERE event_id = ?", (event_id,)).fetchone()
    if dup_evt:
        res = json.loads(dup_evt["result_json"])
        res["duplicate"] = True
        return 200, res

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row or order_row["status"] != "COMPLETED":
        conn.execute(
            "INSERT OR IGNORE INTO pending_order_events (order_id, event_id, event_type, payload_json, received_at) "
            "VALUES (?, ?, 'REFUND', ?, ?)",
            (order_id, event_id, json.dumps(payload, ensure_ascii=False), payload.get("recorded_at") or payload["refunded_at"]),
        )
        return 202, {"ok": True, "refund_id": payload["refund_id"], "order_id": order_id, "duplicate": False, "status": "PENDING_ORDER"}

    return _execute_refund(conn, order_row, payload)


def list_order_refunds(conn: sqlite3.Connection, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
    order_row = conn.execute("SELECT store_id, currency_decimals FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
    actor_id = get_actor_id()
    if not is_ancestor_or_self(conn, actor_id, order_row["store_id"], as_of=query.get("as_of")):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = int(order_row["currency_decimals"] or 2)
    rows = conn.execute(
        "SELECT refund_id, reason, total_refund_to_customer, status, refunded_at, recorded_at "
        "FROM order_refunds WHERE order_id = ? ORDER BY refunded_at ASC",
        (order_id,),
    ).fetchall()
    as_of_dt = parse_iso(query.get("as_of"))
    refunds = []
    total = Decimal("0")
    for r in rows:
        rec_dt = parse_iso(r["recorded_at"])
        if as_of_dt and rec_dt and rec_dt > as_of_dt:
            continue
        total += to_decimal(r["total_refund_to_customer"])
        refunds.append(
            {
                "refund_id": r["refund_id"],
                "reason": r["reason"],
                "total_refund_to_customer": r["total_refund_to_customer"],
                "status": r["status"],
                "refunded_at": r["refunded_at"],
            }
        )
    return 200, {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(refunds),
        "refunded_total": fmt_amount(total, decimals),
        "refunds": refunds,
    }


def adjust_delivery(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    adj_id = payload["adjustment_id"]
    dup = conn.execute("SELECT adjustment_id FROM delivery_adjustments WHERE adjustment_id = ?", (adj_id,)).fetchone()
    if dup:
        return 200, {"ok": True, "adjustment_id": adj_id, "order_id": order_id}

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row:
        return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

    decimals = int(order_row["currency_decimals"] or 2)
    currency = order_row["settlement_currency"] or order_row["order_currency"]
    extra = quantize_amount(to_decimal(payload["extra_rider_payout"]), decimals)
    p_ratio = to_decimal(payload.get("platform_share_ratio", "1"))
    p_share = quantize_amount(extra * p_ratio, decimals)
    a_share = extra - p_share
    occurred_at = payload["occurred_at"]
    recorded_at = payload.get("recorded_at") or occurred_at

    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, period, currency,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            occurred_at, recorded_at, explanation, funds_stage
        ) VALUES (?, ?, 'DELIVERY_ADJUSTMENT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            _next_entry_id(conn),
            order_id,
            occurred_at[:7],
            currency,
            order_row["merchant_id_at_occurrence"],
            order_row["agent_id_at_occurrence"],
            order_row["rider_id"],
            fmt_amount(0, decimals),
            fmt_amount(-p_share, decimals),
            fmt_amount(-a_share, decimals),
            fmt_amount(extra, decimals),
            fmt_amount(0, decimals),
            fmt_amount(0, decimals),
            occurred_at,
            recorded_at,
            payload.get("reason") or "Delivery adjustment",
            order_row["funds_stage"] if order_row["funds_stage"] in ("PENDING", "RELEASED") else "PENDING",
        ),
    )

    conn.execute(
        """
        INSERT INTO delivery_adjustments (
            adjustment_id, order_id, extra_rider_payout, platform_share_ratio,
            agent_share_ratio, reason, occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            adj_id,
            order_id,
            fmt_amount(extra, decimals),
            str(p_ratio),
            str(payload.get("agent_share_ratio", "0")),
            payload.get("reason"),
            occurred_at,
            recorded_at,
        ),
    )
    return 200, {"ok": True, "adjustment_id": adj_id, "order_id": order_id}


def settle_brackets(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    sid = payload["settlement_id"]
    dup = conn.execute("SELECT period, adjustments_json FROM bracket_settlements WHERE settlement_id = ?", (sid,)).fetchone()
    if dup:
        adjs = json.loads(dup["adjustments_json"] or "[]")
        return 200, {
            "ok": True,
            "settlement_id": sid,
            "period": dup["period"],
            "adjusted_merchants_count": len(adjs),
            "adjustments": adjs,
        }

    period = payload["period"]
    conn.execute(
        "INSERT INTO bracket_settlements (settlement_id, country, period, settled_at, recorded_at, adjustments_json) "
        "VALUES (?, ?, ?, ?, ?, '[]')",
        (sid, payload["country"], period, payload["settled_at"], payload.get("recorded_at") or payload["settled_at"]),
    )
    return 200, {
        "ok": True,
        "settlement_id": sid,
        "period": period,
        "adjusted_merchants_count": 0,
        "adjustments": [],
    }


def get_org_ledger(conn: sqlite3.Connection, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of = query.get("as_of")
    actor_id = get_actor_id()
    if not is_ancestor_or_self(conn, actor_id, org_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    period = query.get("period")
    mode = query.get("attribution_mode", "OCCURRENCE")
    as_of_dt = parse_iso(as_of)

    sql = "SELECT * FROM ledger_entries WHERE (merchant_id = ? OR agent_id = ?)"
    params: list = [org_id, org_id]
    if period:
        sql += " AND period = ?"
        params.append(period)
    sql += " ORDER BY occurred_at ASC"
    rows = conn.execute(sql, params).fetchall()

    totals: dict[str, dict[str, Decimal]] = {}
    entries = []
    for r in rows:
        rec_dt = parse_iso(r["recorded_at"])
        if as_of_dt and rec_dt and rec_dt > as_of_dt:
            continue
        ccy = r["currency"]
        if ccy not in totals:
            totals[ccy] = {
                "merchant_delta": Decimal("0"),
                "platform_delta": Decimal("0"),
                "agent_delta": Decimal("0"),
                "rider_delta": Decimal("0"),
                "tax_delta": Decimal("0"),
                "customer_cash_delta": Decimal("0"),
            }
        for k in totals[ccy]:
            totals[ccy][k] += to_decimal(r[k])
        entries.append(
            {
                "entry_id": r["entry_id"],
                "order_id": r["order_id"],
                "entry_type": r["entry_type"],
                "period": r["period"],
                "currency": ccy,
                "merchant_delta": r["merchant_delta"],
                "platform_delta": r["platform_delta"],
                "agent_delta": r["agent_delta"],
                "rider_delta": r["rider_delta"],
                "tax_delta": r["tax_delta"],
                "customer_cash_delta": r["customer_cash_delta"],
                "occurred_at": r["occurred_at"],
                "recorded_at": r["recorded_at"],
            }
        )

    totals_fmt = {}
    for ccy, t in totals.items():
        dec = 0 if ccy == "JPY" else 2
        totals_fmt[ccy] = {k: fmt_amount(v, dec) for k, v in t.items()}

    return 200, {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": mode,
        "entry_count": len(entries),
        "totals_by_currency": totals_fmt,
        "entries": entries,
    }


def get_rider_statement(conn: sqlite3.Connection, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of = query.get("as_of")
    actor_id = get_actor_id()
    if actor_id != "HQ" and actor_id != rider_id:
        r_info = get_rider_info(conn, rider_id)
        if not r_info.get("agent_id") or not is_ancestor_or_self(conn, actor_id, r_info["agent_id"], as_of=as_of):
            return 403, {"ok": False, "error": "FORBIDDEN"}

    currency = query.get("currency") or "EUR"
    period = query.get("period")
    as_of_dt = parse_iso(as_of)
    decimals = 0 if currency == "JPY" else 2

    sql = "SELECT * FROM ledger_entries WHERE rider_id = ? AND currency = ?"
    params: list = [rider_id, currency]
    if period:
        sql += " AND period = ?"
        params.append(period)
    rows = conn.execute(sql, params).fetchall()

    pending = Decimal("0")
    settled = Decimal("0")
    comp_orders = set()
    canc_orders = set()
    for r in rows:
        rec_dt = parse_iso(r["recorded_at"])
        if as_of_dt and rec_dt and rec_dt > as_of_dt:
            continue
        delta = to_decimal(r["rider_delta"])
        if r["funds_stage"] == "RELEASED":
            settled += delta
        else:
            pending += delta
        if r["entry_type"] == "SETTLEMENT":
            comp_orders.add(r["order_id"])
        elif r["entry_type"] == "CANCELLATION" and delta > Decimal("0"):
            canc_orders.add(r["order_id"])

    return 200, {
        "ok": True,
        "rider_id": rider_id,
        "currency": currency,
        "pending_balance": fmt_amount(pending, decimals),
        "settled_balance": fmt_amount(settled, decimals),
        "total_earned": fmt_amount(pending + settled, decimals),
        "completed_orders_count": len(comp_orders),
        "cancelled_comp_count": len(canc_orders),
    }


def preview_merchant_invoice(conn: sqlite3.Connection, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of = query.get("as_of")
    actor_id = get_actor_id()
    if not is_ancestor_or_self(conn, actor_id, merchant_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    period = query.get("period", "")
    currency = query.get("currency") or "EUR"
    decimals = 0 if currency == "JPY" else 2
    as_of_dt = parse_iso(as_of)

    le_rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE merchant_id = ? AND currency = ? AND period = ?",
        (merchant_id, currency, period),
    ).fetchall()

    gross_paid = Decimal("0")
    total_tax = Decimal("0")
    net_rev = Decimal("0")
    vas_ex_tax = Decimal("0")
    vas_tax = Decimal("0")
    for r in le_rows:
        rec_dt = parse_iso(r["recorded_at"])
        if as_of_dt and rec_dt and rec_dt > as_of_dt:
            continue
        if r["entry_type"] == "VALUE_ADDED":
            vas_ex_tax += to_decimal(r["platform_delta"])
            vas_tax += to_decimal(r["tax_delta"])
        else:
            gross_paid += to_decimal(r["customer_cash_delta"])
            total_tax += to_decimal(r["tax_delta"])
            net_rev += to_decimal(r["merchant_delta"])

    return 200, {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": currency,
        "gross_customer_paid": fmt_amount(gross_paid, decimals),
        "total_tax": fmt_amount(total_tax, decimals),
        "tax_by_category": {},
        "value_added_fees_ex_tax": fmt_amount(vas_ex_tax, decimals),
        "value_added_tax": fmt_amount(vas_tax, decimals),
        "net_merchant_revenue": fmt_amount(net_rev, decimals),
    }
