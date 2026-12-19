# -*- coding: utf-8 -*-
"""Round 2 财务扩展服务：骑手补贴调整、争议冻结仲裁、增值服务费、月度阶梯清算及三大审计报表。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any

from decimal_utils import ZERO, ValidationError, fmt_money, iso_key, parse_decimal, period_of, quantize_money
from ledger_service import append_ledger_entry, compute_entity_balances_in_tx
from org_service import _load_org_snapshot, can_actor_view_entity, get_ancestor_chain, get_assumed_liability_owner, get_descendant_ids, resolve_store_hierarchy
from rule_service import compute_progressive_commission, get_currency_decimals, resolve_effective_rule
from treasury_service import resolve_open_period

VALID_VERDICTS = {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}


def _month_end_key(period: str) -> str:
    """生成 YYYY-MM 月末 UTC 时间键用于阶梯协议解析。"""
    y, m = int(period[:4]), int(period[5:7])
    if m == 12:
        ny, nm = y + 1, 1
    else:
        ny, nm = y, m + 1
    # 使用下月初前 1 微秒
    from datetime import datetime, timedelta, timezone
    dt = datetime(ny, nm, 1, tzinfo=timezone.utc) - timedelta(microseconds=1)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _hydrate_r1_commissions(conn: sqlite3.Connection, order: sqlite3.Row) -> tuple[Decimal, Decimal, Decimal]:
    """为第 1 轮历史老订单回填 (commission_base, platform_commission, agent_commission)。"""
    cb_raw = order["commission_base_amount"] if "commission_base_amount" in order.keys() else "0"
    pc_raw = order["platform_commission_original"] if "platform_commission_original" in order.keys() else "0"
    ac_raw = order["agent_commission_original"] if "agent_commission_original" in order.keys() else "0"
    if Decimal(cb_raw or "0") > ZERO or Decimal(pc_raw or "0") > ZERO or Decimal(ac_raw or "0") > ZERO:
        return Decimal(cb_raw or "0"), Decimal(pc_raw or "0"), Decimal(ac_raw or "0")

    # R1 老单兜底：从 net_splits_json 和 delivery_pricing_json 精确还原
    ns = json.loads(order["net_splits_json"] or "{}")
    if not ns:
        return ZERO, ZERO, ZERO
    fx = Decimal(order["fx_rate"]) if order["fx_rate"] else Decimal("1")
    decimals = int(order["currency_decimals"]) if order["currency_decimals"] is not None else 2
    dp = json.loads(order["delivery_pricing_json"] or "{}")
    cust_deliv = quantize_money(Decimal(str(dp.get("customer_delivery_fee", "0"))) * fx, decimals)
    rider_net = Decimal(ns.get("rider_net", "0"))
    deliv_sub = rider_net - cust_deliv
    plat_comm = Decimal(ns.get("platform_net", "0")) + deliv_sub
    agent_comm = Decimal(ns.get("agent_net", "0"))
    gmv = Decimal(order["goods_net_for_gmv"] or "0")
    return gmv, plat_comm, agent_comm


# -------------------- #19 已完单追加骑手补贴 --------------------
def adjust_delivery(db_manager, order_id: str, payload: dict) -> tuple[int, dict]:
    adjustment_id = str(payload.get("adjustment_id") or "").strip()
    reason = str(payload.get("reason") or "")
    occurred_at = payload.get("occurred_at")
    recorded_at = payload.get("recorded_at") or occurred_at

    if not adjustment_id:
        return 400, {"ok": False, "error": "INVALID_ADJUSTMENT_PAYLOAD"}
    try:
        extra = parse_decimal(payload.get("extra_rider_payout"), "extra_rider_payout", allow_negative=False)
        p_ratio = parse_decimal(payload.get("platform_share_ratio", "1"), "platform_share_ratio", allow_negative=False)
        a_ratio = parse_decimal(payload.get("agent_share_ratio", "0"), "agent_share_ratio", allow_negative=False)
        if p_ratio + a_ratio != Decimal("1"):
            return 400, {"ok": False, "error": "SHARE_RATIOS_MUST_SUM_TO_1"}
        occ_key = iso_key(occurred_at, "occurred_at")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT adjustment_id, order_id FROM delivery_adjustments WHERE adjustment_id = ?",
            (adjustment_id,),
        ).fetchone()
        if existing:
            return 200, {"ok": True, "duplicate": True, "adjustment_id": existing["adjustment_id"], "order_id": existing["order_id"]}

        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not order:
            return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
        if order["status"] != "COMPLETED":
            return 409, {"ok": False, "error": f"ORDER_NOT_COMPLETED: {order['status']}"}

        currency = order["settlement_currency"] or order["order_currency"]
        decimals = int(order["currency_decimals"]) if order["currency_decimals"] is not None else get_currency_decimals(conn, currency)
        extra_q = quantize_money(extra, decimals)
        a_share = quantize_money(extra_q * a_ratio, decimals)
        p_share = extra_q - a_share
        z = quantize_money(ZERO, decimals)

        splits = {
            "customer_paid": fmt_money(z, decimals),
            "merchant_net": fmt_money(z, decimals),
            "platform_net": fmt_money(-p_share, decimals),
            "agent_net": fmt_money(-a_share, decimals),
            "rider_net": fmt_money(extra_q, decimals),
            "tax_amount": fmt_money(z, decimals),
        }

        conn.execute(
            """
            INSERT INTO delivery_adjustments(
                adjustment_id, order_id, extra_rider_payout, platform_share_ratio,
                agent_share_ratio, reason, occurred_at, occurred_at_key, recorded_at, recorded_at_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                adjustment_id,
                order_id,
                fmt_money(extra_q, decimals),
                format(p_ratio, "f"),
                format(a_ratio, "f"),
                reason,
                str(occurred_at),
                occ_key,
                str(recorded_at),
                rec_key,
            ),
        )

        nat_p = order["period"] or period_of(occurred_at)
        ledger_p = resolve_open_period(conn, order["country"], nat_p, period_of(recorded_at))
        append_ledger_entry(
            conn,
            order_id=order_id,
            entry_type="DELIVERY_ADJUSTMENT",
            period=ledger_p,
            currency=currency,
            merchant_id=order["merchant_id"],
            agent_id=order["agent_id"],
            rider_id=order["rider_id"],
            splits=splits,
            occurred_at=str(occurred_at),
            occurred_at_key=occ_key,
            recorded_at=str(recorded_at),
            recorded_at_key=rec_key,
            explanation=f"Delivery adjustment ({adjustment_id}): {reason}",
            affects_pending=(order["funds_stage"] == "PENDING"),
            store_id=order["store_id"],
            origin_period=nat_p,
            country=order["country"],
        )

    return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}


