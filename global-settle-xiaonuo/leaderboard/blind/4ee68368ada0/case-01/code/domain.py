# -*- coding: utf-8 -*-
"""核心业务领域逻辑：组织树双时间线查询、权限校验、规则解析与五方精确分账计算。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from money import ONE, ZERO, default_currency_decimals, fmt, quantize, to_dec


def get_org_snapshot(
    conn: sqlite3.Connection,
    at: str | None = None,
    as_of: str | None = None,
) -> dict[str, dict[str, Any]]:
    """按双时间线返回全部组织节点的最新快照 {node_id: row_dict}。"""
    clauses: list[str] = []
    params: list[Any] = []
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)
    if at is not None:
        clauses.append("effective_from <= ?")
        params.append(at)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT node_id, node_type, parent_id, country, effective_from, effective_from_raw,
               recorded_at, recorded_at_raw, metadata_json, id
        FROM org_events
        {where}
        ORDER BY effective_from ASC, recorded_at ASC, id ASC
    """
    nodes: dict[str, dict[str, Any]] = {}
    for row in conn.execute(sql, params).fetchall():
        nodes[row["node_id"]] = {
            "node_id": row["node_id"],
            "node_type": row["node_type"],
            "parent_id": row["parent_id"],
            "country": row["country"],
            "effective_from": row["effective_from"],
            "effective_from_raw": row["effective_from_raw"],
            "recorded_at": row["recorded_at"],
            "recorded_at_raw": row["recorded_at_raw"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
        }
    return nodes


def get_org_node(
    conn: sqlite3.Connection,
    node_id: str,
    at: str | None = None,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    clauses = ["node_id = ?"]
    params: list[Any] = [node_id]
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)
    if at is not None:
        clauses.append("effective_from <= ?")
        params.append(at)
    row = conn.execute(
        f"""
        SELECT node_id, node_type, parent_id, country, effective_from, effective_from_raw,
               recorded_at, recorded_at_raw, metadata_json
        FROM org_events
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from DESC, recorded_at DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if row is None:
        return None
    return {
        "node_id": row["node_id"],
        "node_type": row["node_type"],
        "parent_id": row["parent_id"],
        "country": row["country"],
        "effective_from": row["effective_from"],
        "effective_from_raw": row["effective_from_raw"],
        "recorded_at": row["recorded_at"],
        "recorded_at_raw": row["recorded_at_raw"],
        "metadata": json.loads(row["metadata_json"] or "{}"),
    }


def resolve_store_attribution(
    conn: sqlite3.Connection,
    store_id: str,
    at: str | None = None,
    as_of: str | None = None,
) -> tuple[str, str]:
    """沿着组织树向上解析门店对应的 (merchant_id, agent_id)。"""
    nodes = get_org_snapshot(conn, at=at, as_of=as_of)
    merchant_id = ""
    agent_id = ""
    visited: set[str] = set()
    cur = store_id
    while cur and cur not in visited:
        visited.add(cur)
        node = nodes.get(cur)
        if node is None:
            break
        ntype = node["node_type"]
        if ntype == "MERCHANT" and not merchant_id:
            merchant_id = node["node_id"]
        elif ntype == "AGENT" and not agent_id:
            agent_id = node["node_id"]
        cur = node["parent_id"]
    return merchant_id, agent_id


def is_ancestor_or_self(
    nodes: dict[str, dict[str, Any]],
    actor_id: str,
    target_id: str | None,
) -> bool:
    """检查 actor_id 是否为 target_id 本身或其祖先节点（HQ 拥有全局视角）。"""
    if not actor_id or actor_id == "HQ":
        return True
    if not target_id:
        return False
    if actor_id == target_id:
        return True
    visited: set[str] = set()
    cur = nodes.get(target_id, {}).get("parent_id")
    while cur and cur not in visited:
        visited.add(cur)
        if cur == actor_id:
            return True
        cur = nodes.get(cur, {}).get("parent_id")
    return False


def get_store_status(
    conn: sqlite3.Connection,
    store_id: str,
    at: str | None = None,
    as_of: str | None = None,
) -> str:
    clauses = ["store_id = ?"]
    params: list[Any] = [store_id]
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)
    if at is not None:
        clauses.append("effective_from <= ?")
        params.append(at)
    row = conn.execute(
        f"""
        SELECT status FROM store_status_events
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from DESC, recorded_at DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    return row["status"] if row is not None else "ACTIVE"


def get_rider(
    conn: sqlite3.Connection,
    rider_id: str | None,
    at: str | None = None,
    as_of: str | None = None,
) -> dict[str, Any]:
    if not rider_id:
        return {"rider_id": None, "agent_id": None, "country": None, "tier": "STANDARD"}
    clauses = ["rider_id = ?"]
    params: list[Any] = [rider_id]
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)
    if at is not None:
        clauses.append("effective_from <= ?")
        params.append(at)
    row = conn.execute(
        f"""
        SELECT rider_id, agent_id, country, tier
        FROM rider_events
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from DESC, recorded_at DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if row is None:
        return {"rider_id": rider_id, "agent_id": None, "country": None, "tier": "STANDARD"}
    return {
        "rider_id": row["rider_id"],
        "agent_id": row["agent_id"],
        "country": row["country"],
        "tier": row["tier"] or "STANDARD",
    }


def get_active_rule(
    conn: sqlite3.Connection,
    country: str,
    at: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    cc = (country or "").upper()
    clauses = ["country = ?", "effective_from <= ?", "(effective_to IS NULL OR effective_to > ?)"]
    params: list[Any] = [cc, at, at]
    if as_of is not None:
        clauses.append("published_at <= ?")
        params.append(as_of)
    row = conn.execute(
        f"""
        SELECT * FROM rules
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from DESC, published_at DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if row is None:
        return None
    return _row_to_rule(row)


def get_rule_by_id(conn: sqlite3.Connection, rule_id: str | None) -> dict[str, Any] | None:
    if not rule_id:
        return None
    row = conn.execute("SELECT * FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
    return _row_to_rule(row) if row is not None else None


def get_currency_decimals(conn: sqlite3.Connection, currency: str) -> int:
    ccy = (currency or "").upper()
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY id DESC LIMIT 1",
        (ccy,),
    ).fetchone()
    if row is not None:
        return int(row["currency_decimals"])
    return default_currency_decimals(ccy)


def _row_to_rule(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "rule_id": row["rule_id"],
        "country": row["country"],
        "settlement_currency": row["settlement_currency"],
        "currency_decimals": int(row["currency_decimals"]),
        "effective_from": row["effective_from"],
        "effective_from_raw": row["effective_from_raw"],
        "effective_to": row["effective_to"],
        "effective_to_raw": row["effective_to_raw"],
        "published_at": row["published_at"],
        "published_at_raw": row["published_at_raw"],
        "tax_mode": row["tax_mode"],
        "default_tax_rate": to_dec(row["default_tax_rate"]),
        "category_tax_rates": {
            str(k).upper(): to_dec(v) for k, v in json.loads(row["category_tax_rates_json"] or "{}").items()
        },
        "settlement_delay_days": int(row["settlement_delay_days"]),
        "commission_tiers": json.loads(row["commission_tiers_json"] or "[]"),
        "annual_rebate_tiers": json.loads(row["annual_rebate_tiers_json"] or "[]"),
        "ext_config": json.loads(row["ext_config_json"] or "{}"),
    }


def match_commission_tier(tiers: list[dict[str, Any]], cumulative_gmv: Decimal) -> tuple[Decimal, Decimal]:
    """按 [min_gmv, max_gmv) 区间匹配平档抽成费率，返回 (platform_rate, agent_rate)。"""
    if not tiers:
        return ZERO, ZERO
    sorted_tiers = sorted(tiers, key=lambda t: to_dec(t.get("min_gmv", "0"), allow_none=True))
    for tier in sorted_tiers:
        lo = to_dec(tier.get("min_gmv", "0"), allow_none=True)
        hi_raw = tier.get("max_gmv")
        hi = None if hi_raw is None else to_dec(hi_raw)
        if cumulative_gmv >= lo and (hi is None or cumulative_gmv < hi):
            return to_dec(tier.get("platform_rate", "0")), to_dec(tier.get("agent_rate", "0"))
    last = sorted_tiers[-1]
    return to_dec(last.get("platform_rate", "0")), to_dec(last.get("agent_rate", "0"))


def compute_tax_and_lines(
    lines: list[dict[str, Any]],
    tax_mode: str,
    default_tax_rate: Decimal,
    category_tax_rates: dict[str, Decimal],
    decimals: int,
    tax_charged_override: Decimal | None = None,
) -> tuple[list[dict[str, Any]], Decimal, Decimal, Decimal, dict[str, Decimal]]:
    """逐行计算商品不含税净额、税额与含税总额，返回明细与品类税额汇总。"""
    computed_lines: list[dict[str, Any]] = []
    goods_net_total = ZERO
    goods_tax_total = ZERO
    goods_gross_total = ZERO
    tax_breakdown: dict[str, Decimal] = {}

    for idx, line in enumerate(lines):
        line_id = str(line.get("line_id") or f"L{idx + 1}")
        sku = str(line.get("sku") or "")
        cat = str(line.get("category") or "DEFAULT").upper()
        unit_price = to_dec(line.get("unit_price"), f"lines[{idx}].unit_price")
        qty = to_dec(line.get("qty"), f"lines[{idx}].qty")
        rate = category_tax_rates.get(cat, default_tax_rate)

        line_amount = quantize(unit_price * qty, decimals)
        if tax_mode == "INCLUSIVE":
            line_gross = line_amount
            line_net = quantize(line_gross / (ONE + rate), decimals)
            line_tax = line_gross - line_net
        else:
            # EXCLUSIVE
            line_net = line_amount
            line_tax = quantize(line_net * rate, decimals)
            line_gross = line_net + line_tax

        goods_net_total += line_net
        goods_tax_total += line_tax
        goods_gross_total += line_gross
        tax_breakdown[cat] = tax_breakdown.get(cat, ZERO) + line_tax

        computed_lines.append({
            "line_id": line_id,
            "sku": sku,
            "category": cat,
            "unit_price": unit_price,
            "qty": qty,
            "line_gross": line_gross,
            "line_net": line_net,
            "line_tax": line_tax,
            "tax_rate": rate,
        })

    # 若价外税显式指定了 tax_charged，按显式税额调整总量与最大品类
    if tax_mode == "EXCLUSIVE" and tax_charged_override is not None:
        override = quantize(tax_charged_override, decimals)
        diff = override - goods_tax_total
        if diff != ZERO:
            if computed_lines:
                target_idx = max(range(len(computed_lines)), key=lambda i: abs(computed_lines[i]["line_net"]))
                computed_lines[target_idx]["line_tax"] += diff
                computed_lines[target_idx]["line_gross"] = (
                    computed_lines[target_idx]["line_net"] + computed_lines[target_idx]["line_tax"]
                )
                cat = computed_lines[target_idx]["category"]
                tax_breakdown[cat] = tax_breakdown.get(cat, ZERO) + diff
            goods_tax_total = override
            goods_gross_total = goods_net_total + goods_tax_total

    return computed_lines, goods_gross_total, goods_net_total, goods_tax_total, tax_breakdown


def compute_rider_payout(
    delivery_pricing: dict[str, Any],
    rider_tier: str,
    ext_config: dict[str, Any],
    decimals: int,
    *,
    base_only: bool = False,
) -> tuple[Decimal, Decimal, Decimal]:
    """计算骑手应得总额，返回 (rider_net, customer_delivery_fee, gold_bonus)。"""
    cust_fee = quantize(to_dec(delivery_pricing.get("customer_delivery_fee", "0"), allow_none=True), decimals)
    base_fee = quantize(to_dec(delivery_pricing.get("rider_base_fee", "0"), allow_none=True), decimals)
    if base_only:
        return base_fee, ZERO, ZERO

    dist = quantize(to_dec(delivery_pricing.get("distance_surcharge", "0"), allow_none=True), decimals)
    weather = quantize(to_dec(delivery_pricing.get("weather_surcharge", "0"), allow_none=True), decimals)
    night = quantize(to_dec(delivery_pricing.get("night_surcharge", "0"), allow_none=True), decimals)
    bonus_rate = to_dec(ext_config.get("gold_rider_bonus_rate", "0.10"), allow_none=True, default=Decimal("0.10"))
    gold_bonus = quantize(base_fee * bonus_rate, decimals) if (rider_tier or "").upper() == "GOLD" else ZERO
    rider_net = base_fee + dist + weather + night + gold_bonus
    return rider_net, cust_fee, gold_bonus


def compute_cancel_goods_retention(
    lines: list[dict[str, Any]],
    tax_mode: str,
    retention_rate: Decimal,
    total_goods_gross: Decimal,
    total_goods_net: Decimal,
    total_tax: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal, Decimal, dict[str, Decimal]]:
    """按留存比例拆分取消餐损的商品含税额、不含税净额与税额（尾差归入金额最大品类）。"""
    tax_breakdown: dict[str, Decimal] = {}
    if tax_mode == "INCLUSIVE":
        target_gross = quantize(total_goods_gross * retention_rate, decimals)
        acc_gross = ZERO
        acc_net = ZERO
        acc_tax = ZERO
        line_items: list[tuple[str, Decimal, Decimal, Decimal]] = []
        for ln in lines:
            lg = quantize(ln["line_gross"] * retention_rate, decimals)
            ln_net = quantize(lg / (ONE + ln["tax_rate"]), decimals)
            ln_tax = lg - ln_net
            acc_gross += lg
            acc_net += ln_net
            acc_tax += ln_tax
            line_items.append((ln["category"], lg, ln_net, ln_tax))
        diff = target_gross - acc_gross
        if diff != ZERO and line_items:
            idx = max(range(len(line_items)), key=lambda i: line_items[i][1])
            cat, lg, _, _ = line_items[idx]
            rate = lines[idx]["tax_rate"]
            new_lg = lg + diff
            new_net = quantize(new_lg / (ONE + rate), decimals)
            new_tax = new_lg - new_net
            acc_gross += diff
            acc_net += new_net - line_items[idx][2]
            acc_tax += new_tax - line_items[idx][3]
            line_items[idx] = (cat, new_lg, new_net, new_tax)
        for cat, _, _, ltax in line_items:
            tax_breakdown[cat] = tax_breakdown.get(cat, ZERO) + ltax
        return acc_gross, acc_net, acc_tax, tax_breakdown
    else:
        # EXCLUSIVE: 净额与税额分别按留存比例计算，保证 retained_gross == retained_net + retained_tax
        retained_net = quantize(total_goods_net * retention_rate, decimals)
        retained_tax = quantize(total_tax * retention_rate, decimals)
        acc_tax = ZERO
        cat_order: list[str] = []
        for ln in lines:
            lt = quantize(ln["line_tax"] * retention_rate, decimals)
            cat = ln["category"]
            tax_breakdown[cat] = tax_breakdown.get(cat, ZERO) + lt
            acc_tax += lt
            if cat not in cat_order:
                cat_order.append(cat)
        diff = retained_tax - acc_tax
        if diff != ZERO and cat_order:
            target_cat = max(cat_order, key=lambda c: abs(tax_breakdown[c]))
            tax_breakdown[target_cat] = tax_breakdown[target_cat] + diff
        return retained_net + retained_tax, retained_net, retained_tax, tax_breakdown


def format_tax_breakdown(tax_breakdown: dict[str, Decimal], decimals: int) -> dict[str, str]:
    return {k: fmt(v, decimals) for k, v in tax_breakdown.items()}


def resolve_contract_override(
    conn: sqlite3.Connection,
    store_id: str | None,
    merchant_id: str | None,
    at: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    """按优先级 STORE > MERCHANT 解析有效专属协议覆盖。"""
    for target_type, target_id in (("STORE", store_id), ("MERCHANT", merchant_id)):
        if not target_id:
            continue
        clauses = [
            "target_type = ?",
            "target_id = ?",
            "effective_from <= ?",
            "(effective_to IS NULL OR effective_to > ?)",
        ]
        params: list[Any] = [target_type, target_id, at, at]
        if as_of is not None:
            clauses.append("recorded_at <= ?")
            params.append(as_of)
        row = conn.execute(
            f"""
            SELECT * FROM contract_overrides
            WHERE {' AND '.join(clauses)}
            ORDER BY effective_from DESC, recorded_at DESC, rowid DESC
            LIMIT 1
            """,
            params,
        ).fetchone()
        if row is not None:
            return {
                "contract_id": row["contract_id"],
                "target_id": row["target_id"],
                "target_type": row["target_type"],
                "commission_tiers": json.loads(row["commission_tiers_json"] or "[]"),
                "settlement_delay_days": (
                    int(row["settlement_delay_days"]) if row["settlement_delay_days"] is not None else None
                ),
            }
    return None


def progressive_fee_cumulative(tiers: list[dict[str, Any]], amount: Decimal) -> tuple[Decimal, Decimal]:
    """计算超额累进阶梯下 [0, amount) 的累计 (platform_fee, agent_fee)。"""
    if amount <= ZERO or not tiers:
        return ZERO, ZERO
    sorted_tiers = sorted(tiers, key=lambda t: to_dec(t.get("min_gmv", "0"), allow_none=True))
    p_fee = ZERO
    a_fee = ZERO
    for tier in sorted_tiers:
        lo = to_dec(tier.get("min_gmv", "0"), allow_none=True)
        hi_raw = tier.get("max_gmv")
        hi = None if hi_raw is None else to_dec(hi_raw)
        if amount <= lo:
            break
        span = (amount - lo) if hi is None else (min(amount, hi) - lo)
        if span > ZERO:
            p_fee += span * to_dec(tier.get("platform_rate", "0"))
            a_fee += span * to_dec(tier.get("agent_rate", "0"))
    return p_fee, a_fee


def compute_progressive_commission(
    tiers: list[dict[str, Any]],
    gmv_before: Decimal,
    order_gmv: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """计算本单在超额累进阶梯下的边际佣金与等效费率。"""
    if order_gmv <= ZERO:
        return ZERO, ZERO, ZERO, ZERO
    g0 = max(ZERO, gmv_before)
    g1 = g0 + order_gmv
    p0, a0 = progressive_fee_cumulative(tiers, g0)
    p1, a1 = progressive_fee_cumulative(tiers, g1)
    p_comm = quantize(p1 - p0, decimals)
    a_comm = quantize(a1 - a0, decimals)
    eff_p_rate = (p1 - p0) / order_gmv
    eff_a_rate = (a1 - a0) / order_gmv
    return p_comm, a_comm, eff_p_rate, eff_a_rate


def allocate_proportional(total: Decimal, weights: list[Decimal], decimals: int) -> list[Decimal]:
    """按正权重比例分摊 total，尾差轧入权重最大的一项，保证精确加总。"""
    if not weights:
        return []
    total_q = quantize(total, decimals)
    if total_q == ZERO:
        return [quantize(ZERO, decimals) for _ in weights]
    w_sum = sum((w for w in weights if w > ZERO), ZERO)
    if w_sum <= ZERO:
        out = [quantize(ZERO, decimals) for _ in weights]
        out[0] = total_q
        return out
    allocs = [quantize(total_q * (w / w_sum), decimals) if w > ZERO else quantize(ZERO, decimals) for w in weights]
    diff = total_q - sum(allocs, ZERO)
    if diff != ZERO:
        idx = max(range(len(weights)), key=lambda i: weights[i])
        allocs[idx] = allocs[idx] + diff
    return allocs


def compute_tax_and_lines_with_discounts(
    lines: list[dict[str, Any]],
    tax_mode: str,
    default_tax_rate: Decimal,
    category_tax_rates: dict[str, Decimal],
    decimals: int,
    applied_coupons: list[dict[str, Any]],
    tax_charged_override: Decimal | None = None,
) -> tuple[list[dict[str, Any]], Decimal, Decimal, Decimal, Decimal, dict[str, Decimal]]:
    """逐行分摊三方联合券并计算含/不含税额。

    返回:
      (computed_lines, eff_goods_gross, eff_goods_net, raw_goods_net, eff_goods_tax, tax_breakdown)
    """
    comp_lines, raw_gross, raw_net, _, _ = compute_tax_and_lines(
        lines=lines,
        tax_mode=tax_mode,
        default_tax_rate=default_tax_rate,
        category_tax_rates=category_tax_rates,
        decimals=decimals,
        tax_charged_override=None,
    )

    for ln in comp_lines:
        ln["raw_base_amount"] = ln["line_gross"] if tax_mode == "INCLUSIVE" else ln["line_net"]
        ln["discount_total"] = ZERO
        ln["discount_merchant"] = ZERO
        ln["discount_platform"] = ZERO
        ln["discount_agent"] = ZERO

    # 逐张券在命中的正金额商品行间按原价占比分摊
    for cpn in applied_coupons:
        allowed = {str(c).upper() for c in (cpn.get("allowed_categories") or [])}
        eligible_idxs = [
            i for i, ln in enumerate(comp_lines)
            if ln["raw_base_amount"] > ZERO and (not allowed or ln["category"] in allowed)
        ]
        if not eligible_idxs:
            eligible_idxs = [i for i, ln in enumerate(comp_lines) if ln["raw_base_amount"] > ZERO]
        weights = [comp_lines[i]["raw_base_amount"] for i in eligible_idxs]
        d_total_alloc = allocate_proportional(cpn["discount_amount"], weights, decimals)
        d_plat_alloc = allocate_proportional(cpn["platform_share"], weights, decimals)
        d_agent_alloc = allocate_proportional(cpn["agent_share"], weights, decimals)
        for pos, idx in enumerate(eligible_idxs):
            dt = d_total_alloc[pos]
            dp = d_plat_alloc[pos]
            da = d_agent_alloc[pos]
            dm = dt - dp - da
            comp_lines[idx]["discount_total"] += dt
            comp_lines[idx]["discount_platform"] += dp
            comp_lines[idx]["discount_agent"] += da
            comp_lines[idx]["discount_merchant"] += dm

    # 扣减商家自担折扣后重新剥离/计征税款
    eff_gross_total = ZERO
    eff_net_total = ZERO
    eff_tax_total = ZERO
    tax_breakdown: dict[str, Decimal] = {}

    for ln in comp_lines:
        rate = ln["tax_rate"]
        if tax_mode == "INCLUSIVE":
            eff_gross = max(ZERO, ln["line_gross"] - ln["discount_merchant"])
            eff_net = quantize(eff_gross / (ONE + rate), decimals)
            eff_tax = eff_gross - eff_net
        else:
            eff_net = max(ZERO, ln["line_net"] - ln["discount_merchant"])
            eff_tax = quantize(eff_net * rate, decimals)
            eff_gross = eff_net + eff_tax
        ln["effective_gross"] = eff_gross
        ln["effective_net"] = eff_net
        ln["effective_tax"] = eff_tax
        eff_gross_total += eff_gross
        eff_net_total += eff_net
        eff_tax_total += eff_tax
        tax_breakdown[ln["category"]] = tax_breakdown.get(ln["category"], ZERO) + eff_tax

    # 若显式指定 tax_charged，按显式税额调整总量与最大品类
    if tax_charged_override is not None and tax_mode == "EXCLUSIVE":
        override = quantize(tax_charged_override, decimals)
        diff = override - eff_tax_total
        if diff != ZERO and comp_lines:
            target_idx = max(range(len(comp_lines)), key=lambda i: abs(comp_lines[i]["effective_net"]))
            comp_lines[target_idx]["effective_tax"] += diff
            comp_lines[target_idx]["effective_gross"] = (
                comp_lines[target_idx]["effective_net"] + comp_lines[target_idx]["effective_tax"]
            )
            cat = comp_lines[target_idx]["category"]
            tax_breakdown[cat] = tax_breakdown.get(cat, ZERO) + diff
            eff_tax_total = override
            eff_gross_total = eff_net_total + eff_tax_total

    return comp_lines, eff_gross_total, eff_net_total, raw_net, eff_tax_total, tax_breakdown


def get_merchant_debt_and_equity(
    conn: sqlite3.Connection,
    merchant_id: str,
    currency: str,
    as_of: str | None = None,
) -> dict[str, Decimal]:
    """统一计算商家在指定币种下的 pending / settled / frozen / debt / withdrawn / pending_wd / available。"""
    clauses = ["merchant_id = ?", "currency = ?"]
    params: list[Any] = [merchant_id, currency]
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)

    pending_bal = ZERO
    settled_raw = ZERO
    for r in conn.execute(
        f"SELECT merchant_delta, funds_pool, released_at FROM ledger_entries WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall():
        val = to_dec(r["merchant_delta"])
        if as_of is not None:
            is_settled = r["funds_pool"] == "SETTLED" and (r["released_at"] is None or r["released_at"] <= as_of)
        else:
            is_settled = r["funds_pool"] == "SETTLED"
        if is_settled:
            settled_raw += val
        else:
            pending_bal += val

    # 冻结金额（仅统计 opened_recorded_at <= as_of 且尚未结案或 resolved_recorded_at > as_of 的争议单）
    d_clauses = ["merchant_id = ?", "currency = ?"]
    d_params: list[Any] = [merchant_id, currency]
    if as_of is not None:
        d_clauses.append("opened_recorded_at <= ?")
        d_params.append(as_of)
    frozen_bal = ZERO
    for dr in conn.execute(
        f"SELECT freeze_amount, status, resolved_recorded_at FROM disputes WHERE {' AND '.join(d_clauses)}",
        d_params,
    ).fetchall():
        if as_of is not None:
            still_open = dr["resolved_recorded_at"] is None or dr["resolved_recorded_at"] > as_of
        else:
            still_open = dr["status"] == "OPEN"
        if still_open:
            frozen_bal += to_dec(dr["freeze_amount"])

    withdrawn_total, pending_wd = get_withdrawal_totals(conn, merchant_id, currency, as_of=as_of)

    raw_equity = settled_raw - withdrawn_total - pending_wd
    if raw_equity < ZERO:
        debt_bal = -raw_equity
        settled_out = ZERO
        available = ZERO
    else:
        debt_bal = ZERO
        settled_out = settled_raw
        available = max(ZERO, raw_equity - frozen_bal)

    return {
        "pending_balance": pending_bal,
        "settled_balance": settled_out,
        "settled_raw": settled_raw,
        "frozen_balance": frozen_bal,
        "debt_balance": debt_bal,
        "withdrawn_total": withdrawn_total,
        "pending_withdrawal": pending_wd,
        "available_balance": available,
    }


def get_merchant_monthly_gmv(
    conn: sqlite3.Connection,
    merchant_id: str,
    country: str,
    period: str,
    as_of: str | None = None,
) -> Decimal:
    """统计商家在指定 (country, period) 的累计有效抽成不含税成交额 GMV（自动扣减退款回冲）。"""
    clauses = ["merchant_id = ?", "country = ?", "period = ?"]
    params: list[Any] = [merchant_id, country, period]
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)
    total = ZERO
    for r in conn.execute(
        f"SELECT commission_base_delta FROM ledger_entries WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall():
        total += to_dec(r["commission_base_delta"])
    return max(ZERO, total)


def lookup_fx_rate(
    conn: sqlite3.Connection,
    base_currency: str,
    quote_currency: str,
    date_str: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    """查询 <= effective_date 的最新有效牌价及扣除点差后的提现汇率。"""
    base = (base_currency or "").upper()
    quote = (quote_currency or "").upper()
    day = (date_str or "")[:10]
    if base == quote:
        return {
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": day,
            "rate": ONE,
            "spread_bps": 0,
            "effective_rate_after_spread": ONE,
        }
    clauses = ["base_currency = ?", "quote_currency = ?", "effective_date <= ?"]
    params: list[Any] = [base, quote, day]
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)
    row = conn.execute(
        f"""
        SELECT base_currency, quote_currency, effective_date, rate, spread_bps
        FROM fx_rates
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_date DESC, recorded_at DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if row is None:
        return None
    rate = to_dec(row["rate"])
    spread_bps = int(row["spread_bps"])
    eff_rate = rate * (ONE - Decimal(spread_bps) / Decimal("10000"))
    return {
        "base_currency": row["base_currency"],
        "quote_currency": row["quote_currency"],
        "effective_date": row["effective_date"],
        "rate": rate,
        "spread_bps": spread_bps,
        "effective_rate_after_spread": eff_rate,
    }


def next_period(period: str) -> str:
    y, m = int(period[:4]), int(period[5:7])
    if m == 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"


def resolve_open_period(
    conn: sqlite3.Connection,
    country: str,
    natural_period: str,
    recorded_at_norm: str,
) -> str:
    """自动寻址未关账会计期间：从 max(自然归属月, 系统记录月) 起顺延至首个 Open 期间。"""
    rec_period = recorded_at_norm[:7]
    cand = natural_period if natural_period >= rec_period else rec_period
    cc = (country or "").upper()
    closed = {
        r["period"]
        for r in conn.execute("SELECT period FROM closed_periods WHERE country = ?", (cc,)).fetchall()
    }
    while cand in closed:
        cand = next_period(cand)
    return cand


def is_period_closed(conn: sqlite3.Connection, country: str, period: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?",
        ((country or "").upper(), period),
    ).fetchone()
    return row is not None


def resolve_liability_owner(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row,
    event_occurred_norm: str,
) -> tuple[str, str]:
    """根据门店并购过户模式（ASSUME_LIABILITIES vs CLEAN_CUTOFF）解析售后退款与争议的责任主体。"""
    store_id = order_row["store_id"]
    tr = conn.execute(
        """
        SELECT new_merchant_id, new_agent_id
        FROM store_transfers
        WHERE store_id = ? AND transfer_mode = 'ASSUME_LIABILITIES' AND effective_from <= ?
        ORDER BY effective_from DESC, recorded_at DESC
        LIMIT 1
        """,
        (store_id, event_occurred_norm),
    ).fetchone()
    if tr is not None:
        return tr["new_merchant_id"], tr["new_agent_id"]
    return order_row["merchant_id_at_occurrence"], order_row["agent_id_at_occurrence"]


def get_withdrawal_totals(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    as_of: str | None = None,
) -> tuple[Decimal, Decimal]:
    """返回主体在结算币种下的 (withdrawn_total, pending_withdrawal)，严格支持 as_of 时点还原。"""
    clauses = ["entity_id = ?", "currency = ?"]
    params: list[Any] = [entity_id, currency]
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)
    withdrawn = ZERO
    pending = ZERO
    for r in conn.execute(
        f"SELECT amount, status, reconciled_at, returned_at FROM withdrawals WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall():
        amt = to_dec(r["amount"])
        if as_of is not None:
            if r["returned_at"] and r["returned_at"] <= as_of:
                continue
            if r["reconciled_at"] and r["reconciled_at"] <= as_of:
                withdrawn += amt
            else:
                pending += amt
        else:
            if r["status"] == "RECONCILED":
                withdrawn += amt
            elif r["status"] == "PENDING":
                pending += amt
    return withdrawn, pending


def get_entity_pool_state(
    conn: sqlite3.Connection,
    entity_id: str,
    entity_type: str,
    currency: str,
    as_of: str | None = None,
) -> dict[str, Decimal]:
    """统一计算 MERCHANT / AGENT / RIDER 的多资金池状态（含提现与欠款）。"""
    if entity_type in ("MERCHANT",):
        return get_merchant_debt_and_equity(conn, entity_id, currency, as_of=as_of)

    if entity_type == "AGENT":
        delta_col, id_col = "agent_delta", "agent_id"
    elif entity_type == "RIDER":
        delta_col, id_col = "rider_delta", "rider_id"
    else:
        delta_col, id_col = "merchant_delta", "store_id"

    clauses = [f"{id_col} = ?", "currency = ?"]
    params: list[Any] = [entity_id, currency]
    if as_of is not None:
        clauses.append("recorded_at <= ?")
        params.append(as_of)
    pending_bal = ZERO
    settled_raw = ZERO
    for r in conn.execute(
        f"SELECT {delta_col} AS d, funds_pool, released_at FROM ledger_entries WHERE {' AND '.join(clauses)}",
        params,
    ).fetchall():
        val = to_dec(r["d"])
        if as_of is not None:
            is_settled = r["funds_pool"] == "SETTLED" and (r["released_at"] is None or r["released_at"] <= as_of)
        else:
            is_settled = r["funds_pool"] == "SETTLED"
        if is_settled:
            settled_raw += val
        else:
            pending_bal += val

    withdrawn, pending_wd = get_withdrawal_totals(conn, entity_id, currency, as_of=as_of)
    raw_equity = settled_raw - withdrawn - pending_wd
    if raw_equity < ZERO:
        debt_bal = -raw_equity
        settled_out = ZERO
        available = ZERO
    else:
        debt_bal = ZERO
        settled_out = settled_raw
        available = raw_equity
    return {
        "pending_balance": pending_bal,
        "settled_balance": settled_out,
        "settled_raw": settled_raw,
        "frozen_balance": ZERO,
        "debt_balance": debt_bal,
        "withdrawn_total": withdrawn,
        "pending_withdrawal": pending_wd,
        "available_balance": available,
    }
