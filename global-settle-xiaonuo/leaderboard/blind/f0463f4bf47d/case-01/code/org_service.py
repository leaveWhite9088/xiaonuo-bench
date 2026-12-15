# -*- coding: utf-8 -*-
"""组织树、门店状态、骑手档案、国家清结算规则、营销活动券池、专属协议、汇率牌价与过户归属服务（#01–#06, #13–#16, #29–#31）。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any

from db import DatabaseManager, get_actor_id
from utils import (
    DEFAULT_CURRENCY_DECIMALS,
    extract_period,
    fmt_amt,
    fmt_rate,
    iso_le,
    iso_lt,
    maybe_trigger_named_fault,
    next_month_period,
    parse_iso_dt,
    quantize_amt,
    to_dec,
)

VALID_NODE_TYPES = ("HQ", "AGENT", "MERCHANT", "STORE")
VALID_STORE_STATUSES = ("ACTIVE", "PAUSED", "CLOSED")
VALID_RIDER_TIERS = ("STANDARD", "GOLD", "NEWBIE")
VALID_TAX_MODES = ("INCLUSIVE", "EXCLUSIVE")
VALID_CONTRACT_TARGETS = ("MERCHANT", "STORE")
VALID_TRANSFER_MODES = ("CLEAN_CUTOFF", "ASSUME_LIABILITIES")


class OrgRuleService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    # -------------------- #01 组织节点注册与变更 --------------------
    def upsert_org(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        change_id = str(payload.get("change_id") or "").strip()
        node_id = str(payload.get("node_id") or "").strip()
        node_type = str(payload.get("node_type") or "").strip().upper()
        parent_id = payload.get("parent_id")
        if parent_id is not None:
            parent_id = str(parent_id).strip() or None
        country = str(payload.get("country") or "GLOBAL").strip().upper()
        effective_from = str(payload.get("effective_from") or "").strip()
        recorded_at = str(payload.get("recorded_at") or effective_from).strip()
        metadata = payload.get("metadata") or {}

        if not change_id or not node_id or node_type not in VALID_NODE_TYPES or not effective_from:
            return 400, {"ok": False, "error": "INVALID_ORG_PAYLOAD"}
        try:
            parse_iso_dt(effective_from)
            parse_iso_dt(recorded_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        if node_type == "HQ" and parent_id is not None:
            return 400, {"ok": False, "error": "HQ_CANNOT_HAVE_PARENT"}
        if node_type != "HQ" and not parent_id:
            return 400, {"ok": False, "error": "NON_HQ_REQUIRES_PARENT"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT node_id, node_type, parent_id, effective_from FROM org_changes WHERE change_id = ?",
                (change_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "node_id": existing["node_id"],
                    "node_type": existing["node_type"],
                    "parent_id": existing["parent_id"],
                    "effective_from": existing["effective_from"],
                }

            if parent_id:
                parent_row = conn.execute(
                    "SELECT node_type FROM org_changes WHERE node_id = ? ORDER BY seq_id DESC LIMIT 1",
                    (parent_id,),
                ).fetchone()
                expected_parent_type = {
                    "AGENT": "HQ",
                    "MERCHANT": "AGENT",
                    "STORE": "MERCHANT",
                }.get(node_type)
                if parent_row and expected_parent_type and parent_row["node_type"] != expected_parent_type:
                    return 400, {"ok": False, "error": "INVALID_PARENT_TYPE"}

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
            maybe_trigger_named_fault("ORG_UPSERT")

        return 200, {
            "ok": True,
            "node_id": node_id,
            "node_type": node_type,
            "parent_id": parent_id,
            "effective_from": effective_from,
        }

    # -------------------- #02 组织子树查询 --------------------
    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        as_of = (query.get("as_of") or "").strip() or None
        if as_of:
            try:
                parse_iso_dt(as_of)
            except Exception:
                return 400, {"ok": False, "error": "INVALID_AS_OF"}

        conn = self.db.connect()
        try:
            org_map = self.resolve_org_map(conn, as_of=as_of)
            if org_id not in org_map:
                return 404, {"ok": False, "error": "ORG_NOT_FOUND", "org_id": org_id}

            actor_id = get_actor_id()
            if not self.check_actor_can_access_org(conn, actor_id, org_id, as_of=as_of, org_map=org_map):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            children_by_parent: dict[str, list[dict[str, Any]]] = {}
            for node in org_map.values():
                pid = node["parent_id"]
                if pid:
                    children_by_parent.setdefault(pid, []).append(node)
            for pid in children_by_parent:
                children_by_parent[pid].sort(key=lambda x: x["node_id"])

            descendant_ids: list[str] = []

            def build_subtree(curr_id: str) -> list[dict[str, Any]]:
                res = []
                for child in children_by_parent.get(curr_id, []):
                    cid = child["node_id"]
                    descendant_ids.append(cid)
                    res.append({
                        "node_id": cid,
                        "node_type": child["node_type"],
                        "parent_id": child["parent_id"],
                        "country": child["country"],
                        "children": build_subtree(cid),
                    })
                return res

            root_node = org_map[org_id]
            tree_children = build_subtree(org_id)
            return 200, {
                "ok": True,
                "org_id": org_id,
                "node_type": root_node["node_type"],
                "descendant_ids": descendant_ids,
                "children": tree_children,
            }
        finally:
            conn.close()

    # -------------------- #03 门店营业状态变更 --------------------
    def update_store_status(self, store_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        event_id = str(payload.get("event_id") or "").strip()
        status = str(payload.get("status") or "").strip().upper()
        reason = str(payload.get("reason") or "").strip()
        effective_from = str(payload.get("effective_from") or "").strip()
        recorded_at = str(payload.get("recorded_at") or effective_from).strip()

        if not store_id or not event_id or status not in VALID_STORE_STATUSES or not effective_from:
            return 400, {"ok": False, "error": "INVALID_STORE_STATUS_PAYLOAD"}
        try:
            parse_iso_dt(effective_from)
            parse_iso_dt(recorded_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT store_id, status FROM store_status_events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "store_id": existing["store_id"],
                    "status": existing["status"],
                }

            conn.execute(
                """
                INSERT INTO store_status_events (
                    event_id, store_id, status, reason, effective_from, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (event_id, store_id, status, reason, effective_from, recorded_at),
            )
            maybe_trigger_named_fault("STORE_STATUS")

        return 200, {"ok": True, "store_id": store_id, "status": status}

    # -------------------- #04 骑手档案注册与更新 --------------------
    def upsert_rider(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        rider_id = str(payload.get("rider_id") or "").strip()
        agent_id = str(payload.get("agent_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        tier = str(payload.get("tier") or "STANDARD").strip().upper()
        effective_from = str(payload.get("effective_from") or "1970-01-01T00:00:00Z").strip()
        recorded_at = str(payload.get("recorded_at") or effective_from).strip()

        if not rider_id or not agent_id or not country or tier not in VALID_RIDER_TIERS:
            return 400, {"ok": False, "error": "INVALID_RIDER_PAYLOAD"}
        try:
            parse_iso_dt(effective_from)
            parse_iso_dt(recorded_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO rider_changes (
                    rider_id, agent_id, country, tier, effective_from, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (rider_id, agent_id, country, tier, effective_from, recorded_at),
            )
            maybe_trigger_named_fault("RIDER_UPSERT")

        return 200, {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}

    # -------------------- #05 国家清结算规则发布 --------------------
    def publish_rule(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        rule_id = str(payload.get("rule_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
        currency_decimals = payload.get("currency_decimals")
        if currency_decimals is None:
            currency_decimals = DEFAULT_CURRENCY_DECIMALS.get(settlement_currency, 2)
        else:
            currency_decimals = int(currency_decimals)

        effective_from = str(payload.get("effective_from") or "").strip()
        effective_to = payload.get("effective_to")
        if effective_to is not None:
            effective_to = str(effective_to).strip() or None
        published_at = str(
            payload.get("published_at") or payload.get("recorded_at") or effective_from
        ).strip()
        tax_mode = str(payload.get("tax_mode") or "INCLUSIVE").strip().upper()

        raw_default_tax = payload.get("default_tax_rate")
        if raw_default_tax is None:
            raw_default_tax = payload.get("tax_rate", "0.00")
        try:
            default_tax_dec = to_dec(raw_default_tax)
            assert default_tax_dec is not None and default_tax_dec >= 0
            default_tax_rate = str(raw_default_tax).strip()
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TAX_RATE"}

        if not rule_id or not country or not settlement_currency or not effective_from or tax_mode not in VALID_TAX_MODES:
            return 400, {"ok": False, "error": "INVALID_RULE_PAYLOAD"}

        try:
            parse_iso_dt(effective_from)
            parse_iso_dt(published_at)
            if effective_to:
                parse_iso_dt(effective_to)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        category_tax_rates = payload.get("category_tax_rates") or {}
        settlement_delay_days = int(payload.get("settlement_delay_days") or 0)
        commission_tiers = payload.get("commission_tiers") or []
        annual_rebate_tiers = payload.get("annual_rebate_tiers") or []
        ext_config = payload.get("ext_config") or {}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT rule_id FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE rules SET
                        country = ?, settlement_currency = ?, currency_decimals = ?,
                        effective_from = ?, effective_to = ?, published_at = ?,
                        tax_mode = ?, default_tax_rate = ?, category_tax_rates_json = ?,
                        settlement_delay_days = ?, commission_tiers_json = ?,
                        annual_rebate_tiers_json = ?, ext_config_json = ?
                    WHERE rule_id = ?
                    """,
                    (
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
                        rule_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO rules (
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
            maybe_trigger_named_fault("RULE_PUBLISH")

        return 200, {"ok": True, "rule_id": rule_id}

    # -------------------- #06 查询当前命中规则 --------------------
    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        country = (query.get("country") or "").strip().upper()
        at_time = (query.get("at") or "").strip()
        as_of = (query.get("as_of") or "").strip() or None

        if not country or not at_time:
            return 400, {"ok": False, "error": "MISSING_COUNTRY_OR_AT"}
        try:
            parse_iso_dt(at_time)
            if as_of:
                parse_iso_dt(as_of)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        conn = self.db.connect()
        try:
            rule = self.match_active_rule(conn, country, at_time, as_of=as_of)
            if not rule:
                return 404, {"ok": False, "error": "RULE_NOT_FOUND"}
            return 200, {
                "ok": True,
                "rule_id": rule["rule_id"],
                "country": rule["country"],
                "settlement_currency": rule["settlement_currency"],
                "currency_decimals": int(rule["currency_decimals"]),
                "tax_mode": rule["tax_mode"],
            }
        finally:
            conn.close()

    # -------------------- #13 创建或更新联合营销活动池 --------------------
    def upsert_campaign(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        campaign_id = str(payload.get("campaign_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        currency = str(payload.get("currency") or "").strip().upper()
        effective_from = str(payload.get("effective_from") or "1970-01-01T00:00:00Z").strip()
        effective_to = payload.get("effective_to")
        if effective_to is not None:
            effective_to = str(effective_to).strip() or None
        recorded_at = str(payload.get("recorded_at") or effective_from).strip()
        allowed_categories = payload.get("allowed_categories") or []

        if not campaign_id or not country or not currency:
            return 400, {"ok": False, "error": "INVALID_CAMPAIGN_PAYLOAD"}
        try:
            parse_iso_dt(effective_from)
            parse_iso_dt(recorded_at)
            if effective_to:
                parse_iso_dt(effective_to)
            budget_cap = to_dec(payload.get("budget_cap"))
            p_ratio = to_dec(payload.get("platform_ratio"))
            a_ratio = to_dec(payload.get("agent_ratio", "0.00"))
            m_ratio = to_dec(payload.get("merchant_ratio"))
            min_ord = to_dec(payload.get("min_order_amount", "0.00"))
            if (
                budget_cap is None or budget_cap < Decimal("0")
                or p_ratio is None or p_ratio < Decimal("0")
                or a_ratio is None or a_ratio < Decimal("0")
                or m_ratio is None or m_ratio < Decimal("0")
                or min_ord is None or min_ord < Decimal("0")
            ):
                return 400, {"ok": False, "error": "NEGATIVE_CAMPAIGN_AMOUNT_OR_RATIO"}
            if quantize_amt(p_ratio + a_ratio + m_ratio, 6) != Decimal("1.000000"):
                return 400, {"ok": False, "error": "CAMPAIGN_RATIOS_MUST_SUM_TO_ONE"}
        except Exception:
            return 400, {"ok": False, "error": "INVALID_CAMPAIGN_NUMBERS"}

        with self.db.transaction(immediate=True) as conn:
            decimals = self.get_currency_decimals(conn, currency)
            b_cap_str = fmt_amt(budget_cap, decimals)
            min_ord_str = fmt_amt(min_ord, decimals)
            existing = conn.execute(
                "SELECT campaign_id, budget_used FROM campaigns WHERE campaign_id = ?",
                (campaign_id,),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE campaigns SET
                        country = ?, currency = ?, budget_cap = ?,
                        platform_ratio = ?, agent_ratio = ?, merchant_ratio = ?,
                        min_order_amount = ?, allowed_categories_json = ?,
                        effective_from = ?, effective_to = ?, recorded_at = ?
                    WHERE campaign_id = ?
                    """,
                    (
                        country,
                        currency,
                        b_cap_str,
                        str(p_ratio),
                        str(a_ratio),
                        str(m_ratio),
                        min_ord_str,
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
                        campaign_id, country, currency, budget_cap, budget_used,
                        platform_ratio, agent_ratio, merchant_ratio,
                        min_order_amount, allowed_categories_json,
                        effective_from, effective_to, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        campaign_id,
                        country,
                        currency,
                        b_cap_str,
                        fmt_amt(Decimal("0"), decimals),
                        str(p_ratio),
                        str(a_ratio),
                        str(m_ratio),
                        min_ord_str,
                        json.dumps(allowed_categories, ensure_ascii=False),
                        effective_from,
                        effective_to,
                        recorded_at,
                    ),
                )
            maybe_trigger_named_fault("CAMPAIGN_UPSERT")

        return 200, {"ok": True, "campaign_id": campaign_id, "budget_cap": b_cap_str}

    # -------------------- #14 查询营销活动预算状态 --------------------
    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        as_of = (query.get("as_of") or "").strip() or None
        if as_of:
            try:
                parse_iso_dt(as_of)
            except Exception:
                return 400, {"ok": False, "error": "INVALID_AS_OF"}

        conn = self.db.connect()
        try:
            camp = conn.execute(
                "SELECT * FROM campaigns WHERE campaign_id = ?",
                (campaign_id,),
            ).fetchone()
            if not camp:
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
            if as_of and not iso_le(camp["recorded_at"], as_of):
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_RECORDED_AS_OF"}

            ccy = camp["currency"]
            decimals = self.get_currency_decimals(conn, ccy)
            zero = quantize_amt(Decimal("0"), decimals)
            budget_cap = quantize_amt(to_dec(camp["budget_cap"]) or zero, decimals)

            usages = conn.execute(
                "SELECT order_id, subsidy_consumed, status, occurred_at, recorded_at, reverted_at, reverted_recorded_at "
                "FROM campaign_usages WHERE campaign_id = ? ORDER BY usage_id ASC",
                (campaign_id,),
            ).fetchall()

            used_sum = zero
            active_orders: set[str] = set()
            for u in usages:
                if as_of:
                    if not iso_le(u["recorded_at"], as_of) or not iso_le(u["occurred_at"], as_of):
                        continue
                    if (
                        u["status"] == "REVERTED"
                        and u["reverted_recorded_at"]
                        and u["reverted_at"]
                        and iso_le(u["reverted_recorded_at"], as_of)
                        and iso_le(u["reverted_at"], as_of)
                    ):
                        continue
                else:
                    if u["status"] != "ACTIVE":
                        continue

                sub = quantize_amt(to_dec(u["subsidy_consumed"]) or zero, decimals)
                used_sum = quantize_amt(used_sum + sub, decimals)
                active_orders.add(u["order_id"])

            rem = quantize_amt(budget_cap - used_sum, decimals)
            return 200, {
                "ok": True,
                "campaign_id": campaign_id,
                "currency": ccy,
                "budget_cap": fmt_amt(budget_cap, decimals),
                "budget_used": fmt_amt(used_sum, decimals),
                "budget_remaining": fmt_amt(rem, decimals),
                "orders_count": len(active_orders),
            }
        finally:
            conn.close()

    # -------------------- #15 发放绑定单次优惠券 --------------------
    def bind_coupon(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        coupon_id = str(payload.get("coupon_id") or "").strip()
        campaign_id = str(payload.get("campaign_id") or "").strip()
        user_id = str(payload.get("user_id") or "").strip() or None
        expires_at = payload.get("expires_at")
        if expires_at is not None:
            expires_at = str(expires_at).strip() or None
        recorded_at = str(payload.get("recorded_at") or "1970-01-01T00:00:00Z").strip()

        if not coupon_id or not campaign_id:
            return 400, {"ok": False, "error": "INVALID_COUPON_PAYLOAD"}
        try:
            disc = to_dec(payload.get("discount_amount"))
            if disc is None or disc <= Decimal("0"):
                return 400, {"ok": False, "error": "INVALID_DISCOUNT_AMOUNT"}
            parse_iso_dt(recorded_at)
            if expires_at:
                parse_iso_dt(expires_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_COUPON_FIELDS"}

        with self.db.transaction(immediate=True) as conn:
            camp = conn.execute(
                "SELECT campaign_id, currency FROM campaigns WHERE campaign_id = ?",
                (campaign_id,),
            ).fetchone()
            if not camp:
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

            decimals = self.get_currency_decimals(conn, camp["currency"])
            disc_str = fmt_amt(disc, decimals)

            existing = conn.execute(
                "SELECT status, campaign_id FROM coupons WHERE coupon_id = ?",
                (coupon_id,),
            ).fetchone()
            if existing:
                if existing["status"] == "USED":
                    return 409, {"ok": False, "error": "COUPON_ALREADY_USED"}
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
                    expires_at, recorded_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, 'ISSUED')
                """,
                (coupon_id, campaign_id, disc_str, user_id, expires_at, recorded_at),
            )
            maybe_trigger_named_fault("COUPON_BIND")

        return 200, {
            "ok": True,
            "coupon_id": coupon_id,
            "campaign_id": campaign_id,
            "status": "ISSUED",
        }

    # -------------------- #16 商家/门店专属协议覆盖 --------------------
    def override_contract(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        contract_id = str(payload.get("contract_id") or "").strip()
        target_id = str(payload.get("target_id") or "").strip()
        target_type = str(payload.get("target_type") or "").strip().upper()
        commission_tiers = payload.get("commission_tiers") or []
        delay_raw = payload.get("settlement_delay_days")
        settlement_delay_days = int(delay_raw) if delay_raw is not None else None
        effective_from = str(payload.get("effective_from") or "").strip()
        effective_to = payload.get("effective_to")
        if effective_to is not None:
            effective_to = str(effective_to).strip() or None
        recorded_at = str(payload.get("recorded_at") or effective_from).strip()

        if not contract_id or not target_id or target_type not in VALID_CONTRACT_TARGETS or not effective_from:
            return 400, {"ok": False, "error": "INVALID_CONTRACT_OVERRIDE_PAYLOAD"}
        try:
            parse_iso_dt(effective_from)
            parse_iso_dt(recorded_at)
            if effective_to:
                parse_iso_dt(effective_to)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT contract_id FROM contract_overrides WHERE contract_id = ?",
                (contract_id,),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE contract_overrides SET
                        target_id = ?, target_type = ?, commission_tiers_json = ?,
                        settlement_delay_days = ?, effective_from = ?, effective_to = ?, recorded_at = ?
                    WHERE contract_id = ?
                    """,
                    (
                        target_id,
                        target_type,
                        json.dumps(commission_tiers, ensure_ascii=False),
                        settlement_delay_days,
                        effective_from,
                        effective_to,
                        recorded_at,
                        contract_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO contract_overrides (
                        contract_id, target_id, target_type, commission_tiers_json,
                        settlement_delay_days, effective_from, effective_to, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        contract_id,
                        target_id,
                        target_type,
                        json.dumps(commission_tiers, ensure_ascii=False),
                        settlement_delay_days,
                        effective_from,
                        effective_to,
                        recorded_at,
                    ),
                )
            maybe_trigger_named_fault("CONTRACT_OVERRIDE")

        return 200, {
            "ok": True,
            "contract_id": contract_id,
            "target_id": target_id,
        }

    # -------------------- #29 维护汇率牌价与换汇点差 --------------------
    def upsert_fx_rate(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        base_currency = str(payload.get("base_currency") or "").strip().upper()
        quote_currency = str(payload.get("quote_currency") or "").strip().upper()
        effective_date = str(payload.get("effective_date") or "").strip()[:10]
        recorded_at = str(payload.get("recorded_at") or f"{effective_date}T00:00:00Z").strip()

        if not base_currency or not quote_currency or len(effective_date) != 10:
            return 400, {"ok": False, "error": "INVALID_FX_PAYLOAD"}
        try:
            parse_iso_dt(effective_date)
            parse_iso_dt(recorded_at)
            rate_dec = to_dec(payload.get("rate"))
            spread_bps = int(payload.get("spread_bps", 0))
            if rate_dec is None or rate_dec <= Decimal("0") or spread_bps < 0 or spread_bps >= 10000:
                return 400, {"ok": False, "error": "INVALID_RATE_OR_SPREAD"}
        except Exception:
            return 400, {"ok": False, "error": "INVALID_FX_NUMBERS"}

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO fx_rates (
                    base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    base_currency,
                    quote_currency,
                    fmt_rate(rate_dec, 4),
                    spread_bps,
                    effective_date,
                    recorded_at,
                ),
            )
            maybe_trigger_named_fault("FX_UPSERT")

        return 200, {
            "ok": True,
            "base_currency": base_currency,
            "quote_currency": quote_currency,
            "effective_date": effective_date,
        }

    # -------------------- #30 查询汇率与折后提现牌价 --------------------
    def get_fx_quote(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        base = (query.get("base") or "").strip().upper()
        quote = (query.get("quote") or "").strip().upper()
        date_str = (query.get("date") or "").strip()[:10]
        as_of = (query.get("as_of") or "").strip() or None

        if not base or not quote or not date_str:
            return 400, {"ok": False, "error": "MISSING_FX_QUERY_PARAMS"}
        try:
            parse_iso_dt(date_str)
            if as_of:
                parse_iso_dt(as_of)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_DATE_OR_AS_OF"}

        conn = self.db.connect()
        try:
            res = self.lookup_fx_quote_in_db(conn, base, quote, date_str, as_of=as_of)
            if not res:
                return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
            return 200, {"ok": True, **res}
        finally:
            conn.close()

    def lookup_fx_quote_in_db(
        self,
        conn: sqlite3.Connection,
        base: str,
        quote: str,
        date_str: str,
        as_of: str | None = None,
    ) -> dict[str, Any] | None:
        b = base.upper()
        q = quote.upper()
        d = date_str[:10]
        if b == q:
            return {
                "base_currency": b,
                "quote_currency": q,
                "effective_date": d,
                "rate": "1.0000",
                "spread_bps": 0,
                "effective_rate_after_spread": "1.0000",
            }

        rows = conn.execute(
            "SELECT * FROM fx_rates WHERE base_currency = ? AND quote_currency = ? ORDER BY seq_id ASC",
            (b, q),
        ).fetchall()
        matched = []
        for r in rows:
            if r["effective_date"] > d:
                continue
            if as_of and not iso_le(r["recorded_at"], as_of):
                continue
            matched.append(dict(r))

        if not matched:
            return None

        matched.sort(
            key=lambda x: (
                x["effective_date"],
                parse_iso_dt(x["recorded_at"]),
                x["seq_id"],
            )
        )
        best = matched[-1]
        rate_dec = to_dec(best["rate"]) or Decimal("1")
        bps = int(best["spread_bps"] or 0)
        eff_rate = rate_dec * (Decimal("1") - Decimal(bps) / Decimal("10000"))
        return {
            "base_currency": b,
            "quote_currency": q,
            "effective_date": best["effective_date"],
            "rate": fmt_rate(rate_dec, 4),
            "spread_bps": bps,
            "effective_rate_after_spread": fmt_rate(eff_rate, 4),
        }

    # ==================== 内部双时间线解析、过户与会计期路由方法 ====================
    def resolve_open_period(
        self,
        conn: sqlite3.Connection,
        country: str,
        natural_period: str,
        recorded_at: str | None = None,
        force_min_recorded: bool = False,
    ) -> str:
        """若自然归属月已关账，自动顺延路由至该国从 max(自然归属月, 系统记录月) 起的第一个未关账会计月。"""
        closed_rows = conn.execute(
            "SELECT period FROM closed_periods WHERE country = ?",
            (country.upper(),),
        ).fetchall()
        closed_set = {r["period"] for r in closed_rows}

        rec_period = extract_period(recorded_at) if recorded_at else natural_period
        if not force_min_recorded and natural_period not in closed_set:
            return natural_period

        curr = max(natural_period, rec_period)
        for _ in range(240):
            if curr not in closed_set:
                return curr
            curr = next_month_period(curr)
        return curr

    def get_active_store_transfer(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        at_time: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any] | None:
        rows = conn.execute(
            "SELECT * FROM store_transfers WHERE store_id = ? ORDER BY seq_id ASC",
            (store_id,),
        ).fetchall()
        matched = []
        for r in rows:
            if at_time and not iso_le(r["effective_from"], at_time):
                continue
            if as_of and not iso_le(r["recorded_at"], as_of):
                continue
            matched.append(dict(r))
        if not matched:
            return None
        matched.sort(
            key=lambda x: (
                parse_iso_dt(x["effective_from"]),
                parse_iso_dt(x["recorded_at"]),
                x["seq_id"],
            )
        )
        return matched[-1]

    def resolve_liable_merchant_for_store_order(
        self,
        conn: sqlite3.Connection,
        store_id: str | None,
        orig_merchant_id: str | None,
        orig_agent_id: str | None,
        event_time: str,
        as_of: str | None = None,
    ) -> tuple[str | None, str | None]:
        """根据门店并购过户模式（CLEAN_CUTOFF vs ASSUME_LIABILITIES）判定历史老单在 event_time 的责任商家与代理。"""
        if not store_id:
            return orig_merchant_id, orig_agent_id
        trf = self.get_active_store_transfer(conn, store_id, at_time=event_time, as_of=as_of)
        if trf and trf["transfer_mode"] == "ASSUME_LIABILITIES":
            new_m = trf["new_merchant_id"]
            new_a = trf["new_agent_id"] or self.get_merchant_agent(conn, new_m, at_time=event_time, as_of=as_of)
            return new_m, new_a
        return orig_merchant_id, orig_agent_id

    def resolve_org_map(
        self,
        conn: sqlite3.Connection,
        at_time: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            "SELECT seq_id, change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json "
            "FROM org_changes ORDER BY seq_id ASC"
        ).fetchall()

        candidates: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            item = dict(r)
            if as_of and not iso_le(item["recorded_at"], as_of):
                continue
            if at_time and not iso_le(item["effective_from"], at_time):
                continue
            if not at_time and as_of and not iso_le(item["effective_from"], as_of):
                continue
            candidates.setdefault(item["node_id"], []).append(item)

        org_map: dict[str, dict[str, Any]] = {}
        for nid, items in candidates.items():
            items.sort(
                key=lambda x: (
                    parse_iso_dt(x["effective_from"]),
                    parse_iso_dt(x["recorded_at"]),
                    x["seq_id"],
                )
            )
            org_map[nid] = items[-1]
        return org_map

    def get_store_attribution(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        at_time: str | None = None,
        as_of: str | None = None,
    ) -> tuple[str | None, str | None, str | None]:
        org_map = self.resolve_org_map(conn, at_time=at_time, as_of=as_of)
        if store_id not in org_map:
            org_map_fallback = self.resolve_org_map(conn, at_time=None, as_of=as_of)
            org_map = {**org_map_fallback, **org_map}

        store_node = org_map.get(store_id)
        if not store_node:
            return None, None, None

        country = store_node.get("country")
        merchant_id = store_node.get("parent_id")
        agent_id = None
        if merchant_id:
            merch_node = org_map.get(merchant_id)
            if not merch_node:
                org_map_all = self.resolve_org_map(conn, at_time=None, as_of=as_of)
                merch_node = org_map_all.get(merchant_id)
            if merch_node:
                agent_id = merch_node.get("parent_id")
        return merchant_id, agent_id, country

    def get_merchant_agent(
        self,
        conn: sqlite3.Connection,
        merchant_id: str,
        at_time: str | None = None,
        as_of: str | None = None,
    ) -> str | None:
        org_map = self.resolve_org_map(conn, at_time=at_time, as_of=as_of)
        m_node = org_map.get(merchant_id)
        if not m_node:
            org_map_all = self.resolve_org_map(conn, at_time=None, as_of=as_of)
            m_node = org_map_all.get(merchant_id)
        return m_node.get("parent_id") if m_node else None

    def get_entity_type_and_country(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        as_of: str | None = None,
    ) -> tuple[str, str, str | None, str | None]:
        """解析实体类型 (MERCHANT/AGENT/RIDER/HQ/STORE)、国家、关联 merchant_id 与 agent_id。"""
        if entity_id == "HQ":
            return "HQ", "GLOBAL", None, None
        org_map = self.resolve_org_map(conn, as_of=as_of)
        if entity_id in org_map:
            node = org_map[entity_id]
            ntype = node["node_type"]
            country = node.get("country") or "GLOBAL"
            if ntype == "MERCHANT":
                return "MERCHANT", country, entity_id, node.get("parent_id")
            if ntype == "AGENT":
                return "AGENT", country, None, entity_id
            if ntype == "STORE":
                m_id = node.get("parent_id")
                a_id = org_map.get(m_id, {}).get("parent_id") if m_id else None
                return "STORE", country, m_id, a_id
            return ntype, country, None, None

        rider = self.get_rider_at(conn, entity_id, as_of=as_of)
        if rider and rider.get("country"):
            return "RIDER", rider["country"], None, rider.get("agent_id")
        return "MERCHANT", "GLOBAL", entity_id, None

    def check_actor_can_access_org(
        self,
        conn: sqlite3.Connection,
        actor_id: str | None,
        target_org_id: str,
        as_of: str | None = None,
        org_map: dict[str, dict[str, Any]] | None = None,
    ) -> bool:
        act = (actor_id or "HQ").strip() or "HQ"
        if act == "HQ" or act == target_org_id:
            return True
        if org_map is None:
            org_map = self.resolve_org_map(conn, as_of=as_of)
        act_node = org_map.get(act)
        if act_node and act_node.get("node_type") == "HQ":
            return True

        visited: set[str] = set()
        curr = target_org_id
        while curr and curr in org_map and curr not in visited:
            visited.add(curr)
            pid = org_map[curr].get("parent_id")
            if pid == act:
                return True
            curr = pid
        return False

    def check_actor_can_access_entity(
        self,
        conn: sqlite3.Connection,
        actor_id: str | None,
        entity_id: str,
        as_of: str | None = None,
    ) -> bool:
        act = (actor_id or "HQ").strip() or "HQ"
        if act == "HQ" or act == entity_id:
            return True
        org_map = self.resolve_org_map(conn, as_of=as_of)
        act_node = org_map.get(act)
        if act_node and act_node.get("node_type") == "HQ":
            return True

        if entity_id in org_map:
            return self.check_actor_can_access_org(conn, act, entity_id, as_of=as_of, org_map=org_map)

        rider = self.get_rider_at(conn, entity_id, at_time=None, as_of=as_of)
        if rider and rider.get("agent_id"):
            agent_id = rider["agent_id"]
            if act == agent_id:
                return True
            return self.check_actor_can_access_org(conn, act, agent_id, as_of=as_of, org_map=org_map)

        return False

    def get_store_status_at(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        at_time: str,
        as_of: str | None = None,
    ) -> str:
        rows = conn.execute(
            "SELECT seq_id, status, effective_from, recorded_at FROM store_status_events WHERE store_id = ? ORDER BY seq_id ASC",
            (store_id,),
        ).fetchall()
        matched = []
        for r in rows:
            if not iso_le(r["effective_from"], at_time):
                continue
            if as_of and not iso_le(r["recorded_at"], as_of):
                continue
            matched.append(dict(r))
        if not matched:
            return "ACTIVE"
        matched.sort(
            key=lambda x: (
                parse_iso_dt(x["effective_from"]),
                parse_iso_dt(x["recorded_at"]),
                x["seq_id"],
            )
        )
        return matched[-1]["status"]

    def get_rider_at(
        self,
        conn: sqlite3.Connection,
        rider_id: str,
        at_time: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        if not rider_id:
            return {"rider_id": "", "agent_id": None, "country": None, "tier": "STANDARD"}
        rows = conn.execute(
            "SELECT seq_id, rider_id, agent_id, country, tier, effective_from, recorded_at "
            "FROM rider_changes WHERE rider_id = ? ORDER BY seq_id ASC",
            (rider_id,),
        ).fetchall()
        if not rows:
            return {"rider_id": rider_id, "agent_id": None, "country": None, "tier": "STANDARD"}

        matched = []
        for r in rows:
            if as_of and not iso_le(r["recorded_at"], as_of):
                continue
            if at_time and not iso_le(r["effective_from"], at_time):
                continue
            matched.append(dict(r))

        if not matched:
            fallback = [dict(r) for r in rows if not as_of or iso_le(r["recorded_at"], as_of)]
            if not fallback:
                return {"rider_id": rider_id, "agent_id": None, "country": None, "tier": "STANDARD"}
            matched = fallback

        matched.sort(
            key=lambda x: (
                parse_iso_dt(x["effective_from"]),
                parse_iso_dt(x["recorded_at"]),
                x["seq_id"],
            )
        )
        return matched[-1]

    def match_active_rule(
        self,
        conn: sqlite3.Connection,
        country: str,
        at_time: str,
        as_of: str | None = None,
    ) -> dict[str, Any] | None:
        rows = conn.execute(
            "SELECT * FROM rules WHERE country = ? ORDER BY seq_id ASC",
            (country.upper(),),
        ).fetchall()

        strict_matches: list[dict[str, Any]] = []
        inclusive_end_matches: list[dict[str, Any]] = []

        for r in rows:
            item = dict(r)
            if as_of and not iso_le(item["published_at"], as_of):
                continue
            if not iso_le(item["effective_from"], at_time):
                continue
            eff_to = item.get("effective_to")
            if eff_to:
                if iso_lt(at_time, eff_to):
                    strict_matches.append(item)
                elif iso_le(at_time, eff_to):
                    inclusive_end_matches.append(item)
            else:
                strict_matches.append(item)

        chosen_list = strict_matches or inclusive_end_matches
        if not chosen_list:
            return None

        chosen_list.sort(
            key=lambda x: (
                parse_iso_dt(x["published_at"]),
                parse_iso_dt(x["effective_from"]),
                x["seq_id"],
            )
        )
        best = chosen_list[-1]
        best["category_tax_rates"] = json.loads(best.get("category_tax_rates_json") or "{}")
        best["commission_tiers"] = json.loads(best.get("commission_tiers_json") or "[]")
        best["annual_rebate_tiers"] = json.loads(best.get("annual_rebate_tiers_json") or "[]")
        best["ext_config"] = json.loads(best.get("ext_config_json") or "{}")
        return best

    def match_contract_override(
        self,
        conn: sqlite3.Connection,
        target_type: str,
        target_id: str | None,
        at_time: str,
        as_of: str | None = None,
    ) -> dict[str, Any] | None:
        if not target_id:
            return None
        rows = conn.execute(
            "SELECT * FROM contract_overrides WHERE target_type = ? AND target_id = ? ORDER BY seq_id ASC",
            (target_type.upper(), target_id),
        ).fetchall()

        matches: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            if as_of and not iso_le(item["recorded_at"], as_of):
                continue
            if not iso_le(item["effective_from"], at_time):
                continue
            eff_to = item.get("effective_to")
            if eff_to and not iso_le(at_time, eff_to):
                continue
            matches.append(item)

        if not matches:
            return None
        matches.sort(
            key=lambda x: (
                parse_iso_dt(x["recorded_at"]),
                parse_iso_dt(x["effective_from"]),
                x["seq_id"],
            )
        )
        best = matches[-1]
        best["commission_tiers"] = json.loads(best.get("commission_tiers_json") or "[]")
        return best

    def get_effective_rule_for_order(
        self,
        conn: sqlite3.Connection,
        country: str,
        store_id: str | None,
        merchant_id: str | None,
        at_time: str,
        fallback_at_time: str | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any] | None:
        rule = self.match_active_rule(conn, country, at_time, as_of=as_of)
        if not rule and fallback_at_time:
            rule = self.match_active_rule(conn, country, fallback_at_time, as_of=as_of)
        if not rule:
            return None

        eff_rule = dict(rule)
        override = self.match_contract_override(conn, "STORE", store_id, at_time, as_of=as_of)
        if not override and fallback_at_time:
            override = self.match_contract_override(conn, "STORE", store_id, fallback_at_time, as_of=as_of)
        if not override:
            override = self.match_contract_override(conn, "MERCHANT", merchant_id, at_time, as_of=as_of)
        if not override and fallback_at_time:
            override = self.match_contract_override(conn, "MERCHANT", merchant_id, fallback_at_time, as_of=as_of)

        if override:
            if override.get("commission_tiers"):
                eff_rule["commission_tiers"] = override["commission_tiers"]
            if override.get("settlement_delay_days") is not None:
                eff_rule["settlement_delay_days"] = int(override["settlement_delay_days"])
            eff_rule["contract_id_used"] = override["contract_id"]

        return eff_rule

    def get_currency_decimals(self, conn: sqlite3.Connection, currency: str) -> int:
        ccy = (currency or "EUR").strip().upper()
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY seq_id DESC LIMIT 1",
            (ccy,),
        ).fetchone()
        if row is not None:
            return int(row["currency_decimals"])
        return DEFAULT_CURRENCY_DECIMALS.get(ccy, 2)
