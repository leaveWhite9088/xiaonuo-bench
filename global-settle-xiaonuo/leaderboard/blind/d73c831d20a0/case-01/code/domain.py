# -*- coding: utf-8 -*-
"""组织架构、门店营业状态、骑手档案、国家规则、专属协议、汇率点差、并购过户与会计期间路由。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from utils import fmt_rate, next_period, period_of, quantize_amt, to_dec


def get_org_snapshot(conn: sqlite3.Connection, as_of: str | None = None) -> dict[str, dict[str, Any]]:
    """获取指定时点（或最新）的组织树全量节点映射。
    as_of: 若提供，仅筛选 effective_from <= as_of 且 recorded_at <= as_of 的最新变更。
    """
    if not as_of:
        rows = conn.execute("SELECT * FROM org_nodes").fetchall()
        res = {}
        for r in rows:
            res[r["node_id"]] = {
                "node_id": r["node_id"],
                "node_type": r["node_type"],
                "parent_id": r["parent_id"],
                "country": r["country"],
                "effective_from": r["effective_from"],
                "recorded_at": r["recorded_at"],
                "metadata": json.loads(r["metadata_json"] or "{}"),
            }
        return res

    rows = conn.execute(
        """
        SELECT * FROM org_changes
        WHERE effective_from <= ? AND recorded_at <= ?
        ORDER BY effective_from ASC, recorded_at ASC, rowid ASC
        """,
        (as_of, as_of),
    ).fetchall()
    res: dict[str, dict[str, Any]] = {}
    for r in rows:
        res[r["node_id"]] = {
            "node_id": r["node_id"],
            "node_type": r["node_type"],
            "parent_id": r["parent_id"],
            "country": r["country"],
            "effective_from": r["effective_from"],
            "recorded_at": r["recorded_at"],
            "metadata": json.loads(r["metadata_json"] or "{}"),
        }
    return res


def get_org_snapshot_at(
    conn: sqlite3.Connection,
    at_time: str,
    as_of: str | None = None,
) -> dict[str, dict[str, Any]]:
    """按业务发生时间 at_time 和系统知晓时间 as_of 获取组织节点快照。"""
    if as_of:
        rows = conn.execute(
            """
            SELECT * FROM org_changes
            WHERE effective_from <= ? AND recorded_at <= ?
            ORDER BY effective_from ASC, recorded_at ASC, rowid ASC
            """,
            (at_time, as_of),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM org_changes
            WHERE effective_from <= ?
            ORDER BY effective_from ASC, recorded_at ASC, rowid ASC
            """,
            (at_time,),
        ).fetchall()
    res: dict[str, dict[str, Any]] = {}
    for r in rows:
        res[r["node_id"]] = {
            "node_id": r["node_id"],
            "node_type": r["node_type"],
            "parent_id": r["parent_id"],
            "country": r["country"],
            "effective_from": r["effective_from"],
            "recorded_at": r["recorded_at"],
            "metadata": json.loads(r["metadata_json"] or "{}"),
        }
    if not res:
        return get_org_snapshot(conn, as_of=as_of)
    return res


def collect_descendants(nodes: dict[str, dict[str, Any]], root_id: str) -> tuple[list[str], list[dict[str, Any]]]:
    """递归收集指定节点的所有下级节点 ID 与子树结构。"""
    children_map: dict[str, list[dict[str, Any]]] = {}
    for nid, info in nodes.items():
        pid = info.get("parent_id")
        if pid:
            children_map.setdefault(pid, []).append(info)
    for pid in children_map:
        children_map[pid].sort(key=lambda x: x["node_id"])

    descendant_ids: list[str] = []

    def _build(curr_id: str) -> list[dict[str, Any]]:
        out = []
        for ch in children_map.get(curr_id, []):
            cid = ch["node_id"]
            descendant_ids.append(cid)
            sub_children = _build(cid)
            out.append({
                "node_id": cid,
                "node_type": ch["node_type"],
                "parent_id": ch["parent_id"],
                "country": ch["country"],
                "children": sub_children,
            })
        return out

    tree_children = _build(root_id)
    return descendant_ids, tree_children