# -------------------- #20–#22 争议立案冻结、仲裁结案与查询 --------------------
def open_dispute(db_manager, payload: dict) -> tuple[int, dict]:
    dispute_id = str(payload.get("dispute_id") or "").strip()
    order_id = str(payload.get("order_id") or "").strip() or None
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    reason = str(payload.get("reason") or "")
    opened_at = payload.get("opened_at")
    recorded_at = payload.get("recorded_at") or opened_at

    if not dispute_id or not merchant_id or not currency:
        return 400, {"ok": False, "error": "INVALID_DISPUTE_PAYLOAD"}
    try:
        freeze_amount = parse_decimal(payload.get("freeze_amount"), "freeze_amount", allow_negative=False)
        open_key = iso_key(opened_at, "opened_at")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "duplicate": True,
                "dispute_id": existing["dispute_id"],
                "status": existing["status"],
                "frozen_amount": existing["frozen_amount"],
            }

        decimals = get_currency_decimals(conn, currency)
        freeze_str = fmt_money(freeze_amount, decimals)

        agent_id = "HQ"
        if order_id:
            ord_row = conn.execute("SELECT agent_id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if ord_row:
                agent_id = ord_row["agent_id"]
        if agent_id == "HQ":
            snapshot = _load_org_snapshot(conn, effective_at_key=open_key)
            for anc in get_ancestor_chain(merchant_id, snapshot):
                if snapshot.get(anc, {}).get("node_type") == "AGENT":
                    agent_id = anc
                    break

        conn.execute(
            """
            INSERT INTO disputes(
                dispute_id, order_id, merchant_id, agent_id, currency,
                initial_freeze_amount, frozen_amount, status, verdict, penalty_total,
                merchant_penalty_ratio, reason, opened_at, opened_at_key,
                open_recorded_at, open_recorded_at_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', NULL, ?, NULL, ?, ?, ?, ?, ?)
            """,
            (
                dispute_id,
                order_id,
                merchant_id,
                agent_id,
                currency,
                freeze_str,
                freeze_str,
                fmt_money(ZERO, decimals),
                reason,
                str(opened_at),
                open_key,
                str(recorded_at),
                rec_key,
            ),
        )

    return 200, {"ok": True, "dispute_id": dispute_id, "status": "OPEN", "frozen_amount": freeze_str}


def resolve_dispute(db_manager, dispute_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip()
    verdict = str(payload.get("verdict") or "").strip().upper()
    occurred_at = payload.get("occurred_at")
    recorded_at = payload.get("recorded_at") or occurred_at

    if verdict not in VALID_VERDICTS:
        return 400, {"ok": False, "error": f"INVALID_VERDICT: {verdict}"}
    try:
        penalty_total = parse_decimal(payload.get("penalty_total", "0"), "penalty_total", allow_negative=False)
        m_ratio = parse_decimal(payload.get("merchant_penalty_ratio", "1"), "merchant_penalty_ratio", allow_negative=False)
        if m_ratio > Decimal("1"):
            return 400, {"ok": False, "error": "INVALID_MERCHANT_PENALTY_RATIO"}
        occ_key = iso_key(occurred_at, "occurred_at")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        if event_id:
            prev = conn.execute("SELECT response_json FROM processed_events WHERE event_id = ?", (event_id,)).fetchone()
            if prev:
                return 200, {**json.loads(prev["response_json"]), "duplicate": True}

        disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
        if not disp:
            return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
        if disp["status"] == "RESOLVED":
            return 200, {
                "ok": True,
                "duplicate": True,
                "dispute_id": dispute_id,
                "status": "RESOLVED",
                "verdict": disp["verdict"],
            }

        currency = disp["currency"]
        decimals = get_currency_decimals(conn, currency)
        z = quantize_money(ZERO, decimals)
        pen_q = z if verdict == "DISMISS" else quantize_money(penalty_total, decimals)

        conn.execute(
            """
            UPDATE disputes
            SET status = 'RESOLVED',
                verdict = ?,
                frozen_amount = ?,
                penalty_total = ?,
                merchant_penalty_ratio = ?,
                resolved_at = ?,
                resolved_at_key = ?,
                resolve_recorded_at = ?,
                resolve_recorded_at_key = ?
            WHERE dispute_id = ?
            """,
            (
                verdict,
                fmt_money(z, decimals),
                fmt_money(pen_q, decimals),
                format(m_ratio, "f"),
                str(occurred_at),
                occ_key,
                str(recorded_at),
                rec_key,
                dispute_id,
            ),
        )

        if verdict != "DISMISS" and pen_q > z:
            if verdict == "MERCHANT_PENALTY":
                m_pen = pen_q
                a_pen = z
            else:
                m_pen = quantize_money(pen_q * m_ratio, decimals)
                a_pen = pen_q - m_pen

            store_id = None
            disp_country = ""
            disp_m = disp["merchant_id"]
            disp_a = disp["agent_id"]
            if disp["order_id"]:
                ord_row = conn.execute(
                    "SELECT store_id, country, merchant_id, agent_id FROM orders WHERE order_id = ?",
                    (disp["order_id"],),
                ).fetchone()
                if ord_row:
                    store_id = ord_row["store_id"]
                    disp_country = ord_row["country"]
                    disp_m, disp_a = get_assumed_liability_owner(
                        conn, store_id, occ_key, ord_row["merchant_id"], ord_row["agent_id"]
                    )
            if not disp_country:
                rc = conn.execute("SELECT country FROM rules WHERE settlement_currency = ? LIMIT 1", (currency,)).fetchone()
                disp_country = rc["country"] if rc else ""

            nat_p = period_of(occurred_at)
            ledger_p = resolve_open_period(conn, disp_country, nat_p, period_of(recorded_at))

            splits = {
                "customer_paid": fmt_money(z, decimals),
                "merchant_net": fmt_money(-m_pen, decimals),
                "platform_net": fmt_money(pen_q, decimals),
                "agent_net": fmt_money(-a_pen, decimals),
                "rider_net": fmt_money(z, decimals),
                "tax_amount": fmt_money(z, decimals),
            }
            append_ledger_entry(
                conn,
                order_id=disp["order_id"] or dispute_id,
                entry_type="DISPUTE_PENALTY",
                period=ledger_p,
                currency=currency,
                merchant_id=disp_m,
                agent_id=disp_a,
                rider_id=None,
                splits=splits,
                occurred_at=str(occurred_at),
                occurred_at_key=occ_key,
                recorded_at=str(recorded_at),
                recorded_at_key=rec_key,
                explanation=f"Dispute {dispute_id} resolved: {verdict} penalty={fmt_money(pen_q, decimals)}",
                affects_pending=False,
                store_id=store_id,
                origin_period=nat_p,
                country=disp_country,
            )

        resp = {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}
        if event_id:
            conn.execute(
                "INSERT OR IGNORE INTO processed_events(event_id, event_type, order_id, response_json, recorded_at_key) VALUES (?, 'DISPUTE_RESOLVE', ?, ?, ?)",
                (event_id, disp["order_id"] or dispute_id, json.dumps(resp, ensure_ascii=False), rec_key),
            )
    return 200, resp


def get_dispute(db_manager, dispute_id: str, actor_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of_raw = query.get("as_of")
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
        if not disp:
            return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
        if not can_actor_view_entity(conn, actor_id, disp["merchant_id"], as_of_key=as_of_key):
            return 403, {"ok": False, "error": "FORBIDDEN"}
        if as_of_key is not None and disp["open_recorded_at_key"] > as_of_key:
            return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}

        decimals = get_currency_decimals(conn, disp["currency"])
        if as_of_key is not None and (not disp["resolve_recorded_at_key"] or disp["resolve_recorded_at_key"] > as_of_key):
            status = "OPEN"
            verdict = None
            frozen_amt = disp["initial_freeze_amount"]
            pen_total = fmt_money(ZERO, decimals)
        else:
            status = disp["status"]
            verdict = disp["verdict"]
            frozen_amt = disp["frozen_amount"]
            pen_total = disp["penalty_total"]

        return 200, {
            "ok": True,
            "dispute_id": disp["dispute_id"],
            "order_id": disp["order_id"],
            "merchant_id": disp["merchant_id"],
            "currency": disp["currency"],
            "status": status,
            "verdict": verdict,
            "frozen_amount": frozen_amt,
            "penalty_total": pen_total,
        }


# -------------------- #23 扣收商家增值服务费 --------------------
def charge_value_added(db_manager, payload: dict) -> tuple[int, dict]:
    charge_id = str(payload.get("charge_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    service_type = str(payload.get("service_type") or "VAS").strip().upper()
    occurred_at = payload.get("occurred_at")
    recorded_at = payload.get("recorded_at") or occurred_at

    if not charge_id or not merchant_id or not country or not currency:
        return 400, {"ok": False, "error": "INVALID_VAS_PAYLOAD"}
    try:
        amount_ex_tax = parse_decimal(payload.get("amount_ex_tax"), "amount_ex_tax", allow_negative=False)
        tax_rate = parse_decimal(payload.get("tax_rate", "0"), "tax_rate", allow_negative=False)
        occ_key = iso_key(occurred_at, "occurred_at")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute("SELECT * FROM value_added_charges WHERE charge_id = ?", (charge_id,)).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "duplicate": True,
                "charge_id": existing["charge_id"],
                "total_charged": existing["total_charged"],
                "debt_incurred": existing["debt_incurred"],
            }

        decimals = get_currency_decimals(conn, currency)
        z = quantize_money(ZERO, decimals)
        ex_q = quantize_money(amount_ex_tax, decimals)
        tax_q = quantize_money(ex_q * tax_rate, decimals)
        total_q = ex_q + tax_q
        period = period_of(occurred_at)

        snapshot = _load_org_snapshot(conn, effective_at_key=occ_key)
        agent_id = "HQ"
        for anc in get_ancestor_chain(merchant_id, snapshot):
            if snapshot.get(anc, {}).get("node_type") == "AGENT":
                agent_id = anc
                break

        before_debt = compute_entity_balances_in_tx(conn, merchant_id, currency)["debt_balance"]

        splits = {
            "customer_paid": fmt_money(z, decimals),
            "merchant_net": fmt_money(-total_q, decimals),
            "platform_net": fmt_money(ex_q, decimals),
            "agent_net": fmt_money(z, decimals),
            "rider_net": fmt_money(z, decimals),
            "tax_amount": fmt_money(tax_q, decimals),
        }
        ledger_p = resolve_open_period(conn, country, period, period_of(recorded_at))
        append_ledger_entry(
            conn,
            order_id=charge_id,
            entry_type="VALUE_ADDED_FEE",
            period=ledger_p,
            currency=currency,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=None,
            splits=splits,
            occurred_at=str(occurred_at),
            occurred_at_key=occ_key,
            recorded_at=str(recorded_at),
            recorded_at_key=rec_key,
            explanation=f"Value-added service charge ({service_type}): {charge_id}",
            affects_pending=False,
            origin_period=period,
            country=country,
        )

        after_debt = compute_entity_balances_in_tx(conn, merchant_id, currency)["debt_balance"]
        debt_incurred = max(ZERO, after_debt - before_debt)
        total_str = fmt_money(total_q, decimals)
        debt_str = fmt_money(debt_incurred, decimals)

        conn.execute(
            """
            INSERT INTO value_added_charges(
                charge_id, merchant_id, agent_id, country, currency, service_type,
                amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred,
                period, occurred_at, occurred_at_key, recorded_at, recorded_at_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                charge_id,
                merchant_id,
                agent_id,
                country,
                currency,
                service_type,
                fmt_money(ex_q, decimals),
                format(tax_rate, "f"),
                fmt_money(tax_q, decimals),
                total_str,
                debt_str,
                period,
                str(occurred_at),
                occ_key,
                str(recorded_at),
                rec_key,
            ),
        )

    return 200, {"ok": True, "charge_id": charge_id, "total_charged": total_str, "debt_incurred": debt_str}


# -------------------- #25 月度超额累进阶梯清算回补 --------------------
def settle_brackets(db_manager, payload: dict) -> tuple[int, dict]:
    settlement_id = str(payload.get("settlement_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    settled_at = payload.get("settled_at")
    recorded_at = payload.get("recorded_at") or settled_at

    if not settlement_id or not country or len(period) != 7 or period[4] != "-":
        return 400, {"ok": False, "error": "INVALID_BRACKET_SETTLEMENT_PAYLOAD"}
    try:
        sat_key = iso_key(settled_at, "settled_at")
        rec_key = iso_key(recorded_at, "recorded_at")
        end_key = _month_end_key(period)
    except (ValidationError, ValueError) as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT response_json FROM bracket_settlements WHERE settlement_id = ?",
            (settlement_id,),
        ).fetchone()
        if existing:
            return 200, {**json.loads(existing["response_json"]), "duplicate": True}

        # 找出该国该月全部已完成订单（兼容 R1 老单）
        ord_rows = conn.execute(
            """
            SELECT *
            FROM orders
            WHERE country = ?
              AND period = ?
              AND status = 'COMPLETED'
            ORDER BY settled_at_key ASC, order_id ASC
            """,
            (country, period),
        ).fetchall()

        # 按 (merchant_id, currency) 分组
        groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
        for r in ord_rows:
            ccy = r["settlement_currency"] or r["order_currency"]
            groups.setdefault((r["merchant_id"], ccy), []).append(r)

        adjustments: list[dict[str, Any]] = []
        for (merchant_id, currency), m_orders in sorted(groups.items()):
            decimals = get_currency_decimals(conn, currency)
            z = quantize_money(ZERO, decimals)
            rep_store = m_orders[0]["store_id"]
            # 若商家全部订单来自同一门店，优先匹配门店专属协议；否则匹配商家协议/国家规则
            same_store = all(o["store_id"] == rep_store for o in m_orders)
            rule = resolve_effective_rule(
                conn,
                country,
                merchant_id,
                rep_store if same_store else None,
                end_key,
            )
            if not rule:
                continue

            # 统计全月真实有效净成交额 GMV 与已收/已退净佣金
            effective_gmv = ZERO
            charged_p_comm = ZERO
            charged_a_comm = ZERO
            agent_id = m_orders[-1]["agent_id"]

            for o in m_orders:
                orig_cb, orig_pc, orig_ac = _hydrate_r1_commissions(conn, o)
                ref_cb = Decimal(o["refunded_comm_base_total"] or "0")
                ref_pc = Decimal(o["refunded_plat_comm_total"] or "0")
                ref_ac = Decimal(o["refunded_agent_comm_total"] or "0")
                effective_gmv += max(ZERO, orig_cb - ref_cb)
                charged_p_comm += orig_pc - ref_pc
                charged_a_comm += orig_ac - ref_ac

            # 计入此前已做过的 ADJUSTMENT 分录，确保跨 settlement_id 也幂等
            adj_rows = conn.execute(
                """
                SELECT platform_comm_delta, agent_comm_delta, platform_delta, agent_delta
                FROM ledger_entries
                WHERE merchant_id = ?
                  AND currency = ?
                  AND origin_period = ?
                  AND entry_type = 'ADJUSTMENT'
                """,
                (merchant_id, currency, period),
            ).fetchall()
            for ar in adj_rows:
                pc_d = Decimal(ar["platform_comm_delta"] or "0")
                ac_d = Decimal(ar["agent_comm_delta"] or "0")
                if pc_d == ZERO and ac_d == ZERO:
                    pc_d = Decimal(ar["platform_delta"] or "0")
                    ac_d = Decimal(ar["agent_delta"] or "0")
                charged_p_comm += pc_d
                charged_a_comm += ac_d

            target_p_comm, target_a_comm = compute_progressive_commission(
                rule.get("commission_tiers") or [],
                ZERO,
                effective_gmv,
                decimals,
            )
            delta_p = target_p_comm - charged_p_comm
            delta_a = target_a_comm - charged_a_comm
            delta_m = -(delta_p + delta_a)

            if delta_p == ZERO and delta_a == ZERO:
                continue

            splits = {
                "customer_paid": fmt_money(z, decimals),
                "merchant_net": fmt_money(delta_m, decimals),
                "platform_net": fmt_money(delta_p, decimals),
                "agent_net": fmt_money(delta_a, decimals),
                "rider_net": fmt_money(z, decimals),
                "tax_amount": fmt_money(z, decimals),
            }
            ledger_p = resolve_open_period(conn, country, period, period_of(recorded_at))
            append_ledger_entry(
                conn,
                order_id=f"{settlement_id}_{merchant_id}",
                entry_type="ADJUSTMENT",
                period=ledger_p,
                currency=currency,
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=None,
                splits=splits,
                occurred_at=str(settled_at),
                occurred_at_key=sat_key,
                recorded_at=str(recorded_at),
                recorded_at_key=rec_key,
                explanation=f"Monthly bracket true-up ({period}, net_gmv={fmt_money(effective_gmv, decimals)})",
                affects_pending=False,
                platform_comm_delta=fmt_money(delta_p, decimals),
                agent_comm_delta=fmt_money(delta_a, decimals),
                origin_period=period,
                country=country,
            )
            adjustments.append(
                {
                    "merchant_id": merchant_id,
                    "currency": currency,
                    "delta_merchant_net": fmt_money(delta_m, decimals),
                    "delta_platform_net": fmt_money(delta_p, decimals),
                    "delta_agent_net": fmt_money(delta_a, decimals),
                }
            )

        resp = {
            "ok": True,
            "settlement_id": settlement_id,
            "period": period,
            "adjusted_merchants_count": len(adjustments),
            "adjustments": adjustments,
        }
        conn.execute(
            """
            INSERT INTO bracket_settlements(settlement_id, country, period, settled_at, recorded_at, response_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (settlement_id, country, period, str(settled_at), str(recorded_at), json.dumps(resp, ensure_ascii=False)),
        )

    return 200, resp


# -------------------- #26 组织视角账本汇总查询 --------------------
def get_org_ledger(db_manager, org_id: str, actor_id: str, query: dict[str, str]) -> tuple[int, dict]:
    period = query.get("period")
    as_of_raw = query.get("as_of")
    attr_mode = str(query.get("attribution_mode") or "OCCURRENCE").strip().upper()
    if attr_mode not in {"OCCURRENCE", "CURRENT"}:
        return 400, {"ok": False, "error": f"INVALID_ATTRIBUTION_MODE: {attr_mode}"}
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        snapshot = _load_org_snapshot(conn, effective_at_key=as_of_key, as_of_key=as_of_key)
        if org_id != "HQ" and org_id not in snapshot:
            return 404, {"ok": False, "error": "ORG_NOT_FOUND"}
        if actor_id != "HQ" and actor_id not in get_ancestor_chain(org_id, snapshot):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        org_set = {org_id} | set(get_descendant_ids(org_id, snapshot))

        clauses: list[str] = []
        params: list[Any] = []
        if period:
            clauses.append("l.period = ?")
            params.append(period)
        if as_of_key is not None:
            clauses.append("l.recorded_at_key <= ?")
            params.append(as_of_key)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        rows = conn.execute(
            f"""
            SELECT l.*, COALESCE(l.store_id, o.store_id) AS resolved_store_id
            FROM ledger_entries l
            LEFT JOIN orders o ON o.order_id = l.order_id
            {where}
            ORDER BY l.seq ASC
            """,
            params,
        ).fetchall()

        # 预解析每个门店当前归属（避免逐条查询）
        store_current_cache: dict[str, tuple[str, str]] = {}
        matched_entries: list[dict[str, Any]] = []
        totals_raw: dict[str, dict[str, Decimal]] = {}

        for row in rows:
            if org_id == "HQ":
                include = True
            elif attr_mode == "OCCURRENCE":
                sid = row["resolved_store_id"]
                include = (
                    row["merchant_id"] in org_set
                    or row["agent_id"] in org_set
                    or (sid is not None and sid == org_id)
                )
            else:
                sid = row["resolved_store_id"]
                if sid:
                    if sid not in store_current_cache:
                        try:
                            store_current_cache[sid] = resolve_store_hierarchy(
                                conn, sid, effective_at_key=as_of_key, as_of_key=as_of_key
                            )
                        except ValidationError:
                            store_current_cache[sid] = (row["merchant_id"], row["agent_id"])
                    cm, ca = store_current_cache[sid]
                    include = sid in org_set or cm in org_set or ca in org_set
                else:
                    include = row["merchant_id"] in org_set or row["agent_id"] in org_set

            if not include:
                continue

            ccy = row["currency"]
            acc = totals_raw.setdefault(
                ccy,
                {
                    "merchant_delta": ZERO,
                    "platform_delta": ZERO,
                    "agent_delta": ZERO,
                    "rider_delta": ZERO,
                    "tax_delta": ZERO,
                    "customer_cash_delta": ZERO,
                },
            )
            for k in acc:
                acc[k] += Decimal(row[k])
            matched_entries.append(
                {
                    "entry_id": row["entry_id"],
                    "order_id": row["order_id"],
                    "entry_type": row["entry_type"],
                    "period": row["period"],
                    "currency": ccy,
                    "merchant_id": row["merchant_id"],
                    "agent_id": row["agent_id"],
                    "rider_id": row["rider_id"],
                    "merchant_delta": row["merchant_delta"],
                    "platform_delta": row["platform_delta"],
                    "agent_delta": row["agent_delta"],
                    "rider_delta": row["rider_delta"],
                    "tax_delta": row["tax_delta"],
                    "customer_cash_delta": row["customer_cash_delta"],
                    "occurred_at": row["occurred_at"],
                    "recorded_at": row["recorded_at"],
                    "explanation": row["explanation"],
                }
            )

        totals_by_currency: dict[str, dict[str, str]] = {}
        for ccy, acc in totals_raw.items():
            dec = get_currency_decimals(conn, ccy)
            totals_by_currency[ccy] = {k: fmt_money(v, dec) for k, v in acc.items()}

        return 200, {
            "ok": True,
            "org_id": org_id,
            "attribution_mode": attr_mode,
            "entry_count": len(matched_entries),
            "totals_by_currency": totals_by_currency,
            "entries": matched_entries,
        }


# -------------------- #27 骑手收入对账单查询 --------------------
def get_rider_statement(db_manager, rider_id: str, actor_id: str, query: dict[str, str]) -> tuple[int, dict]:
    currency = query.get("currency")
    period = query.get("period")
    as_of_raw = query.get("as_of")
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        if not can_actor_view_entity(conn, actor_id, rider_id, as_of_key=as_of_key):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        clauses = ["l.rider_id = ?"]
        params: list[Any] = [rider_id]
        if currency:
            currency = currency.strip().upper()
            clauses.append("l.currency = ?")
            params.append(currency)
        if period:
            clauses.append("l.period = ?")
            params.append(period)
        if as_of_key is not None:
            clauses.append("l.recorded_at_key <= ?")
            params.append(as_of_key)

        rows = conn.execute(
            f"""
            SELECT l.order_id, l.entry_type, l.currency, l.rider_delta, l.affects_pending,
                   r.order_id AS released_order_id
            FROM ledger_entries l
            LEFT JOIN settlement_release_items r
              ON r.order_id = l.order_id
             AND (? IS NULL OR r.recorded_at_key <= ?)
            WHERE {' AND '.join(clauses)}
            """,
            [as_of_key, as_of_key, *params],
        ).fetchall()

        if not currency:
            currency = rows[0]["currency"] if rows else "EUR"
        decimals = get_currency_decimals(conn, currency)

        pending = ZERO
        settled = ZERO
        completed_orders: set[str] = set()
        cancelled_comp_orders: set[str] = set()
        for row in rows:
            d = Decimal(row["rider_delta"])
            if (row["released_order_id"] is not None) or (int(row["affects_pending"]) == 0):
                settled += d
            else:
                pending += d
            if row["entry_type"] == "SETTLEMENT" and d != ZERO:
                completed_orders.add(row["order_id"])
            elif row["entry_type"] == "CANCEL_SETTLEMENT" and d != ZERO:
                cancelled_comp_orders.add(row["order_id"])

        total_earned = pending + settled
        return 200, {
            "ok": True,
            "rider_id": rider_id,
            "currency": currency,
            "pending_balance": fmt_money(pending, decimals),
            "settled_balance": fmt_money(settled, decimals),
            "total_earned": fmt_money(total_earned, decimals),
            "completed_orders_count": len(completed_orders),
            "cancelled_comp_count": len(cancelled_comp_orders),
        }


# -------------------- #28 商家月度税务与发票预览单 --------------------
def get_merchant_invoice_preview(db_manager, merchant_id: str, actor_id: str, query: dict[str, str]) -> tuple[int, dict]:
    period = str(query.get("period") or "").strip()
    currency = str(query.get("currency") or "").strip().upper()
    as_of_raw = query.get("as_of")
    if not period or not currency:
        return 400, {"ok": False, "error": "MISSING_PERIOD_OR_CURRENCY"}
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        if not can_actor_view_entity(conn, actor_id, merchant_id, as_of_key=as_of_key):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        decimals = get_currency_decimals(conn, currency)
        z = quantize_money(ZERO, decimals)

        clauses = ["l.merchant_id = ?", "l.period = ?", "l.currency = ?"]
        params: list[Any] = [merchant_id, period, currency]
        if as_of_key is not None:
            clauses.append("l.recorded_at_key <= ?")
            params.append(as_of_key)

        rows = conn.execute(
            f"""
            SELECT l.*, o.tax_breakdown_json AS order_tax_breakdown_json
            FROM ledger_entries l
            LEFT JOIN orders o ON o.order_id = l.order_id
            WHERE {' AND '.join(clauses)}
            ORDER BY l.seq ASC
            """,
            params,
        ).fetchall()

        gross_customer_paid = z
        total_tax = z
        tax_by_cat: dict[str, Decimal] = {}
        vas_ex_tax = z
        vas_tax = z
        net_merchant_rev = z

        for r in rows:
            etype = r["entry_type"]
            net_merchant_rev += Decimal(r["merchant_delta"])
            if etype == "VALUE_ADDED_FEE":
                vas_ex_tax += Decimal(r["platform_delta"])
                vas_tax += Decimal(r["tax_delta"])
                continue
            gross_customer_paid += Decimal(r["customer_cash_delta"])
            total_tax += Decimal(r["tax_delta"])
            cat_json = r["category_tax_delta_json"] if "category_tax_delta_json" in r.keys() else "{}"
            cat_map = json.loads(cat_json or "{}")
            # 兼容 R1 老单（当时尚未记录 category_tax_delta_json）
            if not cat_map and etype in {"SETTLEMENT", "CANCEL_SETTLEMENT"} and r["order_tax_breakdown_json"]:
                cat_map = json.loads(r["order_tax_breakdown_json"] or "{}")
            for cat, val in cat_map.items():
                tax_by_cat[cat] = tax_by_cat.get(cat, z) + Decimal(str(val))

        return 200, {
            "ok": True,
            "merchant_id": merchant_id,
            "period": period,
            "currency": currency,
            "gross_customer_paid": fmt_money(gross_customer_paid, decimals),
            "total_tax": fmt_money(total_tax, decimals),
            "tax_by_category": {k: fmt_money(v, decimals) for k, v in sorted(tax_by_cat.items())},
            "value_added_fees_ex_tax": fmt_money(vas_ex_tax, decimals),
            "value_added_tax": fmt_money(vas_tax, decimals),
            "net_merchant_revenue": fmt_money(net_merchant_rev, decimals),
        }


# -------------------- #37 年度返点与累进佣金跨期追溯重算 --------------------
def recalculate_rebates(db_manager, payload: dict) -> tuple[int, dict]:
    recalc_id = str(payload.get("recalc_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    recalculated_at = payload.get("recalculated_at")
    try:
        year = int(payload.get("year"))
        if year < 1970 or year > 2100:
            return 400, {"ok": False, "error": "INVALID_YEAR"}
        recalc_key = iso_key(recalculated_at, "recalculated_at")
    except (ValidationError, ValueError, TypeError) as exc:
        return 400, {"ok": False, "error": str(exc)}

    if not recalc_id or not country:
        return 400, {"ok": False, "error": "INVALID_RECALC_PAYLOAD"}

    year_prefix = f"{year:04d}-"
    rec_period = period_of(recalculated_at)
    natural_period = max(f"{year:04d}-12", rec_period)

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT response_json FROM rebate_recalculations WHERE recalc_id = ?",
            (recalc_id,),
        ).fetchone()
        if existing:
            return 200, {**json.loads(existing["response_json"]), "duplicate": True}

        resolved_period = resolve_open_period(conn, country, natural_period, rec_period)

        ord_rows = conn.execute(
            """
            SELECT *
            FROM orders
            WHERE country = ?
              AND status = 'COMPLETED'
              AND period LIKE ?
            ORDER BY settled_at_key ASC, order_id ASC
            """,
            (country, f"{year_prefix}%"),
        ).fetchall()

        # 按最新 ASSUME_LIABILITIES 过户关系重新归集商家与代理
        # { (eff_merchant, currency): { "agent_id": ..., "by_month": { "YYYY-MM": [orders] } } }
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for o in ord_rows:
            eff_m, eff_a = get_assumed_liability_owner(
                conn, o["store_id"], recalc_key, o["merchant_id"], o["agent_id"], as_of_key=recalc_key
            )
            ccy = o["settlement_currency"] or o["order_currency"]
            g = groups.setdefault((eff_m, ccy), {"agent_id": eff_a, "by_month": {}})
            g["agent_id"] = eff_a
            mm = o["period"] or f"{year:04d}-12"
            g["by_month"].setdefault(mm, []).append(o)

        adjustments: list[dict[str, Any]] = []
        year_end_key = _month_end_key(f"{year:04d}-12")

        for (merchant_id, currency), g in sorted(groups.items()):
            decimals = get_currency_decimals(conn, currency)
            z = quantize_money(ZERO, decimals)
            agent_id = g["agent_id"]

            annual_gmv = ZERO
            target_p_comm = ZERO
            target_a_comm = ZERO
            charged_p_comm = ZERO
            charged_a_comm = ZERO

            for mm, m_orders in sorted(g["by_month"].items()):
                rep_store = m_orders[0]["store_id"]
                same_store = all(o["store_id"] == rep_store for o in m_orders)
                m_rule = resolve_effective_rule(
                    conn,
                    country,
                    merchant_id,
                    rep_store if same_store else None,
                    _month_end_key(mm),
                    as_of_key=recalc_key,
                )
                month_gmv = ZERO
                for o in m_orders:
                    orig_cb, orig_pc, orig_ac = _hydrate_r1_commissions(conn, o)
                    ref_cb = Decimal(o["refunded_comm_base_total"] or "0")
                    ref_pc = Decimal(o["refunded_plat_comm_total"] or "0")
                    ref_ac = Decimal(o["refunded_agent_comm_total"] or "0")
                    month_gmv += max(ZERO, orig_cb - ref_cb)
                    charged_p_comm += orig_pc - ref_pc
                    charged_a_comm += orig_ac - ref_ac

                annual_gmv += month_gmv
                if m_rule:
                    tp, ta = compute_progressive_commission(
                        m_rule.get("commission_tiers") or [],
                        ZERO,
                        month_gmv,
                        decimals,
                    )
                    target_p_comm += tp
                    target_a_comm += ta
                else:
                    target_p_comm += charged_p_comm
                    target_a_comm += charged_a_comm

            # 匹配全年最高达标返点档位
            y_rule = resolve_effective_rule(conn, country, merchant_id, None, year_end_key, as_of_key=recalc_key)
            rebate_rate = ZERO
            if y_rule:
                best_min = Decimal("-1")
                for rt in y_rule.get("annual_rebate_tiers") or []:
                    min_g = Decimal(str(rt.get("min_annual_gmv", "0")))
                    r_rate = Decimal(str(rt.get("rebate_rate", "0")))
                    if annual_gmv >= min_g and min_g > best_min:
                        best_min = min_g
                        rebate_rate = r_rate
            target_rebate = quantize_money(annual_gmv * rebate_rate, decimals)

            # 计入本年度已有全部 ADJUSTMENT（含月度 settle-brackets 与历史年度重算，确保严格幂等）
            adj_rows = conn.execute(
                """
                SELECT platform_delta, agent_delta
                FROM ledger_entries
                WHERE merchant_id = ?
                  AND currency = ?
                  AND entry_type = 'ADJUSTMENT'
                  AND origin_period LIKE ?
                """,
                (merchant_id, currency, f"{year_prefix}%"),
            ).fetchall()
            prior_adj_p = sum((Decimal(r["platform_delta"]) for r in adj_rows), ZERO)
            prior_adj_a = sum((Decimal(r["agent_delta"]) for r in adj_rows), ZERO)

            target_net_p = target_p_comm - target_rebate
            target_net_a = target_a_comm
            delta_p = target_net_p - (charged_p_comm + prior_adj_p)
            delta_a = target_net_a - (charged_a_comm + prior_adj_a)
            delta_m = -(delta_p + delta_a)

            if delta_p == ZERO and delta_a == ZERO:
                continue

            splits = {
                "customer_paid": fmt_money(z, decimals),
                "merchant_net": fmt_money(delta_m, decimals),
                "platform_net": fmt_money(delta_p, decimals),
                "agent_net": fmt_money(delta_a, decimals),
                "rider_net": fmt_money(z, decimals),
                "tax_amount": fmt_money(z, decimals),
            }
            append_ledger_entry(
                conn,
                order_id=f"{recalc_id}_{merchant_id}",
                entry_type="ADJUSTMENT",
                period=resolved_period,
                currency=currency,
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=None,
                splits=splits,
                occurred_at=str(recalculated_at),
                occurred_at_key=recalc_key,
                recorded_at=str(recalculated_at),
                recorded_at_key=recalc_key,
                explanation=(
                    f"Annual rebate/commission recalc {year} "
                    f"(gmv={fmt_money(annual_gmv, decimals)}, rebate_rate={format(rebate_rate, 'f')}, "
                    f"rebate={fmt_money(target_rebate, decimals)})"
                ),
                affects_pending=False,
                platform_comm_delta=fmt_money(delta_p, decimals),
                agent_comm_delta=fmt_money(delta_a, decimals),
                origin_period=f"{year:04d}-ANNUAL",
                country=country,
            )
            adjustments.append(
                {
                    "merchant_id": merchant_id,
                    "currency": currency,
                    "delta_merchant_net": fmt_money(delta_m, decimals),
                    "delta_platform_net": fmt_money(delta_p, decimals),
                    "delta_agent_net": fmt_money(delta_a, decimals),
                }
            )

        resp = {
            "ok": True,
            "recalc_id": recalc_id,
            "resolved_period": resolved_period,
            "adjustments": adjustments,
        }
        conn.execute(
            """
            INSERT INTO rebate_recalculations(recalc_id, country, year, recalculated_at, resolved_period, response_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (recalc_id, country, year, str(recalculated_at), resolved_period, json.dumps(resp, ensure_ascii=False)),
        )

    return 200, resp
