#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口（Round 3 终局：全部 #01–#38 共 38 个业务接口完整实现，支持 R1->R2->R3 在线无损平滑迁移）。

启动方式（契约固定，请勿更改命令行参数名）：
    python app.py --host 127.0.0.1 --port 18080 --db ./settle.db
"""
from __future__ import annotations

from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
import argparse
import json
import re
import sys
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from db import (  # noqa: E402
    DatabaseManager,
    FaultInjectedError,
    get_actor_id,
    get_total_queries,
    request_scope,
)
from domain import (  # noqa: E402
    can_actor_access_entity,
    can_actor_access_order,
    collect_descendants,
    find_active_rule,
    get_org_snapshot,
    get_store_status_at,
    lookup_fx_quote,
    resolve_effective_rule_for_order,
    resolve_liability_attribution_for_order,
    resolve_merchant_agent,
    resolve_store_ancestors,
)
from engine import (  # noqa: E402
    append_ledger_entry,
    apply_account_movement,
    apply_order_refund,
    compute_progressive_commission,
    ensure_account,
    get_currency_decimals,
    release_due_orders_for_scope,
    settle_order_cancellation,
    settle_order_completion,
    validate_and_apply_coupons_on_create,
)
from schema import init_or_migrate_schema  # noqa: E402
from treasury import (  # noqa: E402
    close_accounting_period,
    execute_store_transfer,
    export_audit_snapshot,
    get_periods_status,
    process_bank_return,
    recalculate_annual_rebates,
    reconcile_bank_statements,
    request_withdrawal,
)
from utils import (  # noqa: E402
    fmt_amt,
    fmt_rate,
    parse_iso,
    period_of,
    quantize_amt,
    to_dec,
)


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256


class SettlementApplication:
    """业务服务门面：组装各业务模块与数据库事务。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.init_schema()

    def init_schema(self) -> None:
        """初始化或在线平滑迁移数据库表结构与索引（严禁删表清空已有线上数据！）。"""
        with self.db.transaction() as conn:
            init_or_migrate_schema(conn)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    # -------------------- #01 组织节点注册与变更 --------------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        node_id = (payload.get("node_id") or "").strip()
        node_type = (payload.get("node_type") or "").strip().upper()
        parent_id = payload.get("parent_id")
        country = (payload.get("country") or "GLOBAL").strip()
        effective_from = payload.get("effective_from") or "2026-01-01T00:00:00Z"
        recorded_at = payload.get("recorded_at") or effective_from
        change_id = (payload.get("change_id") or f"CHG_{node_id}_{effective_from}_{recorded_at}").strip()
        metadata = payload.get("metadata") or {}

        if not node_id or node_type not in ("HQ", "AGENT", "MERCHANT", "STORE"):
            return 400, {"ok": False, "error": "INVALID_ORG_NODE"}

        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT change_id FROM org_changes WHERE change_id = ?",
                (change_id,),
            ).fetchone()
            if not existing:
                conn.execute(
                    """
                    INSERT INTO org_changes (
                        change_id, node_id, node_type, parent_id, country,
                        effective_from, recorded_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        change_id,
                        node_id,
                        node_type,
                        parent_id,
                        country,
                        effective_from,
                        recorded_at,
                        json.dumps(metadata, ensure_ascii=False),
                    ),
                )

            latest = conn.execute(
                """
                SELECT * FROM org_changes
                WHERE node_id = ?
                ORDER BY effective_from DESC, recorded_at DESC, rowid DESC
                LIMIT 1
                """,
                (node_id,),
            ).fetchone()
            if latest:
                conn.execute(
                    """
                    INSERT INTO org_nodes (
                        node_id, node_type, parent_id, country,
                        effective_from, recorded_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(node_id) DO UPDATE SET
                        node_type = excluded.node_type,
                        parent_id = excluded.parent_id,
                        country = excluded.country,
                        effective_from = excluded.effective_from,
                        recorded_at = excluded.recorded_at,
                        metadata_json = excluded.metadata_json
                    """,
                    (
                        latest["node_id"],
                        latest["node_type"],
                        latest["parent_id"],
                        latest["country"],
                        latest["effective_from"],
                        latest["recorded_at"],
                        latest["metadata_json"],
                    ),
                )

        return 200, {
            "ok": True,
            "node_id": node_id,
            "node_type": node_type,
            "parent_id": parent_id,
            "effective_from": effective_from,
        }

    # -------------------- #02 组织子树查询 --------------------
    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        as_of = query.get("as_of")
        conn = self.db.connect()
        try:
            nodes = get_org_snapshot(conn, as_of=as_of)
            target = nodes.get(org_id)
            if not target:
                return 404, {"ok": False, "error": "ORG_NOT_FOUND", "org_id": org_id}

            if not can_actor_access_entity(conn, actor_id, org_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            desc_ids, tree_children = collect_descendants(nodes, org_id)
            return 200, {
                "ok": True,
                "org_id": org_id,
                "node_type": target["node_type"],
                "descendant_ids": desc_ids,
                "children": tree_children,
            }
        finally:
            conn.close()

    # -------------------- #03 门店营业状态变更 --------------------
    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        status = (payload.get("status") or "").strip().upper()
        if status not in ("ACTIVE", "PAUSED", "CLOSED"):
            return 400, {"ok": False, "error": "INVALID_STORE_STATUS"}

        effective_from = payload.get("effective_from") or "2026-01-01T00:00:00Z"
        recorded_at = payload.get("recorded_at") or effective_from
        reason = payload.get("reason") or ""
        event_id = (payload.get("event_id") or f"ST_{store_id}_{effective_from}_{status}").strip()

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO store_status_events (
                    event_id, store_id, status, reason, effective_from, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (event_id, store_id, status, reason, effective_from, recorded_at),
            )

        return 200, {"ok": True, "store_id": store_id, "status": status}

    # -------------------- #04 骑手档案注册与更新 --------------------
    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        rider_id = (payload.get("rider_id") or "").strip()
        agent_id = (payload.get("agent_id") or "").strip()
        country = (payload.get("country") or "").strip()
        tier = (payload.get("tier") or "STANDARD").strip().upper()
        effective_from = payload.get("effective_from") or "2026-01-01T00:00:00Z"
        recorded_at = payload.get("recorded_at") or effective_from

        if not rider_id or tier not in ("STANDARD", "GOLD", "NEWBIE"):
            return 400, {"ok": False, "error": "INVALID_RIDER"}

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO rider_changes (
                    rider_id, agent_id, country, tier, effective_from, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (rider_id, agent_id, country, tier, effective_from, recorded_at),
            )
            conn.execute(
                """
                INSERT INTO riders (
                    rider_id, agent_id, country, tier, effective_from, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(rider_id) DO UPDATE SET
                    agent_id = excluded.agent_id,
                    country = excluded.country,
                    tier = excluded.tier,
                    effective_from = excluded.effective_from,
                    recorded_at = excluded.recorded_at
                """,
                (rider_id, agent_id, country, tier, effective_from, recorded_at),
            )

        return 200, {
            "ok": True,
            "rider_id": rider_id,
            "agent_id": agent_id,
            "tier": tier,
        }

    # -------------------- #05 国家清结算规则发布 --------------------
    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        rule_id = (payload.get("rule_id") or "").strip()
        country = (payload.get("country") or "").strip()
        settlement_currency = (payload.get("settlement_currency") or "EUR").strip()
        currency_decimals = int(payload.get("currency_decimals", 2))
        effective_from = payload.get("effective_from") or "2026-01-01T00:00:00Z"
        effective_to = payload.get("effective_to")
        published_at = payload.get("published_at") or effective_from
        tax_mode = (payload.get("tax_mode") or "INCLUSIVE").strip().upper()
        default_tax_rate = payload.get("default_tax_rate")
        if default_tax_rate is None:
            default_tax_rate = payload.get("tax_rate", "0.00")
        default_tax_rate = str(default_tax_rate)

        category_tax_rates = payload.get("category_tax_rates") or {}
        settlement_delay_days = int(payload.get("settlement_delay_days", 3))
        commission_tiers = payload.get("commission_tiers") or []
        annual_rebate_tiers = payload.get("annual_rebate_tiers") or []
        ext_config = payload.get("ext_config") or {}

        if not rule_id or not country:
            return 400, {"ok": False, "error": "INVALID_RULE"}

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO rules (
                    rule_id, country, settlement_currency, currency_decimals,
                    effective_from, effective_to, published_at, tax_mode,
                    default_tax_rate, category_tax_rates_json, settlement_delay_days,
                    commission_tiers_json, annual_rebate_tiers_json, ext_config_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rule_id,
                    country,
                    settlement_currency,
                    currency_decimals,
                    effective_from,
                    effective_to,
                    published_at,
                    tax_mode,
                    default_tax_rate,
                    json.dumps(category_tax_rates, ensure_ascii=False),
                    settlement_delay_days,
                    json.dumps(commission_tiers, ensure_ascii=False),
                    json.dumps(annual_rebate_tiers, ensure_ascii=False),
                    json.dumps(ext_config, ensure_ascii=False),
                ),
            )

        return 200, {"ok": True, "rule_id": rule_id}

    # -------------------- #06 查询当前命中规则 --------------------
    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        country = (query.get("country") or "").strip()
        at_time = (query.get("at") or "").strip()
        as_of = query.get("as_of")
        if not country or not at_time:
            return 400, {"ok": False, "error": "MISSING_PARAMS"}

        conn = self.db.connect()
        try:
            rule = find_active_rule(conn, country, at_time, as_of=as_of)
            if not rule:
                return 404, {"ok": False, "error": "RULE_NOT_FOUND"}
            return 200, {
                "ok": True,
                "rule_id": rule["rule_id"],
                "country": rule["country"],
                "settlement_currency": rule["settlement_currency"],
                "currency_decimals": rule["currency_decimals"],
                "tax_mode": rule["tax_mode"],
            }
        finally:
            conn.close()

    # -------------------- #07 创建订单 --------------------
    def create_order(self, payload: dict) -> tuple[int, dict]:
        order_id = (payload.get("order_id") or "").strip()
        event_id = (payload.get("event_id") or f"CREATE_{order_id}").strip()
        channel = (payload.get("channel") or "APP").strip()
        country = (payload.get("country") or "").strip()
        store_id = (payload.get("store_id") or "").strip()
        rider_id = payload.get("rider_id")
        order_currency = (payload.get("order_currency") or "EUR").strip().upper()
        lines = payload.get("lines") or []
        tax_charged = payload.get("tax_charged")
        coupons = payload.get("coupons") or []
        delivery_pricing = payload.get("delivery_pricing") or {}
        customer_paid = payload.get("customer_paid")
        fx_rate = payload.get("fx_rate")
        ordered_at = payload.get("ordered_at") or "2026-01-01T00:00:00Z"
        recorded_at = payload.get("recorded_at") or ordered_at

        if not order_id or not store_id or not lines:
            return 400, {"ok": False, "error": "INVALID_ORDER_PAYLOAD"}

        try:
            if customer_paid is not None and to_dec(customer_paid) < 0:
                return 400, {"ok": False, "error": "NEGATIVE_CUSTOMER_PAID"}
            if fx_rate is not None and to_dec(fx_rate) <= 0:
                return 400, {"ok": False, "error": "INVALID_FX_RATE"}
            for ln in lines:
                up = to_dec(ln.get("unit_price", "0"))
                qty = to_dec(ln.get("qty", "1"))
                if up < 0 or qty <= 0:
                    return 400, {"ok": False, "error": "INVALID_LINE_AMOUNT"}
            for k in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
                if delivery_pricing.get(k) is not None and to_dec(delivery_pricing.get(k)) < 0:
                    return 400, {"ok": False, "error": "NEGATIVE_DELIVERY_FEE"}
        except Exception as e:
            return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}

        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if existing and existing["status"] != "PENDING_CREATE":
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": existing["status"],
                }

            st_status = get_store_status_at(conn, store_id, at_time=ordered_at)
            if st_status != "ACTIVE":
                return 409, {
                    "ok": False,
                    "error": "STORE_NOT_ACTIVE",
                    "store_id": store_id,
                    "store_status": st_status,
                }

            merch_id, agent_id, st_country = resolve_store_ancestors(conn, store_id, at_time=ordered_at)
            eff_country = country or st_country or "DE"

            rule = find_active_rule(conn, eff_country, ordered_at)
            ccy = (rule["settlement_currency"] if rule else order_currency).strip().upper()
            decimals = int(rule["currency_decimals"]) if rule else 2
            rule_id_used = rule["rule_id"] if rule else None
            delay_days = int(rule["settlement_delay_days"]) if rule else 3

            # 跨境订单汇率锁定：当 order_currency != settlement_currency 且未显式传 fx_rate 时，自动查询最新中间牌价 rate
            if fx_rate is not None and str(fx_rate).strip() != "":
                fx_dec = to_dec(fx_rate)
            elif order_currency == ccy:
                fx_dec = Decimal("1")
            else:
                qt = lookup_fx_quote(conn, order_currency, ccy, ordered_at[:10])
                if not qt:
                    return 409, {
                        "ok": False,
                        "error": "FX_RATE_NOT_CONFIGURED",
                        "base": order_currency,
                        "quote": ccy,
                    }
                fx_dec = qt["rate_decimal"]

            ok_cpn, cpn_status, cpn_err, norm_coupons = validate_and_apply_coupons_on_create(
                conn,
                order_id=order_id,
                country=eff_country,
                lines=lines,
                coupons_input=coupons,
                fx_rate=fx_dec,
                decimals=decimals,
                ordered_at=ordered_at,
                recorded_at=recorded_at,
            )
            if not ok_cpn:
                return cpn_status, cpn_err

            if not existing:
                conn.execute(
                    """
                    INSERT INTO orders (
                        order_id, create_event_id, channel, country, store_id,
                        merchant_id_occ, agent_id_occ, rider_id, order_currency,
                        settlement_currency, currency_decimals, fx_rate, rule_id_used,
                        status, funds_stage, ordered_at, created_recorded_at,
                        lines_json, tax_charged, coupons_json, delivery_pricing_json,
                        customer_paid, settlement_delay_days
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'NONE', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        event_id,
                        channel,
                        eff_country,
                        store_id,
                        merch_id,
                        agent_id,
                        rider_id,
                        order_currency,
                        ccy,
                        decimals,
                        fmt_rate(fx_dec, 4),
                        rule_id_used,
                        ordered_at,
                        recorded_at,
                        json.dumps(lines, ensure_ascii=False),
                        str(tax_charged) if tax_charged is not None else None,
                        json.dumps(norm_coupons, ensure_ascii=False),
                        json.dumps(delivery_pricing, ensure_ascii=False),
                        str(customer_paid) if customer_paid is not None else None,
                        delay_days,
                    ),
                )
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": False,
                    "status": "CREATED",
                }
            else:
                conn.execute(
                    """
                    UPDATE orders
                    SET create_event_id = ?,
                        channel = ?,
                        country = ?,
                        store_id = ?,
                        merchant_id_occ = ?,
                        agent_id_occ = ?,
                        rider_id = COALESCE(rider_id, ?),
                        order_currency = ?,
                        settlement_currency = ?,
                        currency_decimals = ?,
                        fx_rate = ?,
                        rule_id_used = ?,
                        status = 'CREATED',
                        ordered_at = ?,
                        created_recorded_at = ?,
                        lines_json = ?,
                        tax_charged = ?,
                        coupons_json = ?,
                        delivery_pricing_json = ?,
                        customer_paid = ?,
                        settlement_delay_days = ?
                    WHERE order_id = ?
                    """,
                    (
                        event_id,
                        channel,
                        eff_country,
                        store_id,
                        merch_id,
                        agent_id,
                        rider_id,
                        order_currency,
                        ccy,
                        decimals,
                        fmt_rate(fx_dec, 4),
                        rule_id_used,
                        ordered_at,
                        recorded_at,
                        json.dumps(lines, ensure_ascii=False),
                        str(tax_charged) if tax_charged is not None else None,
                        json.dumps(norm_coupons, ensure_ascii=False),
                        json.dumps(delivery_pricing, ensure_ascii=False),
                        str(customer_paid) if customer_paid is not None else None,
                        delay_days,
                        order_id,
                    ),
                )
                updated_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()

                if updated_row["pending_complete_json"]:
                    pc = json.loads(updated_row["pending_complete_json"])
                    res = settle_order_completion(
                        conn,
                        updated_row,
                        rider_id=pc.get("rider_id") or rider_id,
                        completed_at=pc["completed_at"],
                        recorded_at=pc["recorded_at"],
                        complete_event_id=pc["event_id"],
                    )
                    return 200, res

                if updated_row["pending_cancel_json"]:
                    pcan = json.loads(updated_row["pending_cancel_json"])
                    res = settle_order_cancellation(
                        conn,
                        updated_row,
                        stage=pcan["stage"],
                        fault_party=pcan["fault_party"],
                        cancelled_at=pcan["cancelled_at"],
                        recorded_at=pcan["recorded_at"],
                        cancel_event_id=pcan["event_id"],
                    )
                    return 200, res

                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": False,
                    "status": "CREATED",
                }

    # -------------------- #08 订单完单履约结算 --------------------
    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = (payload.get("event_id") or f"CMP_{order_id}").strip()
        rider_id = payload.get("rider_id")
        completed_at = payload.get("completed_at") or "2026-01-01T00:00:00Z"
        recorded_at = payload.get("recorded_at") or completed_at

        with self.db.transaction() as conn:
            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not order_row:
                pending_data = {
                    "event_id": event_id,
                    "rider_id": rider_id,
                    "completed_at": completed_at,
                    "recorded_at": recorded_at,
                }
                conn.execute(
                    """
                    INSERT INTO orders (
                        order_id, complete_event_id, rider_id, status, funds_stage,
                        completed_at, completed_recorded_at, pending_complete_json
                    ) VALUES (?, ?, ?, 'PENDING_CREATE', 'NONE', ?, ?, ?)
                    """,
                    (
                        order_id,
                        event_id,
                        rider_id,
                        completed_at,
                        recorded_at,
                        json.dumps(pending_data, ensure_ascii=False),
                    ),
                )
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": False,
                    "status": "PENDING_CREATE",
                }

            st = order_row["status"]
            if st == "COMPLETED":
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "COMPLETED",
                    "settlement_currency": order_row["settlement_currency"],
                    "splits": json.loads(order_row["net_splits_json"] or "{}"),
                }
            if st == "CANCELLED":
                return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED", "order_id": order_id}
            if st == "PENDING_CREATE":
                if order_row["pending_cancel_json"]:
                    return 409, {"ok": False, "error": "ORDER_PENDING_CANCEL", "order_id": order_id}
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "PENDING_CREATE",
                }

            res = settle_order_completion(
                conn,
                order_row,
                rider_id=rider_id,
                completed_at=completed_at,
                recorded_at=recorded_at,
                complete_event_id=event_id,
            )
            return 200, res

    # -------------------- #09 订单取消与违约餐损结算 --------------------
    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = (payload.get("event_id") or f"CAN_{order_id}").strip()
        stage = (payload.get("stage") or "BEFORE_ACCEPT").strip().upper()
        fault_party = (payload.get("fault_party") or "CUSTOMER").strip().upper()
        cancelled_at = payload.get("cancelled_at") or "2026-01-01T00:00:00Z"
        recorded_at = payload.get("recorded_at") or cancelled_at

        if stage not in ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"):
            return 400, {"ok": False, "error": "INVALID_CANCEL_STAGE"}
        if fault_party not in ("CUSTOMER", "MERCHANT", "PLATFORM"):
            return 400, {"ok": False, "error": "INVALID_FAULT_PARTY"}

        with self.db.transaction() as conn:
            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not order_row:
                pending_data = {
                    "event_id": event_id,
                    "stage": stage,
                    "fault_party": fault_party,
                    "cancelled_at": cancelled_at,
                    "recorded_at": recorded_at,
                }
                conn.execute(
                    """
                    INSERT INTO orders (
                        order_id, cancel_event_id, status, funds_stage,
                        cancelled_at, cancelled_recorded_at, cancel_stage,
                        cancel_fault_party, pending_cancel_json
                    ) VALUES (?, ?, 'PENDING_CREATE', 'NONE', ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        event_id,
                        cancelled_at,
                        recorded_at,
                        stage,
                        fault_party,
                        json.dumps(pending_data, ensure_ascii=False),
                    ),
                )
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": False,
                    "status": "PENDING_CREATE",
                }

            st = order_row["status"]
            if st == "CANCELLED":
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "CANCELLED",
                    "settlement_currency": order_row["settlement_currency"],
                    "splits": json.loads(order_row["net_splits_json"] or "{}"),
                }
            if st == "COMPLETED":
                return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED", "order_id": order_id}
            if st == "PENDING_CREATE":
                if order_row["pending_complete_json"]:
                    return 409, {"ok": False, "error": "ORDER_PENDING_COMPLETE", "order_id": order_id}
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "PENDING_CREATE",
                }

            res = settle_order_cancellation(
                conn,
                order_row,
                stage=stage,
                fault_party=fault_party,
                cancelled_at=cancelled_at,
                recorded_at=recorded_at,
                cancel_event_id=event_id,
            )
            return 200, res

    # -------------------- #10 担保期满待结算资金释放 --------------------
    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        release_id = (payload.get("release_id") or "").strip()
        country = (payload.get("country") or "").strip()
        release_until = (payload.get("release_until") or "").strip()
        recorded_at = payload.get("recorded_at") or release_until

        if not release_id or not release_until:
            return 400, {"ok": False, "error": "MISSING_RELEASE_PARAMS"}

        if parse_iso(release_until) is None:
            return 400, {"ok": False, "error": "INVALID_RELEASE_UNTIL"}

        with self.db.transaction() as conn:
            existing_rel = conn.execute(
                "SELECT * FROM settlement_releases WHERE release_id = ?",
                (release_id,),
            ).fetchone()
            if existing_rel:
                return 200, {
                    "ok": True,
                    "release_id": release_id,
                    "duplicate": True,
                    "released_orders_count": int(existing_rel["released_orders_count"]),
                }

            released_ids = release_due_orders_for_scope(
                conn,
                release_until=release_until,
                recorded_at=recorded_at,
                release_id=release_id,
                country=country or None,
            )

            conn.execute(
                """
                INSERT INTO settlement_releases (
                    release_id, country, release_until, recorded_at,
                    released_orders_count, released_order_ids_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    release_id,
                    country,
                    release_until,
                    recorded_at,
                    len(released_ids),
                    json.dumps(released_ids, ensure_ascii=False),
                ),
            )

        return 200, {
            "ok": True,
            "release_id": release_id,
            "released_orders_count": len(released_ids),
        }

    # -------------------- #11 实体多资金池账户查询 --------------------
    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        currency = (query.get("currency") or "EUR").strip()
        as_of = query.get("as_of")

        conn = self.db.connect()
        try:
            if not can_actor_access_entity(conn, actor_id, entity_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            decimals = get_currency_decimals(conn, currency)

            if not as_of:
                row = conn.execute(
                    "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
                    (entity_id, currency),
                ).fetchone()
                if not row:
                    z = fmt_amt(Decimal("0"), decimals)
                    return 200, {
                        "ok": True,
                        "entity_id": entity_id,
                        "currency": currency,
                        "as_of": None,
                        "pending_balance": z,
                        "settled_balance": z,
                        "frozen_balance": z,
                        "debt_balance": z,
                        "withdrawn_total": z,
                        "pending_withdrawal": z,
                        "available_balance": z,
                    }
                pend = to_dec(row["pending_balance"])
                sett = to_dec(row["settled_balance"])
                froz = to_dec(row["frozen_balance"])
                debt = to_dec(row["debt_balance"])
                withd = to_dec(row["withdrawn_total"])
                pend_wd = to_dec(row["pending_withdrawal"])
            else:
                movs = conn.execute(
                    """
                    SELECT * FROM account_movements
                    WHERE entity_id = ? AND currency = ?
                      AND occurred_at <= ? AND recorded_at <= ?
                    ORDER BY movement_id ASC
                    """,
                    (entity_id, currency, as_of, as_of),
                ).fetchall()
                pend = Decimal("0")
                sett = Decimal("0")
                froz = Decimal("0")
                debt = Decimal("0")
                withd = Decimal("0")
                pend_wd = Decimal("0")
                for m in movs:
                    pend += to_dec(m["pending_delta"])
                    sett += to_dec(m["settled_delta"])
                    froz += to_dec(m["frozen_delta"])
                    debt += to_dec(m["debt_delta"])
                    withd += to_dec(m["withdrawn_delta"])
                    pend_wd += to_dec(m["pending_withdrawal_delta"])

            avail = sett - froz - debt - pend_wd
            if avail < Decimal("0"):
                avail = Decimal("0")

            return 200, {
                "ok": True,
                "entity_id": entity_id,
                "currency": currency,
                "as_of": as_of,
                "pending_balance": fmt_amt(pend, decimals),
                "settled_balance": fmt_amt(sett, decimals),
                "frozen_balance": fmt_amt(froz, decimals),
                "debt_balance": fmt_amt(debt, decimals),
                "withdrawn_total": fmt_amt(withd, decimals),
                "pending_withdrawal": fmt_amt(pend_wd, decimals),
                "available_balance": fmt_amt(avail, decimals),
            }
        finally:
            conn.close()

    # -------------------- #12 单笔订单拆解与账本解释 --------------------
    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        as_of = query.get("as_of")

        conn = self.db.connect()
        try:
            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not order_row:
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND", "order_id": order_id}

            if not can_actor_access_order(conn, actor_id, order_row, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            store_id = order_row["store_id"]
            merch_occ = order_row["merchant_id_occ"]
            agent_occ = order_row["agent_id_occ"]
            curr_merch, curr_agent, _ = resolve_store_ancestors(conn, store_id, as_of=as_of)

            if as_of:
                le_rows = conn.execute(
                    """
                    SELECT * FROM ledger_entries
                    WHERE order_id = ? AND occurred_at <= ? AND recorded_at <= ?
                    ORDER BY seq_id ASC
                    """,
                    (order_id, as_of, as_of),
                ).fetchall()
            else:
                le_rows = conn.execute(
                    """
                    SELECT * FROM ledger_entries
                    WHERE order_id = ?
                    ORDER BY seq_id ASC
                    """,
                    (order_id,),
                ).fetchall()

            ledger_list = []
            for r in le_rows:
                ledger_list.append({
                    "entry_id": r["entry_id"],
                    "order_id": r["order_id"],
                    "entry_type": r["entry_type"],
                    "period": r["period"],
                    "currency": r["currency"],
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "rider_id": r["rider_id"],
                    "merchant_delta": r["merchant_delta"],
                    "platform_delta": r["platform_delta"],
                    "agent_delta": r["agent_delta"],
                    "rider_delta": r["rider_delta"],
                    "tax_delta": r["tax_delta"],
                    "customer_cash_delta": r["customer_cash_delta"],
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                    "explanation": r["explanation"],
                })

            ccy = order_row["settlement_currency"] or order_row["order_currency"] or "EUR"
            decimals = int(order_row["currency_decimals"] or 2)
            fx_used = fmt_rate(order_row["fx_rate"] or "1.0000", 4)
            tax_breakdown = json.loads(order_row["tax_breakdown_json"] or "{}")
            net_splits = json.loads(order_row["net_splits_json"] or "{}")

            if le_rows:
                m_sum = sum((to_dec(x["merchant_delta"]) for x in ledger_list), Decimal("0"))
                p_sum = sum((to_dec(x["platform_delta"]) for x in ledger_list), Decimal("0"))
                a_sum = sum((to_dec(x["agent_delta"]) for x in ledger_list), Decimal("0"))
                r_sum = sum((to_dec(x["rider_delta"]) for x in ledger_list), Decimal("0"))
                t_sum = sum((to_dec(x["tax_delta"]) for x in ledger_list), Decimal("0"))
                c_sum = sum((to_dec(x["customer_cash_delta"]) for x in ledger_list), Decimal("0"))
                net_splits = {
                    "customer_paid": fmt_amt(c_sum, decimals),
                    "merchant_net": fmt_amt(m_sum, decimals),
                    "platform_net": fmt_amt(p_sum, decimals),
                    "agent_net": fmt_amt(a_sum, decimals),
                    "rider_net": fmt_amt(r_sum, decimals),
                    "tax_amount": fmt_amt(t_sum, decimals),
                }

            funds_stage = order_row["funds_stage"]
            if as_of and funds_stage == "RELEASED":
                rel_at = order_row["released_at"]
                rel_rec = order_row["released_recorded_at"]
                if (rel_at and rel_at > as_of) or (rel_rec and rel_rec > as_of):
                    funds_stage = "PENDING"

            return 200, {
                "ok": True,
                "order_id": order_id,
                "status": order_row["status"],
                "funds_stage": funds_stage,
                "as_of": as_of,
                "settlement_currency": ccy,
                "fx_rate_used": fx_used,
                "rule_id_used": order_row["rule_id_used"],
                "attribution": {
                    "store_id": store_id,
                    "merchant_id_at_occurrence": merch_occ,
                    "agent_id_at_occurrence": agent_occ,
                    "current_merchant_id": curr_merch or merch_occ,
                    "current_agent_id": curr_agent or agent_occ,
                },
                "tax_breakdown": tax_breakdown,
                "net_splits": net_splits,
                "ledger_entries": ledger_list,
            }
        finally:
            conn.close()

    # =========================================================================
    # Round 2 业务接口（#13–#28）
    # =========================================================================

    # -------------------- #13 创建或更新联合营销活动池 --------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        campaign_id = (payload.get("campaign_id") or "").strip()
        country = (payload.get("country") or "DE").strip()
        currency = (payload.get("currency") or "EUR").strip()
        budget_cap_raw = payload.get("budget_cap", "0")
        p_ratio = to_dec(payload.get("platform_ratio"), "0")
        a_ratio = to_dec(payload.get("agent_ratio"), "0")
        m_ratio = to_dec(payload.get("merchant_ratio"), "0")
        min_order_amount = payload.get("min_order_amount", "0")
        allowed_categories = payload.get("allowed_categories") or []
        effective_from = payload.get("effective_from") or "2026-01-01T00:00:00Z"
        effective_to = payload.get("effective_to")
        recorded_at = payload.get("recorded_at") or effective_from

        if not campaign_id:
            return 400, {"ok": False, "error": "MISSING_CAMPAIGN_ID"}

        budget_cap = to_dec(budget_cap_raw)
        if budget_cap < Decimal("0"):
            return 400, {"ok": False, "error": "NEGATIVE_BUDGET_CAP"}

        ratio_sum = p_ratio + a_ratio + m_ratio
        if abs(ratio_sum - Decimal("1")) > Decimal("0.0001"):
            return 400, {"ok": False, "error": "INVALID_CAMPAIGN_RATIOS"}

        with self.db.transaction() as conn:
            decimals = get_currency_decimals(conn, currency)
            existing = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE campaigns
                    SET country = ?,
                        currency = ?,
                        budget_cap = ?,
                        platform_ratio = ?,
                        agent_ratio = ?,
                        merchant_ratio = ?,
                        min_order_amount = ?,
                        allowed_categories_json = ?,
                        effective_from = ?,
                        effective_to = ?,
                        recorded_at = ?
                    WHERE campaign_id = ?
                    """,
                    (
                        country,
                        currency,
                        fmt_amt(budget_cap, decimals),
                        str(p_ratio),
                        str(a_ratio),
                        str(m_ratio),
                        fmt_amt(min_order_amount, decimals),
                        json.dumps(allowed_categories, ensure_ascii=False),
                        effective_from,
                        effective_to,
                        recorded_at,
                        campaign_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO campaigns (
                        campaign_id, country, currency, budget_cap, budget_used, orders_count,
                        platform_ratio, agent_ratio, merchant_ratio, min_order_amount,
                        allowed_categories_json, effective_from, effective_to, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        campaign_id,
                        country,
                        currency,
                        fmt_amt(budget_cap, decimals),
                        fmt_amt(Decimal("0"), decimals),
                        str(p_ratio),
                        str(a_ratio),
                        str(m_ratio),
                        fmt_amt(min_order_amount, decimals),
                        json.dumps(allowed_categories, ensure_ascii=False),
                        effective_from,
                        effective_to,
                        recorded_at,
                    ),
                )

        return 200, {
            "ok": True,
            "campaign_id": campaign_id,
            "budget_cap": fmt_amt(budget_cap, decimals),
        }

    # -------------------- #14 查询营销活动预算状态 --------------------
    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        conn = self.db.connect()
        try:
            row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if not row:
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
            if as_of and row["recorded_at"] > as_of:
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND_AT_AS_OF"}

            ccy = row["currency"]
            decimals = get_currency_decimals(conn, ccy)
            cap = to_dec(row["budget_cap"])

            if not as_of:
                used = to_dec(row["budget_used"])
                cnt = int(row["orders_count"])
            else:
                usages = conn.execute(
                    """
                    SELECT subsidy_delta, order_count_delta
                    FROM campaign_usages
                    WHERE campaign_id = ? AND occurred_at <= ? AND recorded_at <= ?
                    """,
                    (campaign_id, as_of, as_of),
                ).fetchall()
                used = sum((to_dec(u["subsidy_delta"]) for u in usages), Decimal("0"))
                cnt = sum((int(u["order_count_delta"]) for u in usages), 0)

            rem = max(Decimal("0"), cap - used)
            return 200, {
                "ok": True,
                "campaign_id": campaign_id,
                "currency": ccy,
                "budget_cap": fmt_amt(cap, decimals),
                "budget_used": fmt_amt(used, decimals),
                "budget_remaining": fmt_amt(rem, decimals),
                "orders_count": max(0, cnt),
            }
        finally:
            conn.close()

    # -------------------- #15 发放绑定单次优惠券 --------------------
    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        coupon_id = (payload.get("coupon_id") or "").strip()
        campaign_id = (payload.get("campaign_id") or "").strip()
        discount_amount = payload.get("discount_amount", "0")
        user_id = payload.get("user_id")
        expires_at = payload.get("expires_at")
        recorded_at = payload.get("recorded_at") or "2026-01-01T00:00:00Z"

        if not coupon_id or not campaign_id:
            return 400, {"ok": False, "error": "MISSING_COUPON_OR_CAMPAIGN"}
        if to_dec(discount_amount) <= Decimal("0"):
            return 400, {"ok": False, "error": "INVALID_DISCOUNT_AMOUNT"}

        with self.db.transaction() as conn:
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if not camp:
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
            decimals = get_currency_decimals(conn, camp["currency"])

            existing = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "coupon_id": coupon_id,
                    "campaign_id": existing["campaign_id"],
                    "status": existing["status"],
                }

            conn.execute(
                """
                INSERT INTO coupons (
                    coupon_id, campaign_id, discount_amount, user_id,
                    status, expires_at, recorded_at
                ) VALUES (?, ?, ?, ?, 'ISSUED', ?, ?)
                """,
                (
                    coupon_id,
                    campaign_id,
                    fmt_amt(discount_amount, decimals),
                    user_id,
                    expires_at,
                    recorded_at,
                ),
            )

        return 200, {
            "ok": True,
            "coupon_id": coupon_id,
            "campaign_id": campaign_id,
            "status": "ISSUED",
        }

    # -------------------- #16 商家/门店专属协议覆盖 --------------------
    def override_contract(self, payload: dict) -> tuple[int, dict]:
        contract_id = (payload.get("contract_id") or "").strip()
        target_id = (payload.get("target_id") or "").strip()
        target_type = (payload.get("target_type") or "MERCHANT").strip().upper()
        commission_tiers = payload.get("commission_tiers") or []
        delay_days = payload.get("settlement_delay_days")
        effective_from = payload.get("effective_from") or "2026-01-01T00:00:00Z"
        effective_to = payload.get("effective_to")
        recorded_at = payload.get("recorded_at") or effective_from

        if not contract_id or not target_id or target_type not in ("MERCHANT", "STORE"):
            return 400, {"ok": False, "error": "INVALID_CONTRACT_OVERRIDE"}

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO contract_overrides (
                    contract_id, target_id, target_type, commission_tiers_json,
                    settlement_delay_days, effective_from, effective_to, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    contract_id,
                    target_id,
                    target_type,
                    json.dumps(commission_tiers, ensure_ascii=False),
                    int(delay_days) if delay_days is not None else None,
                    effective_from,
                    effective_to,
                    recorded_at,
                ),
            )

        return 200, {
            "ok": True,
            "contract_id": contract_id,
            "target_id": target_id,
        }

    # -------------------- #17 订单售后部分/全额退款 --------------------
    def refund_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        refund_id = (payload.get("refund_id") or "").strip()
        event_id = (payload.get("event_id") or f"REF_{refund_id}").strip()
        reason = (payload.get("reason") or "FOOD_QUALITY").strip().upper()
        refunded_at = payload.get("refunded_at") or "2026-01-01T00:00:00Z"
        recorded_at = payload.get("recorded_at") or refunded_at

        if not refund_id or reason not in ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"):
            return 400, {"ok": False, "error": "INVALID_REFUND_PARAMS"}

        with self.db.transaction() as conn:
            existing_ref = conn.execute("SELECT * FROM order_refunds WHERE refund_id = ?", (refund_id,)).fetchone()
            if existing_ref and existing_ref["status"] == "APPLIED":
                return 200, {
                    "ok": True,
                    "refund_id": refund_id,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "APPLIED",
                }

            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not order_row or order_row["status"] in ("CREATED", "PENDING_CREATE"):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO order_refunds (
                        refund_id, event_id, order_id, reason, status,
                        line_refunds_json, refund_items_amount, refund_delivery_amount,
                        refund_tax_amount, total_refund_to_customer, fx_rate,
                        refunded_at, recorded_at, payload_json
                    ) VALUES (?, ?, ?, ?, 'PENDING_ORDER', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        refund_id,
                        event_id,
                        order_id,
                        reason,
                        json.dumps(payload.get("line_refunds") or [], ensure_ascii=False),
                        str(payload.get("refund_items_amount")) if payload.get("refund_items_amount") is not None else None,
                        str(payload.get("refund_delivery_amount") or "0"),
                        str(payload.get("refund_tax_amount")) if payload.get("refund_tax_amount") is not None else None,
                        str(payload.get("total_refund_to_customer") or "0"),
                        str(payload.get("fx_rate")) if payload.get("fx_rate") is not None else None,
                        refunded_at,
                        recorded_at,
                        json.dumps(payload, ensure_ascii=False),
                    ),
                )
                return 202, {
                    "ok": True,
                    "refund_id": refund_id,
                    "order_id": order_id,
                    "duplicate": bool(existing_ref),
                    "status": "PENDING_ORDER",
                }

            if order_row["status"] != "COMPLETED":
                return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED", "status": order_row["status"]}

            return apply_order_refund(conn, order_row, payload)

    # -------------------- #18 查询订单历史退款列表 --------------------
    def list_order_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        as_of = query.get("as_of")
        conn = self.db.connect()
        try:
            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order_row and not can_actor_access_order(conn, actor_id, order_row, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            decimals = int(order_row["currency_decimals"]) if order_row else 2

            if as_of:
                rows = conn.execute(
                    """
                    SELECT * FROM order_refunds
                    WHERE order_id = ? AND refunded_at <= ? AND recorded_at <= ?
                    ORDER BY refunded_at ASC, recorded_at ASC, rowid ASC
                    """,
                    (order_id, as_of, as_of),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM order_refunds
                    WHERE order_id = ?
                    ORDER BY refunded_at ASC, recorded_at ASC, rowid ASC
                    """,
                    (order_id,),
                ).fetchall()

            refunds_list = []
            tot_ref = Decimal("0")
            for r in rows:
                amt = to_dec(r["total_refund_to_customer"])
                if r["status"] == "APPLIED":
                    tot_ref += amt
                refunds_list.append({
                    "refund_id": r["refund_id"],
                    "reason": r["reason"],
                    "total_refund_to_customer": fmt_amt(amt, decimals),
                    "status": r["status"],
                    "refunded_at": r["refunded_at"],
                })

            return 200, {
                "ok": True,
                "order_id": order_id,
                "refund_count": len(refunds_list),
                "refunded_total": fmt_amt(tot_ref, decimals),
                "refunds": refunds_list,
            }
        finally:
            conn.close()

    # -------------------- #19 已完单追加骑手补贴 --------------------
    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        adjustment_id = (payload.get("adjustment_id") or "").strip()
        extra_raw = payload.get("extra_rider_payout", "0")
        p_ratio = to_dec(payload.get("platform_share_ratio"), "1")
        a_ratio = to_dec(payload.get("agent_share_ratio"), "0")
        reason = payload.get("reason") or "Delivery subsidy adjustment"
        occurred_at = payload.get("occurred_at") or "2026-01-01T00:00:00Z"
        recorded_at = payload.get("recorded_at") or occurred_at

        if not adjustment_id or to_dec(extra_raw) <= Decimal("0"):
            return 400, {"ok": False, "error": "INVALID_ADJUSTMENT"}

        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM delivery_adjustments WHERE adjustment_id = ?",
                (adjustment_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "adjustment_id": adjustment_id,
                    "order_id": order_id,
                    "duplicate": True,
                }

            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not order_row or order_row["status"] != "COMPLETED":
                return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

            ccy = order_row["settlement_currency"] or "EUR"
            decimals = int(order_row["currency_decimals"] or 2)
            extra = quantize_amt(extra_raw, decimals)

            p_share = quantize_amt(extra * p_ratio, decimals)
            a_share = quantize_amt(extra - p_share, decimals)

            r_delta = extra
            p_delta = -p_share
            a_delta = -a_share
            z = quantize_amt(Decimal("0"), decimals)

            liab_m, liab_a = resolve_liability_attribution_for_order(conn, order_row, occurred_at)

            append_ledger_entry(
                conn=conn,
                order_id=order_id,
                ref_id=adjustment_id,
                entry_type="DELIVERY_ADJUSTMENT",
                period=period_of(occurred_at),
                country=order_row["country"],
                currency=ccy,
                decimals=decimals,
                store_id=order_row["store_id"],
                merchant_id=liab_m,
                agent_id=liab_a,
                rider_id=order_row["rider_id"],
                merchant_delta=z,
                platform_delta=p_delta,
                agent_delta=a_delta,
                rider_delta=r_delta,
                tax_delta=z,
                customer_cash_delta=z,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
                explanation=f"Delivery adjustment: {reason}",
            )

            is_released = (order_row["funds_stage"] == "RELEASED")
            if is_released:
                apply_account_movement(
                    conn, order_row["rider_id"], ccy, decimals, "DELIVERY_ADJUSTMENT",
                    occurred_at, recorded_at, order_id=order_id, ref_id=adjustment_id,
                    settled_delta=r_delta,
                )
                apply_account_movement(
                    conn, liab_a, ccy, decimals, "DELIVERY_ADJUSTMENT",
                    occurred_at, recorded_at, order_id=order_id, ref_id=adjustment_id,
                    settled_delta=a_delta,
                )
            else:
                apply_account_movement(
                    conn, order_row["rider_id"], ccy, decimals, "DELIVERY_ADJUSTMENT",
                    occurred_at, recorded_at, order_id=order_id, ref_id=adjustment_id,
                    pending_delta=r_delta,
                )
                apply_account_movement(
                    conn, liab_a, ccy, decimals, "DELIVERY_ADJUSTMENT",
                    occurred_at, recorded_at, order_id=order_id, ref_id=adjustment_id,
                    pending_delta=a_delta,
                )
            apply_account_movement(
                conn, "HQ", ccy, decimals, "DELIVERY_ADJUSTMENT",
                occurred_at, recorded_at, order_id=order_id, ref_id=adjustment_id,
                settled_delta=p_delta,
            )

            cur_splits = json.loads(order_row["net_splits_json"] or "{}")
            cur_splits["platform_net"] = fmt_amt(to_dec(cur_splits.get("platform_net", "0")) + p_delta, decimals)
            cur_splits["agent_net"] = fmt_amt(to_dec(cur_splits.get("agent_net", "0")) + a_delta, decimals)
            cur_splits["rider_net"] = fmt_amt(to_dec(cur_splits.get("rider_net", "0")) + r_delta, decimals)

            conn.execute(
                "UPDATE orders SET net_splits_json = ? WHERE order_id = ?",
                (json.dumps(cur_splits, ensure_ascii=False), order_id),
            )
            conn.execute(
                """
                INSERT INTO delivery_adjustments (
                    adjustment_id, order_id, extra_rider_payout, platform_share_ratio,
                    agent_share_ratio, reason, occurred_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    adjustment_id,
                    order_id,
                    fmt_amt(extra, decimals),
                    str(p_ratio),
                    str(a_ratio),
                    reason,
                    occurred_at,
                    recorded_at,
                ),
            )

        return 200, {
            "ok": True,
            "adjustment_id": adjustment_id,
            "order_id": order_id,
        }

    # -------------------- #20 立案发起投诉争议冻结 --------------------
    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        dispute_id = (payload.get("dispute_id") or "").strip()
        order_id = (payload.get("order_id") or "").strip()
        merchant_id = (payload.get("merchant_id") or "").strip()
        freeze_raw = payload.get("freeze_amount", "0")
        currency = (payload.get("currency") or "EUR").strip()
        reason = payload.get("reason") or ""
        opened_at = payload.get("opened_at") or "2026-01-01T00:00:00Z"
        recorded_at = payload.get("recorded_at") or opened_at

        if not dispute_id or not merchant_id or to_dec(freeze_raw) < Decimal("0"):
            return 400, {"ok": False, "error": "INVALID_DISPUTE_OPEN"}

        with self.db.transaction() as conn:
            decimals = get_currency_decimals(conn, currency)
            freeze_amt = quantize_amt(freeze_raw, decimals)

            existing = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "dispute_id": dispute_id,
                    "status": existing["status"],
                    "frozen_amount": existing["current_frozen_amount"],
                }

            apply_account_movement(
                conn, merchant_id, currency, decimals, "DISPUTE_FREEZE",
                opened_at, recorded_at, order_id=order_id or None, ref_id=dispute_id,
                frozen_delta=freeze_amt,
                auto_debt_reconcile=False,
            )

            conn.execute(
                """
                INSERT INTO disputes (
                    dispute_id, order_id, merchant_id, currency, freeze_amount,
                    current_frozen_amount, reason, status, opened_at, opened_recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)
                """,
                (
                    dispute_id,
                    order_id,
                    merchant_id,
                    currency,
                    fmt_amt(freeze_amt, decimals),
                    fmt_amt(freeze_amt, decimals),
                    reason,
                    opened_at,
                    recorded_at,
                ),
            )

        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "OPEN",
            "frozen_amount": fmt_amt(freeze_amt, decimals),
        }

    # -------------------- #21 仲裁结案与责任扣罚 --------------------
    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        event_id = (payload.get("event_id") or f"DRES_{dispute_id}").strip()
        verdict = (payload.get("verdict") or "DISMISS").strip().upper()
        penalty_raw = payload.get("penalty_total", "0")
        m_ratio = to_dec(payload.get("merchant_penalty_ratio"), "1")
        occurred_at = payload.get("occurred_at") or "2026-01-01T00:00:00Z"
        recorded_at = payload.get("recorded_at") or occurred_at

        if verdict not in ("DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"):
            return 400, {"ok": False, "error": "INVALID_VERDICT"}

        with self.db.transaction() as conn:
            disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if not disp:
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
            if disp["status"] == "RESOLVED":
                return 200, {
                    "ok": True,
                    "dispute_id": dispute_id,
                    "duplicate": True,
                    "status": "RESOLVED",
                    "verdict": disp["verdict"],
                }

            ccy = disp["currency"]
            decimals = get_currency_decimals(conn, ccy)
            frozen_amt = to_dec(disp["current_frozen_amount"])
            frozen_merch_id = disp["merchant_id"]
            order_id = disp["order_id"]

            # 结合门店双模式并购过户（CLEAN_CUTOFF vs ASSUME_LIABILITIES）判定责任商家与代理
            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone() if order_id else None
            if order_row:
                liab_merch, liab_agent = resolve_liability_attribution_for_order(conn, order_row, occurred_at)
                if not liab_merch:
                    liab_merch = frozen_merch_id
                if not liab_agent:
                    liab_agent, _ = resolve_merchant_agent(conn, liab_merch, at_time=occurred_at)
                country = order_row["country"]
                store_id = order_row["store_id"]
            else:
                liab_merch = frozen_merch_id
                liab_agent, country = resolve_merchant_agent(conn, liab_merch, at_time=occurred_at)
                store_id = None

            penalty_total = quantize_amt(penalty_raw, decimals) if verdict != "DISMISS" else quantize_amt(Decimal("0"), decimals)
            if verdict == "DISMISS":
                m_pen = quantize_amt(Decimal("0"), decimals)
                a_pen = quantize_amt(Decimal("0"), decimals)
            elif verdict == "MERCHANT_PENALTY":
                m_pen = penalty_total
                a_pen = quantize_amt(Decimal("0"), decimals)
            else:
                m_pen = quantize_amt(penalty_total * m_ratio, decimals)
                a_pen = quantize_amt(penalty_total - m_pen, decimals)

            z = quantize_amt(Decimal("0"), decimals)

            # 1. 解除原立案被冻结商家的 frozen_balance
            if frozen_amt != Decimal("0"):
                apply_account_movement(
                    conn, frozen_merch_id, ccy, decimals, "DISPUTE_UNFREEZE",
                    occurred_at, recorded_at, order_id=order_id or None, ref_id=dispute_id,
                    frozen_delta=-frozen_amt,
                    auto_debt_reconcile=False,
                )

            # 2. 对责任商家与责任代理执行扣罚（若穿仓自动记入 debt_balance）
            if m_pen > Decimal("0") and liab_merch:
                apply_account_movement(
                    conn, liab_merch, ccy, decimals, "DISPUTE_RESOLVE",
                    occurred_at, recorded_at, order_id=order_id or None, ref_id=dispute_id,
                    settled_delta=-m_pen,
                    auto_debt_reconcile=True,
                )
            if a_pen > Decimal("0") and liab_agent:
                apply_account_movement(
                    conn, liab_agent, ccy, decimals, "DISPUTE_RESOLVE",
                    occurred_at, recorded_at, order_id=order_id or None, ref_id=dispute_id,
                    settled_delta=-a_pen,
                    auto_debt_reconcile=True,
                )
            if penalty_total > Decimal("0"):
                apply_account_movement(
                    conn, "HQ", ccy, decimals, "DISPUTE_RESOLVE",
                    occurred_at, recorded_at, order_id=order_id or None, ref_id=dispute_id,
                    settled_delta=penalty_total,
                    auto_debt_reconcile=False,
                )

            # 3. 写入 DISPUTE_PENALTY 总账分录闭环
            if penalty_total > Decimal("0"):
                append_ledger_entry(
                    conn=conn,
                    order_id=order_id or None,
                    ref_id=dispute_id,
                    entry_type="DISPUTE_PENALTY",
                    period=period_of(occurred_at),
                    country=country,
                    currency=ccy,
                    decimals=decimals,
                    store_id=store_id,
                    merchant_id=liab_merch,
                    agent_id=liab_agent,
                    rider_id=None,
                    merchant_delta=-m_pen,
                    platform_delta=penalty_total,
                    agent_delta=-a_pen,
                    rider_delta=z,
                    tax_delta=z,
                    customer_cash_delta=z,
                    occurred_at=occurred_at,
                    recorded_at=recorded_at,
                    explanation=f"Dispute {dispute_id} resolved ({verdict})",
                )
                if order_row:
                    cur_splits = json.loads(order_row["net_splits_json"] or "{}")
                    cur_splits["merchant_net"] = fmt_amt(to_dec(cur_splits.get("merchant_net", "0")) - m_pen, decimals)
                    cur_splits["platform_net"] = fmt_amt(to_dec(cur_splits.get("platform_net", "0")) + penalty_total, decimals)
                    cur_splits["agent_net"] = fmt_amt(to_dec(cur_splits.get("agent_net", "0")) - a_pen, decimals)
                    conn.execute(
                        "UPDATE orders SET net_splits_json = ? WHERE order_id = ?",
                        (json.dumps(cur_splits, ensure_ascii=False), order_id),
                    )

            conn.execute(
                """
                UPDATE disputes
                SET status = 'RESOLVED',
                    verdict = ?,
                    current_frozen_amount = ?,
                    penalty_total = ?,
                    merchant_penalty_ratio = ?,
                    resolved_at = ?,
                    resolved_recorded_at = ?,
                    resolve_event_id = ?
                WHERE dispute_id = ?
                """,
                (
                    verdict,
                    fmt_amt(z, decimals),
                    fmt_amt(penalty_total, decimals),
                    str(m_ratio),
                    occurred_at,
                    recorded_at,
                    event_id,
                    dispute_id,
                ),
            )

        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "RESOLVED",
            "verdict": verdict,
        }

    # -------------------- #22 查询争议详情 --------------------
    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        as_of = query.get("as_of")
        conn = self.db.connect()
        try:
            disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if not disp:
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
            if as_of and (disp["opened_at"] > as_of or disp["opened_recorded_at"] > as_of):
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND_AT_AS_OF"}

            merch_id = disp["merchant_id"]
            if not can_actor_access_entity(conn, actor_id, merch_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            decimals = get_currency_decimals(conn, disp["currency"])
            st = disp["status"]
            verdict = disp["verdict"]
            frozen_str = disp["current_frozen_amount"]
            pen_str = disp["penalty_total"]

            if as_of and st == "RESOLVED":
                res_at = disp["resolved_at"]
                res_rec = disp["resolved_recorded_at"]
                if (res_at and res_at > as_of) or (res_rec and res_rec > as_of):
                    st = "OPEN"
                    verdict = None
                    frozen_str = disp["freeze_amount"]
                    pen_str = fmt_amt(Decimal("0"), decimals)

            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "order_id": disp["order_id"],
                "merchant_id": merch_id,
                "currency": disp["currency"],
                "status": st,
                "verdict": verdict,
                "frozen_amount": frozen_str,
                "penalty_total": pen_str,
            }
        finally:
            conn.close()

    # -------------------- #23 扣收商家增值服务费 --------------------
    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        charge_id = (payload.get("charge_id") or "").strip()
        merchant_id = (payload.get("merchant_id") or "").strip()
        country = (payload.get("country") or "DE").strip()
        currency = (payload.get("currency") or "EUR").strip()
        service_type = (payload.get("service_type") or "VAS").strip()
        amt_ex_raw = payload.get("amount_ex_tax", "0")
        tax_rate_raw = payload.get("tax_rate", "0")
        occurred_at = payload.get("occurred_at") or "2026-01-01T00:00:00Z"
        recorded_at = payload.get("recorded_at") or occurred_at

        if not charge_id or not merchant_id or to_dec(amt_ex_raw) <= Decimal("0"):
            return 400, {"ok": False, "error": "INVALID_VAS_CHARGE"}

        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM value_added_charges WHERE charge_id = ?", (charge_id,)).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "charge_id": charge_id,
                    "duplicate": True,
                    "total_charged": existing["total_charged"],
                    "debt_incurred": existing["debt_incurred"],
                }

            decimals = get_currency_decimals(conn, currency)
            amt_ex = quantize_amt(amt_ex_raw, decimals)
            t_rate = to_dec(tax_rate_raw, "0")
            tax_amt = quantize_amt(amt_ex * t_rate, decimals)
            tot_charged = quantize_amt(amt_ex + tax_amt, decimals)
            z = quantize_amt(Decimal("0"), decimals)
            period = period_of(occurred_at)
            agent_id, _ = resolve_merchant_agent(conn, merchant_id, at_time=occurred_at)

            le_entry = append_ledger_entry(
                conn=conn,
                order_id=None,
                ref_id=charge_id,
                entry_type="VALUE_ADDED_FEE",
                period=period,
                country=country,
                currency=currency,
                decimals=decimals,
                store_id=None,
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=None,
                merchant_delta=-tot_charged,
                platform_delta=amt_ex,
                agent_delta=z,
                rider_delta=z,
                tax_delta=tax_amt,
                customer_cash_delta=z,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
                explanation=f"Value-added service charge ({service_type})",
            )

            debt_incurred = apply_account_movement(
                conn, merchant_id, currency, decimals, "VALUE_ADDED_FEE",
                occurred_at, recorded_at, order_id=None, ref_id=charge_id,
                settled_delta=-tot_charged,
                auto_debt_reconcile=True,
            )
            apply_account_movement(
                conn, "HQ", currency, decimals, "VALUE_ADDED_FEE",
                occurred_at, recorded_at, order_id=None, ref_id=charge_id,
                settled_delta=amt_ex,
                auto_debt_reconcile=False,
            )

            conn.execute(
                """
                INSERT INTO value_added_charges (
                    charge_id, merchant_id, country, currency, service_type,
                    amount_ex_tax, tax_rate, tax_amount, total_charged,
                    debt_incurred, period, occurred_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    charge_id,
                    merchant_id,
                    country,
                    currency,
                    service_type,
                    fmt_amt(amt_ex, decimals),
                    str(t_rate),
                    fmt_amt(tax_amt, decimals),
                    fmt_amt(tot_charged, decimals),
                    fmt_amt(debt_incurred, decimals),
                    le_entry["period"],
                    occurred_at,
                    recorded_at,
                ),
            )

        return 200, {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": fmt_amt(tot_charged, decimals),
            "debt_incurred": fmt_amt(debt_incurred, decimals),
        }

    # -------------------- #24 穿仓欠款主动追偿冲抵 --------------------
    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        clawback_id = (payload.get("clawback_id") or "").strip()
        merchant_id = (payload.get("merchant_id") or "").strip()
        currency = (payload.get("currency") or "EUR").strip()
        recorded_at = payload.get("recorded_at") or "2026-01-01T00:00:00Z"

        if not clawback_id or not merchant_id:
            return 400, {"ok": False, "error": "MISSING_CLAWBACK_PARAMS"}

        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM debt_clawbacks WHERE clawback_id = ?", (clawback_id,)).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "clawback_id": clawback_id,
                    "merchant_id": merchant_id,
                    "duplicate": True,
                    "recovered_amount": existing["recovered_amount"],
                    "remaining_debt": existing["remaining_debt"],
                }

            decimals = get_currency_decimals(conn, currency)
            ensure_account(conn, merchant_id, currency)
            acc_before = conn.execute(
                "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
                (merchant_id, currency),
            ).fetchone()
            debt_before = to_dec(acc_before["debt_balance"])

            release_due_orders_for_scope(
                conn,
                release_until=recorded_at,
                recorded_at=recorded_at,
                release_id=f"CLAW_REL_{clawback_id}",
                merchant_id=merchant_id,
                currency=currency,
            )

            acc_mid = conn.execute(
                "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
                (merchant_id, currency),
            ).fetchone()
            cur_settled = to_dec(acc_mid["settled_balance"])
            cur_debt = to_dec(acc_mid["debt_balance"])
            cur_pend_wd = to_dec(acc_mid["pending_withdrawal"])

            free_settled = max(Decimal("0"), cur_settled - cur_pend_wd)
            if cur_debt > Decimal("0") and free_settled > Decimal("0"):
                extra_offset = min(cur_debt, free_settled)
                apply_account_movement(
                    conn, merchant_id, currency, decimals, "DEBT_CLAWBACK",
                    recorded_at, recorded_at, order_id=None, ref_id=clawback_id,
                    settled_delta=-extra_offset,
                    debt_delta=-extra_offset,
                    auto_debt_reconcile=False,
                )

            acc_after = conn.execute(
                "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
                (merchant_id, currency),
            ).fetchone()
            debt_after = to_dec(acc_after["debt_balance"])
            recovered = max(Decimal("0"), quantize_amt(debt_before - debt_after, decimals))

            conn.execute(
                """
                INSERT INTO debt_clawbacks (
                    clawback_id, merchant_id, currency, recovered_amount,
                    remaining_debt, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    clawback_id,
                    merchant_id,
                    currency,
                    fmt_amt(recovered, decimals),
                    fmt_amt(debt_after, decimals),
                    recorded_at,
                ),
            )

        return 200, {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": merchant_id,
            "recovered_amount": fmt_amt(recovered, decimals),
            "remaining_debt": fmt_amt(debt_after, decimals),
        }

    # -------------------- #25 月度超额累进阶梯清算回补 --------------------
    def settle_period_brackets(self, payload: dict) -> tuple[int, dict]:
        settlement_id = (payload.get("settlement_id") or "").strip()
        country = (payload.get("country") or "").strip()
        period = (payload.get("period") or "").strip()
        settled_at = payload.get("settled_at") or "2026-01-31T23:59:00Z"
        recorded_at = payload.get("recorded_at") or settled_at

        if not settlement_id or not period:
            return 400, {"ok": False, "error": "MISSING_BRACKET_SETTLEMENT_PARAMS"}

        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM bracket_settlements WHERE settlement_id = ?",
                (settlement_id,),
            ).fetchone()
            if existing:
                return 200, json.loads(existing["response_json"])

            if country:
                ord_rows = conn.execute(
                    "SELECT * FROM orders WHERE country = ? AND status = 'COMPLETED' ORDER BY completed_at ASC, order_id ASC",
                    (country,),
                ).fetchall()
            else:
                ord_rows = conn.execute(
                    "SELECT * FROM orders WHERE status = 'COMPLETED' ORDER BY completed_at ASC, order_id ASC"
                ).fetchall()

            merch_orders: dict[str, list[sqlite3.Row]] = {}
            for r in ord_rows:
                comp_at = r["completed_at"] or ""
                if period_of(comp_at) == period:
                    mid = r["merchant_id_occ"]
                    if mid:
                        merch_orders.setdefault(mid, []).append(r)

            adjustments: list[dict[str, Any]] = []

            for mid in sorted(merch_orders.keys()):
                m_ords = merch_orders[mid]
                first_ord = m_ords[0]
                m_country = first_ord["country"] or country or "DE"
                ccy = first_ord["settlement_currency"] or "EUR"
                decimals = int(first_ord["currency_decimals"] or 2)
                agent_id = first_ord["agent_id_occ"]

                rule = resolve_effective_rule_for_order(
                    conn, m_country, None, mid, settled_at
                )
                tiers = rule.get("commission_tiers") or []

                final_net_gmv = Decimal("0")
                for o in m_ords:
                    cb = o["commission_base_excl_tax"]
                    if cb and to_dec(cb) > 0:
                        final_net_gmv += to_dec(cb)
                    else:
                        final_net_gmv += to_dec(o["settled_goods_excl_tax"])

                expected_plat_comm, expected_agent_comm = compute_progressive_commission(
                    tiers, Decimal("0"), final_net_gmv, decimals
                )

                actual_plat_comm = Decimal("0")
                actual_agent_comm = Decimal("0")
                for o in m_ords:
                    oid = o["order_id"]
                    cur_sp = json.loads(o["net_splits_json"] or "{}")
                    deliv_pricing = json.loads(o["delivery_pricing_json"] or "{}")
                    fx_r = to_dec(o["fx_rate"], "1")
                    init_sp = json.loads((o["initial_splits_json"] if "initial_splits_json" in o.keys() else "{}") or "{}") or cur_sp
                    init_cust_deliv = quantize_amt(to_dec(deliv_pricing.get("customer_delivery_fee"), "0") * fx_r, decimals)
                    init_rider_net = to_dec(init_sp.get("rider_net"), "0")
                    init_deliv_margin = init_cust_deliv - init_rider_net

                    le_ord = conn.execute(
                        "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY seq_id ASC",
                        (oid,),
                    ).fetchall()
                    non_comm_plat = init_deliv_margin - to_dec(o["platform_coupon_subsidy"] or "0")
                    non_comm_agent = -to_dec(o["agent_coupon_subsidy"] or "0")

                    for le in le_ord:
                        et = le["entry_type"]
                        if et in ("DELIVERY_ADJUSTMENT", "DISPUTE_PENALTY"):
                            non_comm_plat += to_dec(le["platform_delta"])
                            non_comm_agent += to_dec(le["agent_delta"])
                        elif et == "REFUND":
                            ref_row = conn.execute("SELECT * FROM order_refunds WHERE refund_id = ?", (le["ref_id"],)).fetchone()
                            if ref_row and ref_row["reason"] == "GOODWILL":
                                non_comm_plat += to_dec(le["platform_delta"])
                            elif ref_row and ref_row["reason"] == "ORDER_ABORTED":
                                deliv_ref = to_dec(ref_row["refund_delivery_amount"] or "0")
                                if init_cust_deliv > 0 and deliv_ref > 0:
                                    d_ratio = min(Decimal("1"), deliv_ref / init_cust_deliv)
                                    non_comm_plat -= quantize_amt(init_deliv_margin * d_ratio, decimals)

                    ord_plat_comm = to_dec(cur_sp.get("platform_net"), "0") - non_comm_plat
                    ord_agent_comm = to_dec(cur_sp.get("agent_net"), "0") - non_comm_agent
                    actual_plat_comm += ord_plat_comm
                    actual_agent_comm += ord_agent_comm

                prev_adj_rows = conn.execute(
                    """
                    SELECT platform_delta, agent_delta FROM ledger_entries
                    WHERE merchant_id = ? AND COALESCE(natural_period, period) = ? AND currency = ? AND entry_type = 'ADJUSTMENT'
                    """,
                    (mid, period, ccy),
                ).fetchall()
                for pa in prev_adj_rows:
                    actual_plat_comm += to_dec(pa["platform_delta"])
                    actual_agent_comm += to_dec(pa["agent_delta"])

                delta_plat = quantize_amt(expected_plat_comm - actual_plat_comm, decimals)
                delta_agent = quantize_amt(expected_agent_comm - actual_agent_comm, decimals)
                delta_merch = quantize_amt(-(delta_plat + delta_agent), decimals)
                z = quantize_amt(Decimal("0"), decimals)

                if delta_plat != 0 or delta_agent != 0 or delta_merch != 0:
                    append_ledger_entry(
                        conn=conn,
                        order_id=None,
                        ref_id=settlement_id,
                        entry_type="ADJUSTMENT",
                        period=period,
                        country=m_country,
                        currency=ccy,
                        decimals=decimals,
                        store_id=None,
                        merchant_id=mid,
                        agent_id=agent_id,
                        rider_id=None,
                        merchant_delta=delta_merch,
                        platform_delta=delta_plat,
                        agent_delta=delta_agent,
                        rider_delta=z,
                        tax_delta=z,
                        customer_cash_delta=z,
                        occurred_at=settled_at,
                        recorded_at=recorded_at,
                        explanation=f"Monthly progressive bracket settlement ({period})",
                    )
                    apply_account_movement(
                        conn, mid, ccy, decimals, "BRACKET_ADJUSTMENT",
                        settled_at, recorded_at, order_id=None, ref_id=settlement_id,
                        settled_delta=delta_merch,
                        auto_debt_reconcile=True,
                    )
                    if agent_id and delta_agent != 0:
                        apply_account_movement(
                            conn, agent_id, ccy, decimals, "BRACKET_ADJUSTMENT",
                            settled_at, recorded_at, order_id=None, ref_id=settlement_id,
                            settled_delta=delta_agent,
                            auto_debt_reconcile=True,
                        )
                    if delta_plat != 0:
                        apply_account_movement(
                            conn, "HQ", ccy, decimals, "BRACKET_ADJUSTMENT",
                            settled_at, recorded_at, order_id=None, ref_id=settlement_id,
                            settled_delta=delta_plat,
                            auto_debt_reconcile=False,
                        )

                    adjustments.append({
                        "merchant_id": mid,
                        "currency": ccy,
                        "delta_merchant_net": fmt_amt(delta_merch, decimals),
                        "delta_platform_net": fmt_amt(delta_plat, decimals),
                        "delta_agent_net": fmt_amt(delta_agent, decimals),
                    })

            resp = {
                "ok": True,
                "settlement_id": settlement_id,
                "period": period,
                "adjusted_merchants_count": len(adjustments),
                "adjustments": adjustments,
            }
            conn.execute(
                """
                INSERT INTO bracket_settlements (
                    settlement_id, country, period, settled_at, recorded_at, response_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    settlement_id,
                    country,
                    period,
                    settled_at,
                    recorded_at,
                    json.dumps(resp, ensure_ascii=False),
                ),
            )
            return 200, resp

    # -------------------- #26 组织视角账本汇总查询 --------------------
    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        period = query.get("period")
        as_of = query.get("as_of")
        attr_mode = (query.get("attribution_mode") or "OCCURRENCE").strip().upper()

        conn = self.db.connect()
        try:
            nodes = get_org_snapshot(conn, as_of=as_of)
            target = nodes.get(org_id)
            if not target and org_id != "HQ":
                return 404, {"ok": False, "error": "ORG_NOT_FOUND"}

            if not can_actor_access_entity(conn, actor_id, org_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            if org_id == "HQ" or (target and target["node_type"] == "HQ"):
                allowed_ids = set(nodes.keys()) | {"HQ"}
                is_hq = True
            else:
                desc_ids, _ = collect_descendants(nodes, org_id)
                allowed_ids = set(desc_ids) | {org_id}
                is_hq = False

            sql = "SELECT * FROM ledger_entries WHERE 1=1"
            params: list[Any] = []
            if period:
                sql += " AND period = ?"
                params.append(period)
            if as_of:
                sql += " AND occurred_at <= ? AND recorded_at <= ?"
                params.extend([as_of, as_of])
            sql += " ORDER BY seq_id ASC"

            rows = conn.execute(sql, tuple(params)).fetchall()

            entries = []
            totals_by_ccy: dict[str, dict[str, Decimal]] = {}

            for r in rows:
                if not is_hq:
                    if attr_mode == "CURRENT" and r["store_id"]:
                        cur_m, cur_a, _ = resolve_store_ancestors(conn, r["store_id"], as_of=as_of)
                        eff_m = cur_m or r["merchant_id"]
                        eff_a = cur_a or r["agent_id"]
                    elif attr_mode == "OCCURRENCE" and r["order_id"]:
                        o_row = conn.execute("SELECT merchant_id_occ, agent_id_occ FROM orders WHERE order_id = ?", (r["order_id"],)).fetchone()
                        eff_m = o_row["merchant_id_occ"] if o_row else r["merchant_id"]
                        eff_a = o_row["agent_id_occ"] if o_row else r["agent_id"]
                    else:
                        eff_m = r["merchant_id"]
                        eff_a = r["agent_id"]
                    eff_s = r["store_id"]
                    if not ({eff_s, eff_m, eff_a} & allowed_ids):
                        continue

                ccy = r["currency"]
                t_map = totals_by_ccy.setdefault(ccy, {
                    "merchant_delta": Decimal("0"),
                    "platform_delta": Decimal("0"),
                    "agent_delta": Decimal("0"),
                    "rider_delta": Decimal("0"),
                    "tax_delta": Decimal("0"),
                    "customer_cash_delta": Decimal("0"),
                })
                t_map["merchant_delta"] += to_dec(r["merchant_delta"])
                t_map["platform_delta"] += to_dec(r["platform_delta"])
                t_map["agent_delta"] += to_dec(r["agent_delta"])
                t_map["rider_delta"] += to_dec(r["rider_delta"])
                t_map["tax_delta"] += to_dec(r["tax_delta"])
                t_map["customer_cash_delta"] += to_dec(r["customer_cash_delta"])

                entries.append({
                    "entry_id": r["entry_id"],
                    "order_id": r["order_id"],
                    "entry_type": r["entry_type"],
                    "period": r["period"],
                    "currency": ccy,
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "rider_id": r["rider_id"],
                    "merchant_delta": r["merchant_delta"],
                    "platform_delta": r["platform_delta"],
                    "agent_delta": r["agent_delta"],
                    "rider_delta": r["rider_delta"],
                    "tax_delta": r["tax_delta"],
                    "customer_cash_delta": r["customer_cash_delta"],
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                    "explanation": r["explanation"],
                })

            formatted_totals = {}
            for ccy, t_map in totals_by_ccy.items():
                dec = get_currency_decimals(conn, ccy)
                formatted_totals[ccy] = {
                    k: fmt_amt(v, dec) for k, v in t_map.items()
                }

            return 200, {
                "ok": True,
                "org_id": org_id,
                "attribution_mode": attr_mode,
                "entry_count": len(entries),
                "totals_by_currency": formatted_totals,
                "entries": entries,
            }
        finally:
            conn.close()

    # -------------------- #27 骑手收入对账单查询 --------------------
    def get_rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        currency = (query.get("currency") or "").strip()
        period = query.get("period")
        as_of = query.get("as_of")

        conn = self.db.connect()
        try:
            if not can_actor_access_entity(conn, actor_id, rider_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            if not currency:
                acc_r = conn.execute("SELECT currency FROM accounts WHERE entity_id = ? LIMIT 1", (rider_id,)).fetchone()
                currency = acc_r["currency"] if acc_r else "EUR"
            decimals = get_currency_decimals(conn, currency)

            _, bal_resp = self.get_account_balance(rider_id, {"currency": currency, **({"as_of": as_of} if as_of else {})})
            pend_bal = bal_resp.get("pending_balance", fmt_amt(0, decimals))
            sett_bal = bal_resp.get("settled_balance", fmt_amt(0, decimals))

            sql_le = "SELECT * FROM ledger_entries WHERE rider_id = ? AND currency = ?"
            params_le: list[Any] = [rider_id, currency]
            if period:
                sql_le += " AND period = ?"
                params_le.append(period)
            if as_of:
                sql_le += " AND occurred_at <= ? AND recorded_at <= ?"
                params_le.extend([as_of, as_of])

            le_rows = conn.execute(sql_le, tuple(params_le)).fetchall()
            total_earned = sum((to_dec(r["rider_delta"]) for r in le_rows), Decimal("0"))
            completed_cnt = 0
            cancelled_comp_cnt = 0
            for r in le_rows:
                if r["entry_type"] == "SETTLEMENT":
                    completed_cnt += 1
                elif r["entry_type"] == "CANCELLATION" and to_dec(r["rider_delta"]) > Decimal("0"):
                    cancelled_comp_cnt += 1

            return 200, {
                "ok": True,
                "rider_id": rider_id,
                "currency": currency,
                "pending_balance": pend_bal,
                "settled_balance": sett_bal,
                "total_earned": fmt_amt(total_earned, decimals),
                "completed_orders_count": completed_cnt,
                "cancelled_comp_count": cancelled_comp_cnt,
            }
        finally:
            conn.close()

    # -------------------- #28 商家月度税务与发票预览单 --------------------
    def preview_merchant_invoice(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        period = (query.get("period") or "").strip()
        currency = (query.get("currency") or "EUR").strip()
        as_of = query.get("as_of")

        conn = self.db.connect()
        try:
            if not can_actor_access_entity(conn, actor_id, merchant_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            decimals = get_currency_decimals(conn, currency)

            sql_le = "SELECT * FROM ledger_entries WHERE merchant_id = ? AND currency = ?"
            params: list[Any] = [merchant_id, currency]
            if period:
                sql_le += " AND period = ?"
                params.append(period)
            if as_of:
                sql_le += " AND occurred_at <= ? AND recorded_at <= ?"
                params.extend([as_of, as_of])
            sql_le += " ORDER BY seq_id ASC"

            le_rows = conn.execute(sql_le, tuple(params)).fetchall()

            gross_cust_paid = Decimal("0")
            total_order_tax = Decimal("0")
            net_merch_rev = Decimal("0")
            tax_by_cat: dict[str, Decimal] = {}

            for r in le_rows:
                et = r["entry_type"]
                if et != "BANK_RETURN_FEE":
                    gross_cust_paid += to_dec(r["customer_cash_delta"])
                net_merch_rev += to_dec(r["merchant_delta"])
                if et != "VALUE_ADDED_FEE":
                    total_order_tax += to_dec(r["tax_delta"])
                    meta = json.loads((r["meta_json"] if "meta_json" in r.keys() else "{}") or "{}")
                    tb = meta.get("tax_breakdown") or {}
                    if not tb and r["order_id"] and et in ("SETTLEMENT", "CANCELLATION"):
                        o_row = conn.execute("SELECT initial_tax_breakdown_json, tax_breakdown_json FROM orders WHERE order_id = ?", (r["order_id"],)).fetchone()
                        if o_row:
                            tb = json.loads(o_row["initial_tax_breakdown_json"] or o_row["tax_breakdown_json"] or "{}")
                    for k, v in tb.items():
                        tax_by_cat[k] = tax_by_cat.get(k, Decimal("0")) + to_dec(v)

            sql_vas = "SELECT * FROM value_added_charges WHERE merchant_id = ? AND currency = ?"
            v_params: list[Any] = [merchant_id, currency]
            if period:
                sql_vas += " AND period = ?"
                v_params.append(period)
            if as_of:
                sql_vas += " AND occurred_at <= ? AND recorded_at <= ?"
                v_params.extend([as_of, as_of])

            vas_rows = conn.execute(sql_vas, tuple(v_params)).fetchall()
            vas_ex_tax = sum((to_dec(v["amount_ex_tax"]) for v in vas_rows), Decimal("0"))
            vas_tax = sum((to_dec(v["tax_amount"]) for v in vas_rows), Decimal("0"))

            return 200, {
                "ok": True,
                "merchant_id": merchant_id,
                "period": period,
                "currency": currency,
                "gross_customer_paid": fmt_amt(gross_cust_paid, decimals),
                "total_tax": fmt_amt(total_order_tax, decimals),
                "tax_by_category": {k: fmt_amt(v, decimals) for k, v in tax_by_cat.items()},
                "value_added_fees_ex_tax": fmt_amt(vas_ex_tax, decimals),
                "value_added_tax": fmt_amt(vas_tax, decimals),
                "net_merchant_revenue": fmt_amt(net_merch_rev, decimals),
            }
        finally:
            conn.close()

    # =========================================================================
    # Round 3 新增 10 个业务接口（#29–#38）
    # =========================================================================

    # -------------------- #29 维护汇率牌价与换汇点差 --------------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        base = (payload.get("base_currency") or "").strip().upper()
        quote = (payload.get("quote_currency") or "").strip().upper()
        rate_raw = payload.get("rate")
        spread_bps = int(payload.get("spread_bps") or 0)
        eff_date = (payload.get("effective_date") or "2026-01-01").strip()[:10]
        recorded_at = payload.get("recorded_at") or f"{eff_date}T00:00:00Z"

        if not base or not quote or rate_raw is None:
            return 400, {"ok": False, "error": "MISSING_FX_PARAMS"}
        try:
            r_dec = to_dec(rate_raw)
            if r_dec <= Decimal("0") or spread_bps < 0 or spread_bps >= 10000:
                return 400, {"ok": False, "error": "INVALID_FX_RATE_OR_SPREAD"}
        except Exception:
            return 400, {"ok": False, "error": "INVALID_FX_RATE"}

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO fx_rates (
                    base_currency, quote_currency, rate, spread_bps,
                    effective_date, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (base, quote, fmt_rate(r_dec, 4), spread_bps, eff_date, recorded_at),
            )

        return 200, {
            "ok": True,
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": eff_date,
        }

    # -------------------- #30 查询汇率与折后提现牌价 --------------------
    def get_fx_quote(self, query: dict[str, str]) -> tuple[int, dict]:
        base = (query.get("base") or "").strip().upper()
        quote = (query.get("quote") or "").strip().upper()
        date_str = (query.get("date") or "2026-01-01").strip()[:10]
        as_of = query.get("as_of")

        if not base or not quote:
            return 400, {"ok": False, "error": "MISSING_CURRENCY_PAIR"}

        conn = self.db.connect()
        try:
            qt = lookup_fx_quote(conn, base, quote, date_str, as_of=as_of)
            if not qt:
                return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
            return 200, {
                "ok": True,
                "base_currency": qt["base_currency"],
                "quote_currency": qt["quote_currency"],
                "effective_date": qt["effective_date"],
                "rate": qt["rate"],
                "spread_bps": qt["spread_bps"],
                "effective_rate_after_spread": qt["effective_rate_after_spread"],
            }
        finally:
            conn.close()

    # -------------------- #31 门店所有权并购过户 --------------------
    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return execute_store_transfer(conn, store_id, payload)

    # -------------------- #32 发起账户资金提现申请 --------------------
    def handle_withdrawal_request(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return request_withdrawal(conn, payload)

    # -------------------- #33 批量导入银行回单核销对账 --------------------
    def handle_bank_statements(self, payload: dict) -> tuple[int, dict]:
        return reconcile_bank_statements(self.db, payload)

    # -------------------- #34 银行退汇冲正与退票费入账 --------------------
    def handle_bank_return(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return process_bank_return(conn, payload)

    # -------------------- #35 会计期间守恒校验与封账 --------------------
    def handle_close_period(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return close_accounting_period(conn, payload)

    # -------------------- #36 查询国家各会计期间状态 --------------------
    def handle_periods_status(self, query: dict[str, str]) -> tuple[int, dict]:
        conn = self.db.connect()
        try:
            return get_periods_status(conn, query)
        finally:
            conn.close()

    # -------------------- #37 年度返点与累进佣金跨期追溯重算 --------------------
    def handle_recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return recalculate_annual_rebates(conn, payload)

    # -------------------- #38 总部全量双时间线审计快照导出 --------------------
    def handle_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        as_of = query.get("as_of")
        conn = self.db.connect()
        try:
            if actor_id != "HQ":
                nodes = get_org_snapshot(conn, as_of=as_of)
                a_node = nodes.get(actor_id)
                if not a_node or a_node.get("node_type") != "HQ":
                    return 403, {"ok": False, "error": "FORBIDDEN"}
            return 200, export_audit_snapshot(self, conn, as_of=as_of)
        finally:
            conn.close()


_ORG_TREE_RE = re.compile(r"^/api/v1/orgs/([^/]+)/tree$")
_ORG_LEDGER_RE = re.compile(r"^/api/v1/orgs/([^/]+)/ledger$")
_STORE_STATUS_RE = re.compile(r"^/api/v1/stores/([^/]+)/status$")
_STORE_TRANSFER_RE = re.compile(r"^/api/v1/stores/([^/]+)/transfer$")
_ORD_COMPLETE_RE = re.compile(r"^/api/v1/orders/([^/]+)/complete$")
_ORD_CANCEL_RE = re.compile(r"^/api/v1/orders/([^/]+)/cancel$")
_ORD_REFUNDS_RE = re.compile(r"^/api/v1/orders/([^/]+)/refunds$")
_ORD_ADJ_DELIV_RE = re.compile(r"^/api/v1/orders/([^/]+)/adjust-delivery$")
_ACCOUNT_RE = re.compile(r"^/api/v1/accounts/([^/]+)/balance$")
_EXPLAIN_RE = re.compile(r"^/api/v1/orders/([^/]+)/explain$")
_CAMPAIGN_GET_RE = re.compile(r"^/api/v1/campaigns/([^/]+)$")
_DISPUTE_RESOLVE_RE = re.compile(r"^/api/v1/disputes/([^/]+)/resolve$")
_DISPUTE_GET_RE = re.compile(r"^/api/v1/disputes/([^/]+)$")
_RIDER_STMT_RE = re.compile(r"^/api/v1/riders/([^/]+)/statement$")
_MERCH_INV_RE = re.compile(r"^/api/v1/merchants/([^/]+)/invoices/preview$")


def make_handler(app: SettlementApplication):
    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            return

        def _send_json(self, status: int, data: dict) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _parse_fault_headers(self) -> tuple[str | None, int | None, str | None]:
            actor_id = self.headers.get("X-Actor-Id")
            faw_raw = self.headers.get("X-Fault-After-Writes")
            faw = None
            if faw_raw is not None and faw_raw.strip():
                try:
                    faw = int(faw_raw.strip())
                except ValueError:
                    faw = None
            stage = self.headers.get("X-Fault-Inject")
            return actor_id, faw, stage

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = {k: v[-1] for k, v in parse_qs(parsed.query, keep_blank_values=False).items()}

            if path == "/health":
                self._send_json(200, {
                    "status": "ok",
                    "service": "global-settle-sandbox",
                    "db_queries_total": get_total_queries(),
                })
                return

            actor_id, faw, stage = self._parse_fault_headers()
            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                    static_get = {
                        "/api/v1/rules/active": app.get_active_rule,
                        "/api/v1/fx-rates/quote": app.get_fx_quote,
                        "/api/v1/periods/status": app.handle_periods_status,
                        "/api/v1/audit/snapshot": app.handle_audit_snapshot,
                    }
                    gfn = static_get.get(path)
                    if gfn is not None:
                        status, resp = gfn(query)
                        self._send_json(status, resp)
                        return

                    for regex, fn in (
                        (_ORG_TREE_RE, app.get_org_tree),
                        (_ORG_LEDGER_RE, app.get_org_ledger),
                        (_ACCOUNT_RE, app.get_account_balance),
                        (_EXPLAIN_RE, app.explain_order),
                        (_ORD_REFUNDS_RE, app.list_order_refunds),
                        (_CAMPAIGN_GET_RE, app.get_campaign),
                        (_DISPUTE_GET_RE, app.get_dispute),
                        (_RIDER_STMT_RE, app.get_rider_statement),
                        (_MERCH_INV_RE, app.preview_merchant_invoice),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = fn(unquote(m.group(1)), query)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(e)})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            actor_id, faw, stage = self._parse_fault_headers()

            try:
                payload = self._read_json_body()
            except Exception as e:
                self._send_json(400, {"ok": False, "error": "INVALID_JSON", "detail": str(e)})
                return

            if path == "/admin/reset":
                try:
                    resp = app.reset()
                    self._send_json(200, resp)
                except Exception as e:
                    self._send_json(500, {"ok": False, "error": "RESET_FAILED", "detail": str(e)})
                return

            static_routes = {
                "/api/v1/orgs/upsert": app.upsert_org,
                "/api/v1/riders/upsert": app.upsert_rider,
                "/api/v1/rules/publish": app.publish_rule,
                "/api/v1/orders/create": app.create_order,
                "/api/v1/settlements/release": app.release_settlements,
                "/api/v1/campaigns/upsert": app.upsert_campaign,
                "/api/v1/coupons/bind": app.bind_coupon,
                "/api/v1/contracts/override": app.override_contract,
                "/api/v1/disputes/open": app.open_dispute,
                "/api/v1/value-added/charge": app.charge_value_added,
                "/api/v1/debt/clawback": app.clawback_debt,
                "/api/v1/periods/settle-brackets": app.settle_period_brackets,
                "/api/v1/fx-rates/upsert": app.upsert_fx_rate,
                "/api/v1/withdrawals/request": app.handle_withdrawal_request,
                "/api/v1/reconciliation/bank-statements": app.handle_bank_statements,
                "/api/v1/reconciliation/bank-return": app.handle_bank_return,
                "/api/v1/periods/close": app.handle_close_period,
                "/api/v1/rebates/recalculate": app.handle_recalculate_rebates,
            }
            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                    fn = static_routes.get(path)
                    if fn is not None:
                        status, resp = fn(payload)
                        self._send_json(status, resp)
                        return

                    for regex, pfn in (
                        (_STORE_STATUS_RE, app.update_store_status),
                        (_STORE_TRANSFER_RE, app.transfer_store),
                        (_ORD_COMPLETE_RE, app.complete_order),
                        (_ORD_CANCEL_RE, app.cancel_order),
                        (_ORD_REFUNDS_RE, app.refund_order),
                        (_ORD_ADJ_DELIV_RE, app.adjust_delivery),
                        (_DISPUTE_RESOLVE_RE, app.resolve_dispute),
                    ):
                        m = regex.match(path)
                        if m:
                            status, resp = pfn(unquote(m.group(1)), payload)
                            self._send_json(status, resp)
                            return

                    self._send_json(404, {"ok": False, "error": "NOT_FOUND", "path": path})
            except FaultInjectedError as e:
                self._send_json(500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "detail": str(e)})

    return GatewayHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Global Settle Sandbox HTTP Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--db", default=str(HERE / "sandbox.db"))
    args = parser.parse_args()

    db_manager = DatabaseManager(args.db)
    app = SettlementApplication(db_manager)
    server = HighConcurrencyHTTPServer((args.host, args.port), make_handler(app))
    print(f"[sandbox] listening on htt<REDACTED_PATH> (db={args.db})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
