# -*- coding: utf-8 -*-
"""第 1 轮清结算业务服务层：全链路事务原子性、幂等、乱序暂存与双时间线解释。"""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import DatabaseManager, check_stage_fault, get_actor_id
from domain import (
    compute_cancel_goods_retention,
    compute_progressive_commission,
    compute_rider_payout,
    compute_tax_and_lines_with_discounts,
    format_tax_breakdown,
    get_active_rule,
    get_currency_decimals,
    get_entity_pool_state,
    get_merchant_debt_and_equity,
    get_merchant_monthly_gmv,
    get_org_node,
    get_org_snapshot,
    get_rider,
    get_rule_by_id,
    get_store_status,
    is_ancestor_or_self,
    lookup_fx_rate,
    match_commission_tier,
    resolve_contract_override,
    resolve_open_period,
    resolve_store_attribution,
)
from money import (
    ONE,
    ZERO,
    ValidationError,
    add_days_norm,
    fmt,
    fmt_rate,
    norm_iso,
    now_iso,
    period_of,
    quantize,
    raw_iso,
    to_dec,
)
from schema import init_schema
from service_ext import SettlementRound2Mixin
from service_r3 import SettlementRound3Mixin


_VALID_NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
_VALID_STORE_STATUSES = {"ACTIVE", "PAUSED", "CLOSED"}
_VALID_RIDER_TIERS = {"STANDARD", "GOLD", "NEWBIE"}
_VALID_TAX_MODES = {"INCLUSIVE", "EXCLUSIVE"}
_VALID_CANCEL_STAGES = {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}
_VALID_FAULT_PARTIES = {"CUSTOMER", "MERCHANT", "PLATFORM"}