def can_actor_access_entity(
    conn: sqlite3.Connection,
    actor_id: str,
    target_id: str,
    as_of: str | None = None,
) -> bool:
    """检查 actor_id 是否有权查看 target_id（组织节点、骑手或自身）。
    规则：上级能看下级及自身；同级互看、下级查上级或跨分支一律拦截（403）。
    HQ（或 node_type=='HQ'）可查看全局所有下级及骑手。
    """
    if not actor_id or actor_id == "HQ":
        return True
    if actor_id == target_id:
        return True

    nodes = get_org_snapshot(conn, as_of=as_of)
    actor_node = nodes.get(actor_id)
    if actor_node and actor_node.get("node_type") == "HQ":
        return True

    if not actor_node:
        return False

    desc_ids, _ = collect_descendants(nodes, actor_id)
    allowed_set = set(desc_ids) | {actor_id}
    if target_id in allowed_set:
        return True

    rider_row = conn.execute("SELECT agent_id FROM riders WHERE rider_id = ?", (target_id,)).fetchone()
    if rider_row and rider_row["agent_id"] in allowed_set:
        return True

    return False


def can_actor_access_order(
    conn: sqlite3.Connection,
    actor_id: str,
    order_row: sqlite3.Row | dict[str, Any],
    as_of: str | None = None,
) -> bool:
    """检查 actor_id 是否有权查看订单。"""
    if not actor_id or actor_id == "HQ":
        return True
    nodes = get_org_snapshot(conn, as_of=as_of)
    actor_node = nodes.get(actor_id)
    if actor_node and actor_node.get("node_type") == "HQ":
        return True

    store_id = order_row["store_id"]
    merch_occ = order_row["merchant_id_occ"]
    agent_occ = order_row["agent_id_occ"]
    rider_id = order_row["rider_id"]

    curr_m, curr_a, _ = resolve_store_ancestors(conn, store_id, as_of=as_of)

    if actor_id in (store_id, merch_occ, agent_occ, rider_id, curr_m, curr_a):
        return True

    if not actor_node:
        return False

    desc_ids, _ = collect_descendants(nodes, actor_id)
    allowed_set = set(desc_ids) | {actor_id}
    if {store_id, merch_occ, agent_occ, curr_m, curr_a} & allowed_set:
        return True
    return False


def resolve_store_ancestors(
    conn: sqlite3.Connection,
    store_id: str,
    at_time: str | None = None,
    as_of: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """解析门店对应的 (merchant_id, agent_id, country)。"""
    nodes = get_org_snapshot_at(conn, at_time, as_of=as_of) if at_time else get_org_snapshot(conn, as_of=as_of)
    st = nodes.get(store_id)
    if not st:
        nodes = get_org_snapshot(conn)
        st = nodes.get(store_id)
    if not st:
        return None, None, None

    country = st.get("country")
    merch_id = st.get("parent_id")
    agent_id = None
    if merch_id and merch_id in nodes:
        m_node = nodes[merch_id]
        if m_node["node_type"] == "MERCHANT":
            agent_id = m_node.get("parent_id")
        elif m_node["node_type"] == "AGENT":
            agent_id = merch_id
            merch_id = store_id
    return merch_id, agent_id, country


def resolve_merchant_agent(
    conn: sqlite3.Connection,
    merchant_id: str | None,
    at_time: str | None = None,
    as_of: str | None = None,
) -> tuple[str | None, str | None]:
    """解析商家对应的 (agent_id, country)。"""
    if not merchant_id:
        return None, None
    nodes = get_org_snapshot_at(conn, at_time, as_of=as_of) if at_time else get_org_snapshot(conn, as_of=as_of)
    m = nodes.get(merchant_id)
    if not m:
        nodes = get_org_snapshot(conn)
        m = nodes.get(merchant_id)
    if not m:
        return None, None
    return m.get("parent_id"), m.get("country")


def resolve_liability_attribution_for_order(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row | dict[str, Any],
    event_at: str,
    as_of: str | None = None,
) -> tuple[str | None, str | None]:
    """根据门店并购过户记录（CLEAN_CUTOFF vs ASSUME_LIABILITIES）判定历史老订单在 event_at 的责任归属 (merchant_id, agent_id)。
    - 若订单下单后、event_at 之前存在 ASSUME_LIABILITIES 过户（effective_from <= event_at），则由该次承债过户的新商家及其代理承担；
    - 若仅存在 CLEAN_CUTOFF 过户或无过户，则继续由订单发生时商家（或此前最后一次承债商家）承担。
    """
    store_id = order_row["store_id"]
    ordered_at = order_row["ordered_at"] or order_row["completed_at"] or "2026-01-01T00:00:00Z"
    cur_m = order_row["merchant_id_occ"]
    cur_a = order_row["agent_id_occ"]

    if not store_id:
        return cur_m, cur_a

    if as_of:
        transfers = conn.execute(
            """
            SELECT * FROM store_transfers
            WHERE store_id = ? AND effective_from > ? AND effective_from <= ? AND recorded_at <= ?
            ORDER BY effective_from ASC, recorded_at ASC, rowid ASC
            """,
            (store_id, ordered_at, event_at, as_of),
        ).fetchall()
    else:
        transfers = conn.execute(
            """
            SELECT * FROM store_transfers
            WHERE store_id = ? AND effective_from > ? AND effective_from <= ?
            ORDER BY effective_from ASC, recorded_at ASC, rowid ASC
            """,
            (store_id, ordered_at, event_at),
        ).fetchall()

    for tr in transfers:
        if (tr["transfer_mode"] or "").upper() == "ASSUME_LIABILITIES":
            cur_m = tr["new_merchant_id"]
            cur_a = tr["new_agent_id"]
            if not cur_a:
                cur_a, _ = resolve_merchant_agent(conn, cur_m, at_time=tr["effective_from"], as_of=as_of)

    return cur_m, cur_a


def get_store_status_at(conn: sqlite3.Connection, store_id: str, at_time: str | None = None) -> str:
    """查询门店在指定时间点的营业状态，缺省 ACTIVE。"""
    if at_time:
        row = conn.execute(
            """
            SELECT status FROM store_status_events
            WHERE store_id = ? AND effective_from <= ?
            ORDER BY effective_from DESC, recorded_at DESC, rowid DESC
            LIMIT 1
            """,
            (store_id, at_time),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT status FROM store_status_events
            WHERE store_id = ?
            ORDER BY effective_from DESC, recorded_at DESC, rowid DESC
            LIMIT 1
            """,
            (store_id,),
        ).fetchone()
    return row["status"] if row else "ACTIVE"


def get_rider_tier_at(conn: sqlite3.Connection, rider_id: str | None, at_time: str | None = None) -> tuple[str, str | None]:
    """查询骑手在指定时间点的 (tier, agent_id)，未注册兜底 ('STANDARD', None)。"""
    if not rider_id:
        return "STANDARD", None
    if at_time:
        row = conn.execute(
            """
            SELECT tier, agent_id FROM rider_changes
            WHERE rider_id = ? AND effective_from <= ?
            ORDER BY effective_from DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (rider_id, at_time),
        ).fetchone()
        if row:
            return row["tier"], row["agent_id"]
    row = conn.execute("SELECT tier, agent_id FROM riders WHERE rider_id = ?", (rider_id,)).fetchone()
    if row:
        return row["tier"], row["agent_id"]
    return "STANDARD", None


def find_active_rule(
    conn: sqlite3.Connection,
    country: str,
    at_time: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    """查询在指定国家、业务时间 at_time（及可选知晓时间 as_of）命中的有效规则。"""
    if as_of:
        rows = conn.execute(
            """
            SELECT * FROM rules
            WHERE country = ? AND effective_from <= ? AND published_at <= ?
            ORDER BY effective_from DESC, published_at DESC, rowid DESC
            """,
            (country, at_time, as_of),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT * FROM rules
            WHERE country = ? AND effective_from <= ?
            ORDER BY effective_from DESC, published_at DESC, rowid DESC
            """,
            (country, at_time),
        ).fetchall()

    for r in rows:
        eff_to = r["effective_to"]
        if eff_to and at_time >= eff_to and at_time != r["effective_from"]:
            continue
        return {
            "rule_id": r["rule_id"],
            "country": r["country"],
            "settlement_currency": r["settlement_currency"],
            "currency_decimals": int(r["currency_decimals"]),
            "effective_from": r["effective_from"],
            "effective_to": r["effective_to"],
            "published_at": r["published_at"],
            "tax_mode": r["tax_mode"],
            "default_tax_rate": r["default_tax_rate"],
            "category_tax_rates": json.loads(r["category_tax_rates_json"] or "{}"),
            "settlement_delay_days": int(r["settlement_delay_days"]),
            "commission_tiers": json.loads(r["commission_tiers_json"] or "[]"),
            "annual_rebate_tiers": json.loads(r["annual_rebate_tiers_json"] or "[]"),
            "ext_config": json.loads(r["ext_config_json"] or "{}"),
        }
    return None


def find_active_contract_override(
    conn: sqlite3.Connection,
    store_id: str | None,
    merchant_id: str | None,
    at_time: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    """查询命中的专属协议覆盖，优先级：门店协议（STORE） > 商家协议（MERCHANT） > None。"""
    candidates = []
    if store_id:
        candidates.append((store_id, "STORE"))
    if merchant_id:
        candidates.append((merchant_id, "MERCHANT"))

    for tid, ttype in candidates:
        if as_of:
            rows = conn.execute(
                """
                SELECT * FROM contract_overrides
                WHERE target_id = ? AND UPPER(target_type) = ?
                  AND effective_from <= ? AND recorded_at <= ?
                ORDER BY effective_from DESC, recorded_at DESC, rowid DESC
                """,
                (tid, ttype, at_time, as_of),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM contract_overrides
                WHERE target_id = ? AND UPPER(target_type) = ?
                  AND effective_from <= ?
                ORDER BY effective_from DESC, recorded_at DESC, rowid DESC
                """,
                (tid, ttype, at_time),
            ).fetchall()

        for r in rows:
            eff_to = r["effective_to"]
            if eff_to and at_time >= eff_to and at_time != r["effective_from"]:
                continue
            return {
                "contract_id": r["contract_id"],
                "target_id": r["target_id"],
                "target_type": r["target_type"],
                "commission_tiers": json.loads(r["commission_tiers_json"] or "[]"),
                "settlement_delay_days": r["settlement_delay_days"],
                "effective_from": r["effective_from"],
                "effective_to": r["effective_to"],
                "recorded_at": r["recorded_at"],
            }
    return None


def resolve_effective_rule_for_order(
    conn: sqlite3.Connection,
    country: str,
    store_id: str | None,
    merchant_id: str | None,
    at_time: str,
    as_of: str | None = None,
) -> dict[str, Any]:
    """合并国家规则与门店/商家专属协议覆盖（STORE > MERCHANT > COUNTRY RULE）。"""
    base_rule = find_active_rule(conn, country, at_time, as_of=as_of)
    if not base_rule:
        raise ValueError(f"未找到国家 {country} 在 {at_time} 的生效规则")

    override = find_active_contract_override(conn, store_id, merchant_id, at_time, as_of=as_of)
    merged = dict(base_rule)
    merged["contract_id"] = None
    if override:
        merged["contract_id"] = override["contract_id"]
        if override.get("commission_tiers"):
            merged["commission_tiers"] = override["commission_tiers"]
        if override.get("settlement_delay_days") is not None:
            merged["settlement_delay_days"] = int(override["settlement_delay_days"])
    return merged


def lookup_fx_quote(
    conn: sqlite3.Connection,
    base_currency: str,
    quote_currency: str,
    date_str: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    """查询不晚于 date_str (YYYY-MM-DD) 的最新官方汇率牌价及换汇点差折后牌价。"""
    base = (base_currency or "").strip().upper()
    quote = (quote_currency or "").strip().upper()
    d_key = (date_str or "")[:10]

    if base == quote:
        return {
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": d_key or "2026-01-01",
            "rate": "1.0000",
            "spread_bps": 0,
            "effective_rate_after_spread": "1.0000",
        }

    if as_of:
        row = conn.execute(
            """
            SELECT * FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ?
              AND effective_date <= ? AND recorded_at <= ?
            ORDER BY effective_date DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (base, quote, d_key, as_of),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT * FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ?
              AND effective_date <= ?
            ORDER BY effective_date DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            (base, quote, d_key),
        ).fetchone()

    if not row:
        return None

    rate_dec = to_dec(row["rate"])
    spread_bps = int(row["spread_bps"] or 0)
    eff_after = rate_dec * (Decimal("1") - (Decimal(spread_bps) / Decimal("10000")))

    return {
        "base_currency": base,
        "quote_currency": quote,
        "effective_date": row["effective_date"],
        "rate": fmt_rate(rate_dec, 4),
        "spread_bps": spread_bps,
        "effective_rate_after_spread": fmt_rate(eff_after, 4),
        "rate_decimal": rate_dec,
        "effective_rate_decimal": eff_after,
    }


def resolve_open_accounting_period(
    conn: sqlite3.Connection,
    country: str | None,
    natural_period: str,
    recorded_at: str | None = None,
) -> str:
    """会计期间自动寻址路由：
    若该国 natural_period 未关账，直接返回 natural_period；
    若 natural_period 已关账，则自动顺延路由至该国从 max(natural_period, period_of(recorded_at)) 起的第一个未关账（Open）会计月！
    """
    eff_country = (country or "DE").strip()
    closed_rows = conn.execute(
        "SELECT period FROM closed_periods WHERE country = ?",
        (eff_country,),
    ).fetchall()
    closed_set = {r["period"] for r in closed_rows}

    if natural_period not in closed_set:
        return natural_period

    rec_period = period_of(recorded_at) if recorded_at else natural_period
    candidate = max(natural_period, rec_period)
    for _ in range(120):
        if candidate not in closed_set:
            return candidate
        candidate = next_period(candidate)
    return candidate