class SettlementService(SettlementRound2Mixin, SettlementRound3Mixin):
    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.init_schema()

    def init_schema(self) -> None:
        with self.db.transaction(immediate=True) as conn:
            init_schema(conn)

    def reset(self) -> dict[str, Any]:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    def _next_entry_id(self, conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 AS nxt FROM ledger_entries").fetchone()
        return f"LE_{int(row['nxt']):06d}"

    def _save_processed_event(
        self,
        conn: sqlite3.Connection,
        event_id: str,
        event_type: str,
        order_id: str | None,
        recorded_at: str,
        result: dict[str, Any],
    ) -> None:
        conn.execute(
            """
            INSERT INTO processed_events(event_id, event_type, order_id, recorded_at, result_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (event_id, event_type, order_id, recorded_at, json.dumps(result, ensure_ascii=False)),
        )

    def _get_processed_event(self, conn: sqlite3.Connection, event_id: str) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT result_json FROM processed_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        return json.loads(row["result_json"]) if row is not None else None

    def _monthly_merchant_gmv(
        self,
        conn: sqlite3.Connection,
        merchant_id: str,
        country: str,
        period: str,
    ) -> Decimal:
        return get_merchant_monthly_gmv(conn, merchant_id, country, period)

    # -------------------- #01 组织节点注册与变更 --------------------
    def upsert_org(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            change_id = str(payload.get("change_id") or "").strip()
            node_id = str(payload.get("node_id") or "").strip()
            node_type = str(payload.get("node_type") or "").strip().upper()
            parent_id = payload.get("parent_id")
            parent_id = str(parent_id).strip() if parent_id not in (None, "") else None
            country = str(payload.get("country") or "").strip().upper() or None
            eff_raw = raw_iso(payload.get("effective_from"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), eff_raw)
            eff_norm = norm_iso(eff_raw)
            rec_norm = norm_iso(rec_raw)
            if not node_id or node_type not in _VALID_NODE_TYPES:
                return 400, {"ok": False, "error": "INVALID_ORG_PAYLOAD"}
            if not change_id:
                change_id = f"ORG_{node_id}_{eff_norm}_{rec_norm}"
            meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT node_id, node_type, parent_id, effective_from_raw FROM org_events WHERE change_id = ?",
                (change_id,),
            ).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "node_id": existing["node_id"],
                    "node_type": existing["node_type"],
                    "parent_id": existing["parent_id"],
                    "effective_from": existing["effective_from_raw"],
                    "duplicate": True,
                }
            conn.execute(
                """
                INSERT INTO org_events(
                    change_id, node_id, node_type, parent_id, country,
                    effective_from, effective_from_raw, recorded_at, recorded_at_raw, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    change_id, node_id, node_type, parent_id, country,
                    eff_norm, eff_raw, rec_norm, rec_raw, json.dumps(meta, ensure_ascii=False),
                ),
            )
        return 200, {
            "ok": True,
            "node_id": node_id,
            "node_type": node_type,
            "parent_id": parent_id,
            "effective_from": eff_raw,
        }

    # -------------------- #02 组织子树查询 --------------------
    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        actor_id = get_actor_id()
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            nodes = get_org_snapshot(conn, at=as_of_norm, as_of=as_of_norm)
            root = nodes.get(org_id)
            if root is None:
                return 404, {"ok": False, "error": "ORG_NOT_FOUND"}
            if not is_ancestor_or_self(nodes, actor_id, org_id):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            children_map: dict[str, list[dict[str, Any]]] = {}
            for node in nodes.values():
                pid = node["parent_id"]
                if pid:
                    children_map.setdefault(pid, []).append(node)
            for pid in children_map:
                children_map[pid].sort(key=lambda n: n["node_id"])

            descendants: list[str] = []

            def build_tree(nid: str, visited: set[str]) -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                for child in children_map.get(nid, []):
                    cid = child["node_id"]
                    if cid in visited:
                        continue
                    visited.add(cid)
                    descendants.append(cid)
                    out.append({
                        "node_id": cid,
                        "node_type": child["node_type"],
                        "parent_id": child["parent_id"],
                        "country": child["country"],
                        "children": build_tree(cid, visited),
                    })
                return out

            tree_children = build_tree(org_id, {org_id})
            return 200, {
                "ok": True,
                "org_id": org_id,
                "node_type": root["node_type"],
                "descendant_ids": descendants,
                "children": tree_children,
            }

    # -------------------- #03 门店营业状态变更 --------------------
    def update_store_status(self, store_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            event_id = str(payload.get("event_id") or "").strip()
            status = str(payload.get("status") or "").strip().upper()
            reason = str(payload.get("reason") or "")
            eff_raw = raw_iso(payload.get("effective_from"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), eff_raw)
            eff_norm = norm_iso(eff_raw)
            rec_norm = norm_iso(rec_raw)
            if not store_id or status not in _VALID_STORE_STATUSES:
                return 400, {"ok": False, "error": "INVALID_STORE_STATUS"}
            if not event_id:
                event_id = f"ST_{store_id}_{status}_{eff_norm}_{rec_norm}"
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT store_id, status FROM store_status_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if existing is not None:
                return 200, {"ok": True, "store_id": existing["store_id"], "status": existing["status"], "duplicate": True}
            conn.execute(
                """
                INSERT INTO store_status_events(
                    event_id, store_id, status, reason,
                    effective_from, effective_from_raw, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, store_id, status, reason, eff_norm, eff_raw, rec_norm, rec_raw),
            )
        return 200, {"ok": True, "store_id": store_id, "status": status}

    # -------------------- #04 骑手档案注册与更新 --------------------
    def upsert_rider(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            rider_id = str(payload.get("rider_id") or "").strip()
            agent_id = payload.get("agent_id")
            agent_id = str(agent_id).strip() if agent_id not in (None, "") else None
            country = str(payload.get("country") or "").strip().upper() or None
            tier = str(payload.get("tier") or "STANDARD").strip().upper()
            eff_raw = raw_iso(payload.get("effective_from"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), eff_raw)
            eff_norm = norm_iso(eff_raw)
            rec_norm = norm_iso(rec_raw)
            if not rider_id or tier not in _VALID_RIDER_TIERS:
                return 400, {"ok": False, "error": "INVALID_RIDER_PAYLOAD"}
            event_key = str(payload.get("event_id") or payload.get("change_id") or f"{rider_id}|{agent_id}|{tier}|{eff_norm}|{rec_norm}")
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO rider_events(
                    event_key, rider_id, agent_id, country, tier,
                    effective_from, effective_from_raw, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_key, rider_id, agent_id, country, tier, eff_norm, eff_raw, rec_norm, rec_raw),
            )
        return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}

    # -------------------- #05 国家清结算规则发布 --------------------
    def publish_rule(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            rule_id = str(payload.get("rule_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
            currency_decimals = int(payload.get("currency_decimals", 2))
            tax_mode = str(payload.get("tax_mode") or "INCLUSIVE").strip().upper()
            if not rule_id or not country or not settlement_currency or tax_mode not in _VALID_TAX_MODES:
                return 400, {"ok": False, "error": "INVALID_RULE_PAYLOAD"}
            eff_raw = raw_iso(payload.get("effective_from"), now_iso())
            eff_norm = norm_iso(eff_raw)
            eff_to_raw = raw_iso(payload.get("effective_to"), None)
            eff_to_norm = norm_iso(eff_to_raw) if eff_to_raw else None
            pub_raw = raw_iso(payload.get("published_at"), eff_raw)
            pub_norm = norm_iso(pub_raw)

            default_tax_raw = payload.get("default_tax_rate")
            if default_tax_raw is None:
                default_tax_raw = payload.get("tax_rate", "0")
            default_tax = fmt_rate(to_dec(default_tax_raw, "default_tax_rate"))
            cat_rates_in = payload.get("category_tax_rates") or {}
            cat_rates = {str(k).upper(): fmt_rate(to_dec(v, f"category_tax_rates.{k}")) for k, v in cat_rates_in.items()}
            delay_days = int(payload.get("settlement_delay_days", 0))
            comm_tiers = payload.get("commission_tiers") or []
            rebate_tiers = payload.get("annual_rebate_tiers") or []
            ext_config = payload.get("ext_config") if isinstance(payload.get("ext_config"), dict) else {}
        except (ValidationError, ValueError, TypeError) as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO rules(
                    rule_id, country, settlement_currency, currency_decimals,
                    effective_from, effective_from_raw, effective_to, effective_to_raw,
                    published_at, published_at_raw, tax_mode, default_tax_rate,
                    category_tax_rates_json, settlement_delay_days,
                    commission_tiers_json, annual_rebate_tiers_json, ext_config_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rule_id) DO NOTHING
                """,
                (
                    rule_id, country, settlement_currency, currency_decimals,
                    eff_norm, eff_raw, eff_to_norm, eff_to_raw,
                    pub_norm, pub_raw, tax_mode, default_tax,
                    json.dumps(cat_rates, ensure_ascii=False), delay_days,
                    json.dumps(comm_tiers, ensure_ascii=False),
                    json.dumps(rebate_tiers, ensure_ascii=False),
                    json.dumps(ext_config, ensure_ascii=False),
                ),
            )
        return 200, {"ok": True, "rule_id": rule_id}

    # -------------------- #06 查询当前命中规则 --------------------
    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        country = (query.get("country") or "").strip().upper()
        at_raw = query.get("at")
        as_of_raw = query.get("as_of")
        if not country or not at_raw:
            return 400, {"ok": False, "error": "MISSING_COUNTRY_OR_AT"}
        try:
            at_norm = norm_iso(at_raw)
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            rule = get_active_rule(conn, country, at_norm, as_of=as_of_norm)
            if rule is None:
                return 404, {"ok": False, "error": "RULE_NOT_FOUND"}
            return 200, {
                "ok": True,
                "rule_id": rule["rule_id"],
                "country": rule["country"],
                "settlement_currency": rule["settlement_currency"],
                "currency_decimals": rule["currency_decimals"],
                "tax_mode": rule["tax_mode"],
            }

    # -------------------- #07 创建订单 --------------------
    def create_order(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            event_id = str(payload.get("event_id") or "").strip()
            order_id = str(payload.get("order_id") or "").strip()
            channel = str(payload.get("channel") or "APP").strip()
            country = str(payload.get("country") or "").strip().upper()
            store_id = str(payload.get("store_id") or "").strip()
            rider_id = payload.get("rider_id")
            rider_id = str(rider_id).strip() if rider_id not in (None, "") else None
            order_currency = str(payload.get("order_currency") or "").strip().upper()
            lines = payload.get("lines")
            if not order_id or not country or not store_id or not isinstance(lines, list) or not lines:
                return 400, {"ok": False, "error": "INVALID_ORDER_PAYLOAD"}
            if not event_id:
                event_id = f"EVT_CREATE_{order_id}"

            ordered_raw = raw_iso(payload.get("ordered_at"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), ordered_raw)
            ordered_norm = norm_iso(ordered_raw)
            rec_norm = norm_iso(rec_raw)

            customer_paid = to_dec(payload.get("customer_paid"), "customer_paid")
            if customer_paid < ZERO:
                return 400, {"ok": False, "error": "NEGATIVE_CUSTOMER_PAID"}
            for i, ln in enumerate(lines):
                up = to_dec(ln.get("unit_price"), f"lines[{i}].unit_price")
                qty = to_dec(ln.get("qty"), f"lines[{i}].qty")
                if up < ZERO or qty <= ZERO:
                    return 400, {"ok": False, "error": "INVALID_LINE_AMOUNT"}

            delivery_pricing = payload.get("delivery_pricing") or {}
            for dk in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
                if delivery_pricing.get(dk) is not None and to_dec(delivery_pricing.get(dk), dk) < ZERO:
                    return 400, {"ok": False, "error": f"NEGATIVE_{dk.upper()}"}

            tax_charged_override = (
                to_dec(payload.get("tax_charged"), "tax_charged")
                if payload.get("tax_charged") is not None
                else None
            )
            if tax_charged_override is not None and tax_charged_override < ZERO:
                return 400, {"ok": False, "error": "NEGATIVE_TAX_CHARGED"}

            fx_rate = to_dec(payload.get("fx_rate"), "fx_rate") if payload.get("fx_rate") is not None else None
            if fx_rate is not None and fx_rate <= ZERO:
                return 400, {"ok": False, "error": "INVALID_FX_RATE"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            # 1) 幂等检查
            prev = self._get_processed_event(conn, event_id)
            if prev is not None:
                dup_resp = dict(prev)
                dup_resp["duplicate"] = True
                return 200, dup_resp

            existing_order = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if existing_order is not None:
                return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": existing_order["status"]}

            # 2) 门店营业状态检查（非 ACTIVE 拒单 409）
            store_status = get_store_status(conn, store_id, at=ordered_norm)
            if store_status != "ACTIVE":
                return 409, {"ok": False, "error": "STORE_NOT_ACTIVE", "store_status": store_status}

            # 3) 解析规则与组织归属快照
            rule = get_active_rule(conn, country, ordered_norm)
            if rule is None:
                return 400, {"ok": False, "error": "NO_ACTIVE_RULE", "country": country}
            decimals = rule["currency_decimals"]
            settlement_currency = rule["settlement_currency"]
            if not order_currency:
                order_currency = settlement_currency
            if order_currency != settlement_currency:
                if fx_rate is not None:
                    fx_used = fx_rate
                else:
                    fx_row = lookup_fx_rate(conn, order_currency, settlement_currency, ordered_raw[:10])
                    if fx_row is None:
                        return 400, {"ok": False, "error": "FX_RATE_NOT_FOUND", "base": order_currency, "quote": settlement_currency}
                    fx_used = fx_row["rate"]
                # 将订单商品行、配送费、税覆盖统一按锁定牌价折算为结算币种
                lines = [
                    {**ln, "unit_price": fmt(to_dec(ln["unit_price"]) * fx_used, decimals)}
                    for ln in lines
                ]
                delivery_pricing = {
                    k: (fmt(to_dec(v) * fx_used, decimals) if v is not None else v)
                    for k, v in delivery_pricing.items()
                }
                if tax_charged_override is not None:
                    tax_charged_override = quantize(tax_charged_override * fx_used, decimals)
            else:
                fx_used = fx_rate if fx_rate is not None else Decimal("1")

            merchant_id, agent_id = resolve_store_attribution(conn, store_id, at=ordered_norm)
            if not agent_id and rider_id:
                rider_info = get_rider(conn, rider_id, at=ordered_norm)
                agent_id = rider_info.get("agent_id") or ""

            # 4) 核销优惠券与原子扣减活动预算池（BEGIN IMMEDIATE 串行防超支）
            raw_goods_base = ZERO
            for ln in lines:
                raw_goods_base += quantize(to_dec(ln["unit_price"]) * to_dec(ln["qty"]), decimals)

            coupons_in = payload.get("coupons") or []
            applied_coupons: list[dict[str, Any]] = []
            cpn_total_disc = ZERO
            cpn_plat_share = ZERO
            cpn_agent_share = ZERO
            cpn_merch_share = ZERO
            seen_coupon_ids: set[str] = set()

            for cpn in coupons_in:
                if not isinstance(cpn, dict):
                    continue
                coupon_id = str(cpn.get("coupon_id") or "").strip() or None
                if coupon_id and coupon_id in seen_coupon_ids:
                    return 409, {"ok": False, "error": "DUPLICATE_COUPON_IN_ORDER", "coupon_id": coupon_id}
                if coupon_id:
                    seen_coupon_ids.add(coupon_id)

                bound = None
                if coupon_id:
                    bound = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
                if bound is not None:
                    if bound["status"] != "ISSUED":
                        return 409, {"ok": False, "error": "COUPON_ALREADY_USED", "coupon_id": coupon_id}
                    if bound["expires_at"] and ordered_norm > bound["expires_at"]:
                        return 409, {"ok": False, "error": "COUPON_EXPIRED", "coupon_id": coupon_id}
                    campaign_id = bound["campaign_id"]
                    discount_amt = quantize(to_dec(bound["discount_amount"]), decimals)
                else:
                    campaign_id = str(cpn.get("campaign_id") or "").strip() or None
                    discount_amt = quantize(to_dec(cpn.get("discount_amount", "0"), "coupons.discount_amount"), decimals)

                if discount_amt <= ZERO:
                    continue

                camp_row = None
                if campaign_id:
                    camp_row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
                    if camp_row is None:
                        return 400, {"ok": False, "error": "CAMPAIGN_NOT_FOUND", "campaign_id": campaign_id}
                    if ordered_norm < camp_row["effective_from"]:
                        return 409, {"ok": False, "error": "CAMPAIGN_NOT_STARTED", "campaign_id": campaign_id}
                    if camp_row["effective_to"] and ordered_norm > camp_row["effective_to"]:
                        return 409, {"ok": False, "error": "CAMPAIGN_EXPIRED", "campaign_id": campaign_id}
                    min_amt = to_dec(camp_row["min_order_amount"], allow_none=True)
                    if min_amt > ZERO and raw_goods_base < min_amt:
                        return 409, {"ok": False, "error": "BELOW_CAMPAIGN_MIN_ORDER", "campaign_id": campaign_id}

                if cpn.get("platform_ratio") is not None or cpn.get("merchant_ratio") is not None:
                    p_r = to_dec(cpn.get("platform_ratio", "0"), allow_none=True)
                    a_r = to_dec(cpn.get("agent_ratio", "0"), allow_none=True)
                    m_r = to_dec(cpn.get("merchant_ratio", "0"), allow_none=True)
                elif camp_row is not None:
                    p_r = to_dec(camp_row["platform_ratio"])
                    a_r = to_dec(camp_row["agent_ratio"])
                    m_r = to_dec(camp_row["merchant_ratio"])
                else:
                    p_r, a_r, m_r = ZERO, ZERO, ONE

                if (p_r + a_r + m_r) != ONE:
                    return 400, {"ok": False, "error": "INVALID_COUPON_RATIO_SUM"}

                if cpn.get("allowed_categories") is not None:
                    allowed_cats = [str(c).upper() for c in (cpn.get("allowed_categories") or [])]
                elif camp_row is not None:
                    allowed_cats = [str(c).upper() for c in json.loads(camp_row["allowed_categories_json"] or "[]")]
                else:
                    allowed_cats = []

                d_plat = quantize(discount_amt * p_r, decimals)
                d_agent = quantize(discount_amt * a_r, decimals)
                d_merch = discount_amt - d_plat - d_agent
                budget_need = d_plat + d_agent

                if camp_row is not None:
                    cap = to_dec(camp_row["budget_cap"])
                    used_rows = conn.execute(
                        "SELECT amount FROM campaign_usages WHERE campaign_id = ?", (campaign_id,)
                    ).fetchall()
                    used = sum((to_dec(ur["amount"]) for ur in used_rows), ZERO)
                    if used + budget_need > cap:
                        return 409, {"ok": False, "error": "CAMPAIGN_BUDGET_EXCEEDED", "campaign_id": campaign_id}
                    conn.execute(
                        """
                        INSERT INTO campaign_usages(campaign_id, order_id, coupon_id, amount, reason, recorded_at)
                        VALUES (?, ?, ?, ?, 'ORDER_APPLY', ?)
                        """,
                        (campaign_id, order_id, coupon_id, fmt(budget_need, decimals), rec_norm),
                    )

                if bound is not None:
                    conn.execute(
                        "UPDATE coupons SET status = 'USED', used_order_id = ? WHERE coupon_id = ?",
                        (order_id, coupon_id),
                    )

                cpn_total_disc += discount_amt
                cpn_plat_share += d_plat
                cpn_agent_share += d_agent
                cpn_merch_share += d_merch
                applied_coupons.append({
                    "coupon_id": coupon_id,
                    "campaign_id": campaign_id,
                    "discount_amount": discount_amt,
                    "platform_share": d_plat,
                    "agent_share": d_agent,
                    "merchant_share": d_merch,
                    "allowed_categories": allowed_cats,
                })

            # 5) 逐行分摊优惠券并计算含税/不含税额
            comp_lines, goods_gross, goods_net, raw_goods_net, goods_tax, tax_breakdown = compute_tax_and_lines_with_discounts(
                lines=lines,
                tax_mode=rule["tax_mode"],
                default_tax_rate=rule["default_tax_rate"],
                category_tax_rates=rule["category_tax_rates"],
                decimals=decimals,
                applied_coupons=applied_coupons,
                tax_charged_override=tax_charged_override,
            )

            comm_base_mode = str(rule["ext_config"].get("commission_base_mode") or "").upper()
            commission_base_net = raw_goods_net if comm_base_mode == "GROSS_EX_TAX" else goods_net

            ctr = resolve_contract_override(conn, store_id, merchant_id, ordered_norm)
            delay_days = (
                ctr["settlement_delay_days"]
                if (ctr is not None and ctr["settlement_delay_days"] is not None)
                else rule["settlement_delay_days"]
            )
            contract_id_used = ctr["contract_id"] if ctr is not None else None

            cust_paid_settled = quantize(customer_paid * fx_used, decimals) if order_currency != settlement_currency else quantize(customer_paid, decimals)

            conn.execute(
                """
                INSERT INTO orders(
                    order_id, create_event_id, channel, country, store_id,
                    merchant_id_at_occurrence, agent_id_at_occurrence, rider_id,
                    order_currency, settlement_currency, currency_decimals, fx_rate_used,
                    rule_id_used, tax_mode, status, funds_stage,
                    goods_gross, goods_net, tax_amount, tax_breakdown_json,
                    delivery_pricing_json, customer_paid_raw, customer_paid_settled,
                    merchant_net, platform_net, agent_net, rider_net,
                    settlement_delay_days, ordered_at, ordered_at_raw,
                    recorded_at, recorded_at_raw, raw_payload_json,
                    coupon_discount_total, coupon_platform_share, coupon_agent_share, coupon_merchant_share,
                    coupons_json, commission_base_net, contract_id_used
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id, event_id, channel, country, store_id,
                    merchant_id, agent_id, rider_id,
                    order_currency, settlement_currency, decimals, fmt_rate(fx_used, min_decimals=4),
                    rule["rule_id"], rule["tax_mode"], "CREATED", "NONE",
                    fmt(goods_gross, decimals), fmt(goods_net, decimals), fmt(goods_tax, decimals),
                    json.dumps(format_tax_breakdown(tax_breakdown, decimals), ensure_ascii=False),
                    json.dumps(delivery_pricing, ensure_ascii=False),
                    fmt(customer_paid, decimals), fmt(cust_paid_settled, decimals),
                    fmt(ZERO, decimals), fmt(ZERO, decimals), fmt(ZERO, decimals), fmt(ZERO, decimals),
                    delay_days, ordered_norm, ordered_raw,
                    rec_norm, rec_raw, json.dumps(payload, ensure_ascii=False),
                    fmt(cpn_total_disc, decimals), fmt(cpn_plat_share, decimals),
                    fmt(cpn_agent_share, decimals), fmt(cpn_merch_share, decimals),
                    json.dumps([
                        {
                            "coupon_id": c["coupon_id"],
                            "campaign_id": c["campaign_id"],
                            "discount_amount": fmt(c["discount_amount"], decimals),
                            "platform_share": fmt(c["platform_share"], decimals),
                            "agent_share": fmt(c["agent_share"], decimals),
                            "merchant_share": fmt(c["merchant_share"], decimals),
                        }
                        for c in applied_coupons
                    ], ensure_ascii=False),
                    fmt(commission_base_net, decimals),
                    contract_id_used,
                ),
            )

            for ln in comp_lines:
                conn.execute(
                    """
                    INSERT INTO order_lines(
                        order_id, line_id, sku, category, unit_price, qty,
                        line_gross, line_net, line_tax, tax_rate,
                        discount_total, discount_merchant, discount_platform, discount_agent,
                        effective_gross, effective_net, effective_tax
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id, ln["line_id"], ln["sku"], ln["category"],
                        fmt(ln["unit_price"], decimals), format(ln["qty"], "f"),
                        fmt(ln["line_gross"], decimals), fmt(ln["line_net"], decimals),
                        fmt(ln["line_tax"], decimals), fmt_rate(ln["tax_rate"]),
                        fmt(ln["discount_total"], decimals), fmt(ln["discount_merchant"], decimals),
                        fmt(ln["discount_platform"], decimals), fmt(ln["discount_agent"], decimals),
                        fmt(ln["effective_gross"], decimals), fmt(ln["effective_net"], decimals),
                        fmt(ln["effective_tax"], decimals),
                    ),
                )

            resp: dict[str, Any] = {
                "ok": True,
                "order_id": order_id,
                "duplicate": False,
                "status": "CREATED",
            }
            self._save_processed_event(conn, event_id, "CREATE", order_id, rec_norm, resp)

            # 6) 汇合先期到达的乱序事件（complete / cancel；refund 等到 complete 后自动触发）
            staged_rows = conn.execute(
                """
                SELECT id, event_id, event_type, payload_json
                FROM staged_events
                WHERE order_id = ? AND processed = 0 AND event_type IN ('COMPLETE', 'CANCEL')
                ORDER BY occurred_at ASC, recorded_at ASC, id ASC
                """,
                (order_id,),
            ).fetchall()
            for srow in staged_rows:
                conn.execute("UPDATE staged_events SET processed = 1 WHERE id = ?", (srow["id"],))
                spayload = json.loads(srow["payload_json"])
                cur_status = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()["status"]
                if cur_status != "CREATED":
                    continue
                if srow["event_type"] == "COMPLETE":
                    st_code, st_resp = self._apply_complete_in_tx(conn, order_id, spayload, is_drain=True)
                    if st_code == 200:
                        resp = {**resp, "status": st_resp["status"], "splits": st_resp["splits"]}
                elif srow["event_type"] == "CANCEL":
                    st_code, st_resp = self._apply_cancel_in_tx(conn, order_id, spayload, is_drain=True)
                    if st_code == 200:
                        resp = {**resp, "status": st_resp["status"], "splits": st_resp["splits"]}

            return 200, resp

    # -------------------- #08 订单完单履约结算 --------------------
    def complete_order(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            event_id = str(payload.get("event_id") or "").strip() or f"EVT_CMP_{order_id}"
            comp_raw = raw_iso(payload.get("completed_at"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), comp_raw)
            comp_norm = norm_iso(comp_raw)
            rec_norm = norm_iso(rec_raw)
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            prev = self._get_processed_event(conn, event_id)
            if prev is not None and prev.get("status") != "PENDING_CREATE":
                dup_resp = dict(prev)
                dup_resp["duplicate"] = True
                return 200, dup_resp

            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order_row is None:
                # 乱序暂存
                if prev is not None:
                    return 202, {**prev, "duplicate": True}
                conn.execute(
                    """
                    INSERT OR IGNORE INTO staged_events(event_id, order_id, event_type, payload_json, occurred_at, recorded_at, processed)
                    VALUES (?, ?, 'COMPLETE', ?, ?, ?, 0)
                    """,
                    (event_id, order_id, json.dumps(payload, ensure_ascii=False), comp_norm, rec_norm),
                )
                staged_resp = {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
                self._save_processed_event(conn, event_id, "COMPLETE", order_id, rec_norm, staged_resp)
                return 202, staged_resp

            return self._apply_complete_in_tx(conn, order_id, payload, is_drain=False)

    def _apply_complete_in_tx(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        payload: dict[str, Any],
        *,
        is_drain: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        event_id = str(payload.get("event_id") or f"EVT_CMP_{order_id}").strip()
        comp_raw = raw_iso(payload.get("completed_at"), now_iso())
        rec_raw = raw_iso(payload.get("recorded_at"), comp_raw)
        comp_norm = norm_iso(comp_raw)
        rec_norm = norm_iso(rec_raw)

        if order_row["status"] == "COMPLETED":
            decimals = int(order_row["currency_decimals"])
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": "COMPLETED",
                "settlement_currency": order_row["settlement_currency"],
                "splits": {
                    "customer_paid": fmt(order_row["customer_paid_settled"], decimals),
                    "merchant_net": fmt(order_row["merchant_net"], decimals),
                    "platform_net": fmt(order_row["platform_net"], decimals),
                    "agent_net": fmt(order_row["agent_net"], decimals),
                    "rider_net": fmt(order_row["rider_net"], decimals),
                    "tax_amount": fmt(order_row["tax_amount"], decimals),
                },
            }
        if order_row["status"] == "CANCELLED":
            return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED"}

        decimals = int(order_row["currency_decimals"])
        rule = get_rule_by_id(conn, order_row["rule_id_used"])
        if rule is None:
            return 400, {"ok": False, "error": "RULE_NOT_FOUND"}

        rider_id = str(payload.get("rider_id") or order_row["rider_id"] or "").strip() or None
        rider_info = get_rider(conn, rider_id, at=comp_norm)
        agent_id = order_row["agent_id_at_occurrence"] or rider_info.get("agent_id") or ""
        merchant_id = order_row["merchant_id_at_occurrence"]
        country = order_row["country"]
        period = resolve_open_period(conn, country, period_of(comp_norm), rec_norm)

        # 按专属协议（门店 > 商家 > 国家规则）解析超额累进阶梯
        ctr = resolve_contract_override(conn, order_row["store_id"], merchant_id, comp_norm)
        comm_tiers = (ctr["commission_tiers"] if (ctr is not None and ctr["commission_tiers"]) else rule["commission_tiers"])
        delay_days = (
            ctr["settlement_delay_days"]
            if (ctr is not None and ctr["settlement_delay_days"] is not None)
            else int(order_row["settlement_delay_days"] or rule["settlement_delay_days"])
        )

        cum_gmv = self._monthly_merchant_gmv(conn, merchant_id, country, period)
        comm_base = to_dec(order_row["commission_base_net"]) or to_dec(order_row["goods_net"])
        platform_comm, agent_comm, p_rate, a_rate = compute_progressive_commission(
            comm_tiers, cum_gmv, comm_base, decimals
        )

        tax_amount = to_dec(order_row["tax_amount"])
        customer_paid = to_dec(order_row["customer_paid_settled"])
        delivery_pricing = json.loads(order_row["delivery_pricing_json"] or "{}")
        cpn_plat_share = to_dec(order_row["coupon_platform_share"], allow_none=True)
        cpn_agent_share = to_dec(order_row["coupon_agent_share"], allow_none=True)

        rider_net, cust_delivery_fee, gold_bonus = compute_rider_payout(
            delivery_pricing, rider_info["tier"], rule["ext_config"], decimals, base_only=False
        )
        delivery_subsidy = rider_net - cust_delivery_fee

        platform_net = platform_comm - delivery_subsidy - cpn_plat_share
        agent_net = agent_comm - cpn_agent_share
        # 五方严格守恒：尾差轧入商家净额
        merchant_net = customer_paid - platform_net - agent_net - rider_net - tax_amount

        release_eligible_at = add_days_norm(comp_norm, delay_days)
        entry_id = self._next_entry_id(conn)

        conn.execute(
            """
            UPDATE orders SET
                rider_id = ?, agent_id_at_occurrence = ?, status = 'COMPLETED',
                funds_stage = 'PENDING',
                merchant_net = ?, platform_net = ?, agent_net = ?, rider_net = ?,
                commission_rate_platform = ?, commission_rate_agent = ?,
                platform_commission_raw = ?, agent_commission_raw = ?,
                delivery_subsidy = ?, settlement_delay_days = ?,
                completed_at = ?, completed_at_raw = ?,
                release_eligible_at = ?, finalized_recorded_at = ?, period = ?
            WHERE order_id = ?
            """,
            (
                rider_id, agent_id,
                fmt(merchant_net, decimals), fmt(platform_net, decimals),
                fmt(agent_net, decimals), fmt(rider_net, decimals),
                fmt_rate(p_rate), fmt_rate(a_rate),
                fmt(platform_comm, decimals), fmt(agent_comm, decimals),
                fmt(delivery_subsidy, decimals), delay_days,
                comp_norm, comp_raw, release_eligible_at, rec_norm, period, order_id,
            ),
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        conn.execute(
            """
            INSERT INTO ledger_entries(
                entry_id, order_id, entry_type, period, country, currency,
                store_id, merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                funds_pool, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw,
                explanation, commission_base_delta, platform_comm_delta, agent_comm_delta, meta_json
            ) VALUES (?, ?, 'SETTLEMENT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id, order_id, period, country, order_row["settlement_currency"],
                order_row["store_id"], merchant_id, agent_id, rider_id,
                fmt(merchant_net, decimals), fmt(platform_net, decimals),
                fmt(agent_net, decimals), fmt(rider_net, decimals),
                fmt(tax_amount, decimals), fmt(customer_paid, decimals),
                comp_norm, comp_raw, rec_norm, rec_raw,
                "Order completion settlement",
                fmt(comm_base, decimals), fmt(platform_comm, decimals), fmt(agent_comm, decimals),
                json.dumps({
                    "rider_tier": rider_info["tier"],
                    "gold_bonus": fmt(gold_bonus, decimals),
                    "delivery_subsidy": fmt(delivery_subsidy, decimals),
                    "platform_rate": fmt_rate(p_rate),
                    "agent_rate": fmt_rate(a_rate),
                    "cumulative_gmv_before": fmt(cum_gmv, decimals),
                    "contract_id": ctr["contract_id"] if ctr else None,
                    "coupon_platform_share": fmt(cpn_plat_share, decimals),
                    "coupon_agent_share": fmt(cpn_agent_share, decimals),
                }, ensure_ascii=False),
            ),
        )

        resp = {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "COMPLETED",
            "settlement_currency": order_row["settlement_currency"],
            "splits": {
                "customer_paid": fmt(customer_paid, decimals),
                "merchant_net": fmt(merchant_net, decimals),
                "platform_net": fmt(platform_net, decimals),
                "agent_net": fmt(agent_net, decimals),
                "rider_net": fmt(rider_net, decimals),
                "tax_amount": fmt(tax_amount, decimals),
            },
        }
        if is_drain:
            conn.execute(
                "UPDATE processed_events SET result_json = ? WHERE event_id = ?",
                (json.dumps(resp, ensure_ascii=False), event_id),
            )
        else:
            self._save_processed_event(conn, event_id, "COMPLETE", order_id, rec_norm, resp)

        # 汇合先期到达的乱序退款事件（REFUND）
        staged_refunds = conn.execute(
            """
            SELECT id, payload_json FROM staged_events
            WHERE order_id = ? AND processed = 0 AND event_type = 'REFUND'
            ORDER BY occurred_at ASC, recorded_at ASC, id ASC
            """,
            (order_id,),
        ).fetchall()
        for sref in staged_refunds:
            conn.execute("UPDATE staged_events SET processed = 1 WHERE id = ?", (sref["id"],))
            self._apply_refund_in_tx(conn, order_id, json.loads(sref["payload_json"]), is_drain=True)

        return 200, resp

    # -------------------- #09 订单取消与违约餐损结算 --------------------
    def cancel_order(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            event_id = str(payload.get("event_id") or "").strip() or f"EVT_CAN_{order_id}"
            stage = str(payload.get("stage") or "").strip().upper()
            fault_party = str(payload.get("fault_party") or "").strip().upper()
            if stage not in _VALID_CANCEL_STAGES or fault_party not in _VALID_FAULT_PARTIES:
                return 400, {"ok": False, "error": "INVALID_CANCEL_PAYLOAD"}
            can_raw = raw_iso(payload.get("cancelled_at"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), can_raw)
            can_norm = norm_iso(can_raw)
            rec_norm = norm_iso(rec_raw)
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            prev = self._get_processed_event(conn, event_id)
            if prev is not None and prev.get("status") != "PENDING_CREATE":
                dup_resp = dict(prev)
                dup_resp["duplicate"] = True
                return 200, dup_resp

            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order_row is None:
                if prev is not None:
                    return 202, {**prev, "duplicate": True}
                conn.execute(
                    """
                    INSERT OR IGNORE INTO staged_events(event_id, order_id, event_type, payload_json, occurred_at, recorded_at, processed)
                    VALUES (?, ?, 'CANCEL', ?, ?, ?, 0)
                    """,
                    (event_id, order_id, json.dumps(payload, ensure_ascii=False), can_norm, rec_norm),
                )
                staged_resp = {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
                self._save_processed_event(conn, event_id, "CANCEL", order_id, rec_norm, staged_resp)
                return 202, staged_resp

            return self._apply_cancel_in_tx(conn, order_id, payload, is_drain=False)

    def _apply_cancel_in_tx(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        payload: dict[str, Any],
        *,
        is_drain: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        event_id = str(payload.get("event_id") or f"EVT_CAN_{order_id}").strip()
        stage = str(payload.get("stage") or "").strip().upper()
        fault_party = str(payload.get("fault_party") or "").strip().upper()
        can_raw = raw_iso(payload.get("cancelled_at"), now_iso())
        rec_raw = raw_iso(payload.get("recorded_at"), can_raw)
        can_norm = norm_iso(can_raw)
        rec_norm = norm_iso(rec_raw)

        if order_row["status"] == "COMPLETED":
            return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED"}
        if order_row["status"] == "CANCELLED":
            decimals = int(order_row["currency_decimals"])
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": "CANCELLED",
                "splits": {
                    "customer_paid": fmt(order_row["customer_paid_settled"], decimals),
                    "merchant_net": fmt(order_row["merchant_net"], decimals),
                    "platform_net": fmt(order_row["platform_net"], decimals),
                    "agent_net": fmt(order_row["agent_net"], decimals),
                    "rider_net": fmt(order_row["rider_net"], decimals),
                    "tax_amount": fmt(order_row["tax_amount"], decimals),
                },
            }

        decimals = int(order_row["currency_decimals"])
        rule = get_rule_by_id(conn, order_row["rule_id_used"])
        if rule is None:
            return 400, {"ok": False, "error": "RULE_NOT_FOUND"}

        merchant_id = order_row["merchant_id_at_occurrence"]
        agent_id = order_row["agent_id_at_occurrence"]
        rider_id = order_row["rider_id"]
        country = order_row["country"]
        period = resolve_open_period(conn, country, period_of(can_norm), rec_norm)
        delivery_pricing = json.loads(order_row["delivery_pricing_json"] or "{}")

        lines = [
            {
                "category": r["category"],
                "line_gross": to_dec(r["line_gross"]),
                "line_net": to_dec(r["line_net"]),
                "line_tax": to_dec(r["line_tax"]),
                "tax_rate": to_dec(r["tax_rate"]),
            }
            for r in conn.execute("SELECT * FROM order_lines WHERE order_id = ? ORDER BY id ASC", (order_id,)).fetchall()
        ]

        customer_retained = ZERO
        merchant_net = ZERO
        platform_net = ZERO
        agent_net = ZERO
        rider_net = ZERO
        tax_amount = ZERO
        tax_breakdown: dict[str, Decimal] = {}
        p_rate = ZERO
        a_rate = ZERO

        if stage == "BEFORE_ACCEPT" or fault_party == "PLATFORM":
            # 全额无责取消：若为 BEFORE_ACCEPT，退还单次优惠券与活动预算池占用
            if stage == "BEFORE_ACCEPT":
                conn.execute(
                    "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL WHERE used_order_id = ?",
                    (order_id,),
                )
                usages = conn.execute(
                    "SELECT campaign_id, coupon_id, amount FROM campaign_usages WHERE order_id = ? AND reason = 'ORDER_APPLY'",
                    (order_id,),
                ).fetchall()
                for u in usages:
                    conn.execute(
                        """
                        INSERT INTO campaign_usages(campaign_id, order_id, coupon_id, amount, reason, recorded_at)
                        VALUES (?, ?, ?, ?, 'ORDER_CANCEL_REFUND', ?)
                        """,
                        (u["campaign_id"], order_id, u["coupon_id"], fmt(-to_dec(u["amount"]), decimals), rec_norm),
                    )
        elif fault_party == "MERCHANT":
            if stage == "RIDER_PICKED_UP":
                # 骑手空跑费仅取基础配送费（不含加成与附加费），商家承担
                rider_net, _, _ = compute_rider_payout(
                    delivery_pricing, "STANDARD", rule["ext_config"], decimals, base_only=True
                )
                merchant_net = -rider_net
        elif fault_party == "CUSTOMER":
            retention_rate = Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")
            goods_gross_ret, goods_net_ret, tax_ret, tax_breakdown = compute_cancel_goods_retention(
                lines=lines,
                tax_mode=order_row["tax_mode"] or rule["tax_mode"],
                retention_rate=retention_rate,
                total_goods_gross=to_dec(order_row["goods_gross"]),
                total_goods_net=to_dec(order_row["goods_net"]),
                total_tax=to_dec(order_row["tax_amount"]),
                decimals=decimals,
            )
            cum_gmv = self._monthly_merchant_gmv(conn, merchant_id, country, period)
            ctr = resolve_contract_override(conn, order_row["store_id"], merchant_id, can_norm)
            tiers = ctr["commission_tiers"] if (ctr is not None and ctr["commission_tiers"]) else rule["commission_tiers"]
            platform_comm, agent_net, p_rate, a_rate = compute_progressive_commission(
                tiers, cum_gmv, goods_net_ret, decimals
            )
            tax_amount = tax_ret

            if stage == "RIDER_PICKED_UP":
                rider_info = get_rider(conn, rider_id, at=can_norm)
                rider_net, cust_delivery_fee, _ = compute_rider_payout(
                    delivery_pricing, rider_info["tier"], rule["ext_config"], decimals, base_only=False
                )
                delivery_subsidy = rider_net - cust_delivery_fee
                customer_retained = goods_gross_ret + cust_delivery_fee
                platform_net = platform_comm - delivery_subsidy
            else:
                # PREPARING: 配送费全退，骑手得 0
                customer_retained = goods_gross_ret
                platform_net = platform_comm

            merchant_net = customer_retained - platform_net - agent_net - rider_net - tax_amount

        has_nonzero = any(v != ZERO for v in (customer_retained, merchant_net, platform_net, agent_net, rider_net, tax_amount))
        funds_stage = "PENDING" if has_nonzero else "NONE"
        release_eligible_at = add_days_norm(can_norm, rule["settlement_delay_days"]) if has_nonzero else None

        conn.execute(
            """
            UPDATE orders SET
                status = 'CANCELLED', funds_stage = ?,
                customer_paid_settled = ?, merchant_net = ?, platform_net = ?,
                agent_net = ?, rider_net = ?, tax_amount = ?,
                tax_breakdown_json = ?,
                commission_rate_platform = ?, commission_rate_agent = ?,
                cancelled_at = ?, cancelled_at_raw = ?,
                cancel_stage = ?, cancel_fault_party = ?,
                release_eligible_at = ?, finalized_recorded_at = ?, period = ?
            WHERE order_id = ?
            """,
            (
                funds_stage,
                fmt(customer_retained, decimals), fmt(merchant_net, decimals), fmt(platform_net, decimals),
                fmt(agent_net, decimals), fmt(rider_net, decimals), fmt(tax_amount, decimals),
                json.dumps(format_tax_breakdown(tax_breakdown, decimals), ensure_ascii=False),
                fmt_rate(p_rate), fmt_rate(a_rate),
                can_norm, can_raw, stage, fault_party,
                release_eligible_at, rec_norm, period, order_id,
            ),
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        if has_nonzero:
            entry_id = self._next_entry_id(conn)
            conn.execute(
                """
                INSERT INTO ledger_entries(
                    entry_id, order_id, entry_type, period, country, currency,
                    store_id, merchant_id, agent_id, rider_id,
                    merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                    funds_pool, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw,
                    explanation, meta_json
                ) VALUES (?, ?, 'CANCEL_SETTLEMENT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id, order_id, period, country, order_row["settlement_currency"],
                    order_row["store_id"], merchant_id, agent_id, rider_id,
                    fmt(merchant_net, decimals), fmt(platform_net, decimals),
                    fmt(agent_net, decimals), fmt(rider_net, decimals),
                    fmt(tax_amount, decimals), fmt(customer_retained, decimals),
                    can_norm, can_raw, rec_norm, rec_raw,
                    f"Order cancel settlement (stage={stage}, fault={fault_party})",
                    json.dumps({"stage": stage, "fault_party": fault_party}, ensure_ascii=False),
                ),
            )

        resp = {
            "ok": True,
            "order_id": order_id,
            "status": "CANCELLED",
            "splits": {
                "customer_paid": fmt(customer_retained, decimals),
                "merchant_net": fmt(merchant_net, decimals),
                "platform_net": fmt(platform_net, decimals),
                "agent_net": fmt(agent_net, decimals),
                "rider_net": fmt(rider_net, decimals),
                "tax_amount": fmt(tax_amount, decimals),
            },
        }
        if is_drain:
            conn.execute(
                "UPDATE processed_events SET result_json = ? WHERE event_id = ?",
                (json.dumps(resp, ensure_ascii=False), event_id),
            )
        else:
            self._save_processed_event(conn, event_id, "CANCEL", order_id, rec_norm, resp)
        return 200, resp

    # -------------------- #10 担保期满待结算资金释放 --------------------
    def release_settlements(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            release_id = str(payload.get("release_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            until_raw = raw_iso(payload.get("release_until"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), until_raw)
            until_norm = norm_iso(until_raw)
            rec_norm = norm_iso(rec_raw)
            if not release_id or not until_norm:
                return 400, {"ok": False, "error": "INVALID_RELEASE_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT release_id, released_orders_count FROM releases WHERE release_id = ?",
                (release_id,),
            ).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "release_id": release_id,
                    "released_orders_count": int(existing["released_orders_count"]),
                    "duplicate": True,
                }

            clauses = ["funds_stage = 'PENDING'", "release_eligible_at IS NOT NULL", "release_eligible_at <= ?"]
            params: list[Any] = [until_norm]
            if country:
                clauses.append("country = ?")
                params.append(country)

            rows = conn.execute(
                f"""
                SELECT order_id, country, settlement_currency, currency_decimals, store_id,
                       merchant_id_at_occurrence, agent_id_at_occurrence,
                       beneficiary_merchant_id, beneficiary_agent_id
                FROM orders WHERE {' AND '.join(clauses)}
                """,
                params,
            ).fetchall()
            order_ids = [r["order_id"] for r in rows]

            if order_ids:
                placeholders = ",".join("?" for _ in order_ids)
                conn.execute(
                    f"""
                    UPDATE orders SET funds_stage = 'RELEASED', release_id = ?, released_at = ?
                    WHERE order_id IN ({placeholders})
                    """,
                    [release_id, rec_norm, *order_ids],
                )
                conn.execute(
                    f"""
                    UPDATE ledger_entries SET funds_pool = 'SETTLED', release_id = ?, released_at = ?
                    WHERE order_id IN ({placeholders}) AND funds_pool = 'PENDING'
                    """,
                    [release_id, rec_norm, *order_ids],
                )
                # 若承债过户发生在原订单所属期间封账之后，则在当前未关账期间写入零和划转分录
                for orow in rows:
                    bm = orow["beneficiary_merchant_id"]
                    ba = orow["beneficiary_agent_id"] or ""
                    if not bm:
                        continue
                    dec = int(orow["currency_decimals"])
                    pend_rows = conn.execute(
                        """
                        SELECT merchant_id, agent_id, merchant_delta, agent_delta
                        FROM ledger_entries
                        WHERE order_id = ? AND merchant_id != ?
                        """,
                        (orow["order_id"], bm),
                    ).fetchall()
                    for pr in pend_rows:
                        md = to_dec(pr["merchant_delta"])
                        ad = to_dec(pr["agent_delta"])
                        if md == ZERO and ad == ZERO:
                            continue
                        tp = resolve_open_period(conn, orow["country"], rec_norm[:7], rec_norm)
                        clearing = md + ad
                        # 原商家/代理转出（platform_delta 充当内部清结算中转科目，保证单行严格五方和为 0）
                        eid1 = self._next_entry_id(conn)
                        conn.execute(
                            """
                            INSERT INTO ledger_entries(
                                entry_id, order_id, entry_type, period, country, currency,
                                store_id, merchant_id, agent_id, rider_id,
                                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                                funds_pool, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw,
                                explanation, released_at, ref_id, meta_json
                            ) VALUES (?, ?, 'TRANSFER_OUT', ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, '0', '0', '0', 'SETTLED', ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                eid1, orow["order_id"], tp, orow["country"], orow["settlement_currency"],
                                orow["store_id"], pr["merchant_id"], pr["agent_id"],
                                fmt(-md, dec), fmt(clearing, dec), fmt(-ad, dec),
                                rec_norm, rec_raw, rec_norm, rec_raw,
                                f"ASSUME_LIABILITIES pending transfer out to {bm}", rec_norm, release_id,
                                json.dumps({"to_merchant_id": bm}, ensure_ascii=False),
                            ),
                        )
                        # 新商家/代理承接（与 TRANSFER_OUT 的中转科目严格对冲归零）
                        eid2 = self._next_entry_id(conn)
                        conn.execute(
                            """
                            INSERT INTO ledger_entries(
                                entry_id, order_id, entry_type, period, country, currency,
                                store_id, merchant_id, agent_id, rider_id,
                                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                                funds_pool, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw,
                                explanation, released_at, ref_id, meta_json
                            ) VALUES (?, ?, 'TRANSFER_IN', ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, '0', '0', '0', 'SETTLED', ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                eid2, orow["order_id"], tp, orow["country"], orow["settlement_currency"],
                                orow["store_id"], bm, ba,
                                fmt(md, dec), fmt(-clearing, dec), fmt(ad, dec),
                                rec_norm, rec_raw, rec_norm, rec_raw,
                                f"ASSUME_LIABILITIES pending transfer in from {pr['merchant_id']}", rec_norm, release_id,
                                json.dumps({"from_merchant_id": pr["merchant_id"]}, ensure_ascii=False),
                            ),
                        )

            conn.execute(
                """
                INSERT INTO releases(release_id, country, release_until, recorded_at, released_orders_count)
                VALUES (?, ?, ?, ?, ?)
                """,
                (release_id, country, until_norm, rec_norm, len(order_ids)),
            )
            return 200, {
                "ok": True,
                "release_id": release_id,
                "released_orders_count": len(order_ids),
            }

    # -------------------- #11 实体多资金池账户查询 --------------------
    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        actor_id = get_actor_id()
        currency = (query.get("currency") or "").strip().upper()
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            nodes = get_org_snapshot(conn, at=as_of_norm, as_of=as_of_norm)
            if entity_id in ("PLATFORM", "HQ"):
                if actor_id not in ("HQ", "PLATFORM"):
                    return 403, {"ok": False, "error": "FORBIDDEN"}
                delta_col = "platform_delta"
                where_clause = "1=1"
                params: list[Any] = []
            elif entity_id == "TAX":
                if actor_id != "HQ":
                    return 403, {"ok": False, "error": "FORBIDDEN"}
                delta_col = "tax_delta"
                where_clause = "1=1"
                params = []
            elif entity_id in nodes:
                if not is_ancestor_or_self(nodes, actor_id, entity_id):
                    return 403, {"ok": False, "error": "FORBIDDEN"}
                ntype = nodes[entity_id]["node_type"]
                if ntype == "AGENT":
                    delta_col = "agent_delta"
                    where_clause = "agent_id = ?"
                elif ntype == "STORE":
                    delta_col = "merchant_delta"
                    where_clause = "store_id = ?"
                else:
                    delta_col = "merchant_delta"
                    where_clause = "merchant_id = ?"
                params = [entity_id]
            else:
                # 可能是骑手账户
                rider_info = get_rider(conn, entity_id, at=as_of_norm, as_of=as_of_norm)
                if actor_id != "HQ" and actor_id != entity_id:
                    if not rider_info.get("agent_id") or not is_ancestor_or_self(nodes, actor_id, rider_info["agent_id"]):
                        return 403, {"ok": False, "error": "FORBIDDEN"}
                delta_col = "rider_delta"
                where_clause = "rider_id = ?"
                params = [entity_id]

            if entity_id in nodes and nodes[entity_id]["node_type"] in ("MERCHANT", "AGENT", "STORE"):
                ntype = nodes[entity_id]["node_type"]
                eff_ccy = currency
                if not eff_ccy:
                    r0 = conn.execute(
                        f"SELECT currency FROM ledger_entries WHERE {where_clause} LIMIT 1", params
                    ).fetchone()
                    eff_ccy = r0["currency"] if r0 else "EUR"
                decimals = get_currency_decimals(conn, eff_ccy)
                pool = get_entity_pool_state(conn, entity_id, ntype, eff_ccy, as_of=as_of_norm)
                return 200, {
                    "ok": True,
                    "entity_id": entity_id,
                    "currency": eff_ccy,
                    "as_of": as_of_raw or None,
                    "pending_balance": fmt(pool["pending_balance"], decimals),
                    "settled_balance": fmt(pool["settled_balance"], decimals),
                    "frozen_balance": fmt(pool["frozen_balance"], decimals),
                    "debt_balance": fmt(pool["debt_balance"], decimals),
                    "withdrawn_total": fmt(pool["withdrawn_total"], decimals),
                    "pending_withdrawal": fmt(pool["pending_withdrawal"], decimals),
                    "available_balance": fmt(pool["available_balance"], decimals),
                }

            if delta_col == "rider_delta":
                eff_ccy = currency
                if not eff_ccy:
                    r0 = conn.execute(
                        f"SELECT currency FROM ledger_entries WHERE {where_clause} LIMIT 1", params
                    ).fetchone()
                    eff_ccy = r0["currency"] if r0 else "EUR"
                decimals = get_currency_decimals(conn, eff_ccy)
                pool = get_entity_pool_state(conn, entity_id, "RIDER", eff_ccy, as_of=as_of_norm)
                return 200, {
                    "ok": True,
                    "entity_id": entity_id,
                    "currency": eff_ccy,
                    "as_of": as_of_raw or None,
                    "pending_balance": fmt(pool["pending_balance"], decimals),
                    "settled_balance": fmt(pool["settled_balance"], decimals),
                    "frozen_balance": fmt(pool["frozen_balance"], decimals),
                    "debt_balance": fmt(pool["debt_balance"], decimals),
                    "withdrawn_total": fmt(pool["withdrawn_total"], decimals),
                    "pending_withdrawal": fmt(pool["pending_withdrawal"], decimals),
                    "available_balance": fmt(pool["available_balance"], decimals),
                }

            if currency:
                where_clause += " AND currency = ?"
                params.append(currency)
            if as_of_norm is not None:
                where_clause += " AND recorded_at <= ?"
                params.append(as_of_norm)

            rows = conn.execute(
                f"SELECT {delta_col} AS d, currency, funds_pool, released_at FROM ledger_entries WHERE {where_clause}",
                params,
            ).fetchall()

            eff_ccy = currency or (rows[0]["currency"] if rows else "EUR")
            decimals = get_currency_decimals(conn, eff_ccy)

            pending_bal = ZERO
            settled_bal = ZERO
            for r in rows:
                val = to_dec(r["d"])
                if as_of_norm is not None:
                    is_settled = r["funds_pool"] == "SETTLED" and (r["released_at"] is None or r["released_at"] <= as_of_norm)
                else:
                    is_settled = r["funds_pool"] == "SETTLED"
                if is_settled:
                    settled_bal += val
                else:
                    pending_bal += val

            frozen_bal = ZERO
            debt_bal = ZERO
            withdrawn = ZERO
            pending_wd = ZERO
            available = settled_bal - frozen_bal - withdrawn - pending_wd

            return 200, {
                "ok": True,
                "entity_id": entity_id,
                "currency": eff_ccy,
                "as_of": as_of_raw or None,
                "pending_balance": fmt(pending_bal, decimals),
                "settled_balance": fmt(settled_bal, decimals),
                "frozen_balance": fmt(frozen_bal, decimals),
                "debt_balance": fmt(debt_bal, decimals),
                "withdrawn_total": fmt(withdrawn, decimals),
                "pending_withdrawal": fmt(pending_wd, decimals),
                "available_balance": fmt(available, decimals),
            }

    # -------------------- #12 单笔订单拆解与账本解释 --------------------
    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        actor_id = get_actor_id()
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order_row is None:
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
            if as_of_norm is not None and order_row["recorded_at"] > as_of_norm:
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

            nodes = get_org_snapshot(conn, at=as_of_norm, as_of=as_of_norm)
            cur_merch, cur_agent = resolve_store_attribution(conn, order_row["store_id"], at=as_of_norm, as_of=as_of_norm)
            cur_merch = cur_merch or order_row["merchant_id_at_occurrence"]
            cur_agent = cur_agent or order_row["agent_id_at_occurrence"]

            allowed = (
                actor_id == "HQ"
                or actor_id == order_row["rider_id"]
                or is_ancestor_or_self(nodes, actor_id, order_row["store_id"])
                or is_ancestor_or_self(nodes, actor_id, order_row["merchant_id_at_occurrence"])
                or is_ancestor_or_self(nodes, actor_id, order_row["agent_id_at_occurrence"])
                or is_ancestor_or_self(nodes, actor_id, cur_merch)
                or is_ancestor_or_self(nodes, actor_id, cur_agent)
            )
            if not allowed:
                return 403, {"ok": False, "error": "FORBIDDEN"}

            decimals = int(order_row["currency_decimals"])
            le_clauses = ["order_id = ?"]
            le_params: list[Any] = [order_id]
            if as_of_norm is not None:
                le_clauses.append("recorded_at <= ?")
                le_params.append(as_of_norm)
            le_rows = conn.execute(
                f"SELECT * FROM ledger_entries WHERE {' AND '.join(le_clauses)} ORDER BY id ASC",
                le_params,
            ).fetchall()

            ledger_out: list[dict[str, Any]] = []
            sum_cust = ZERO
            sum_m = ZERO
            sum_p = ZERO
            sum_a = ZERO
            sum_r = ZERO
            sum_t = ZERO
            for lr in le_rows:
                sum_m += to_dec(lr["merchant_delta"])
                sum_p += to_dec(lr["platform_delta"])
                sum_a += to_dec(lr["agent_delta"])
                sum_r += to_dec(lr["rider_delta"])
                sum_t += to_dec(lr["tax_delta"])
                sum_cust += to_dec(lr["customer_cash_delta"])
                ledger_out.append({
                    "entry_id": lr["entry_id"],
                    "order_id": lr["order_id"],
                    "entry_type": lr["entry_type"],
                    "period": lr["period"],
                    "currency": lr["currency"],
                    "merchant_id": lr["merchant_id"],
                    "agent_id": lr["agent_id"],
                    "rider_id": lr["rider_id"],
                    "merchant_delta": fmt(lr["merchant_delta"], decimals),
                    "platform_delta": fmt(lr["platform_delta"], decimals),
                    "agent_delta": fmt(lr["agent_delta"], decimals),
                    "rider_delta": fmt(lr["rider_delta"], decimals),
                    "tax_delta": fmt(lr["tax_delta"], decimals),
                    "customer_cash_delta": fmt(lr["customer_cash_delta"], decimals),
                    "occurred_at": lr["occurred_at_raw"],
                    "recorded_at": lr["recorded_at_raw"],
                    "explanation": lr["explanation"],
                })

            if as_of_norm is not None and (order_row["finalized_recorded_at"] is None or order_row["finalized_recorded_at"] > as_of_norm):
                status = "CREATED"
                funds_stage = "NONE"
            else:
                status = order_row["status"]
                if as_of_norm is not None:
                    if order_row["released_at"] and order_row["released_at"] <= as_of_norm:
                        funds_stage = "RELEASED"
                    elif le_rows:
                        funds_stage = "PENDING"
                    else:
                        funds_stage = "NONE"
                else:
                    funds_stage = order_row["funds_stage"]

            return 200, {
                "ok": True,
                "order_id": order_id,
                "status": status,
                "funds_stage": funds_stage,
                "as_of": as_of_raw or None,
                "settlement_currency": order_row["settlement_currency"],
                "fx_rate_used": order_row["fx_rate_used"],
                "rule_id_used": order_row["rule_id_used"],
                "attribution": {
                    "store_id": order_row["store_id"],
                    "merchant_id_at_occurrence": order_row["merchant_id_at_occurrence"],
                    "agent_id_at_occurrence": order_row["agent_id_at_occurrence"],
                    "current_merchant_id": cur_merch,
                    "current_agent_id": cur_agent,
                },
                "tax_breakdown": json.loads(order_row["tax_breakdown_json"] or "{}"),
                "net_splits": {
                    "customer_paid": fmt(sum_cust, decimals),
                    "merchant_net": fmt(sum_m, decimals),
                    "platform_net": fmt(sum_p, decimals),
                    "agent_net": fmt(sum_a, decimals),
                    "rider_net": fmt(sum_r, decimals),
                    "tax_amount": fmt(sum_t, decimals),
                },
                "ledger_entries": ledger_out,
            }
