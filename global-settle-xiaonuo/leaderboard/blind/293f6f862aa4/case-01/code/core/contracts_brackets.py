# -*- coding: utf-8 -*-
"""商家/门店专属协议覆盖、超额累进分段计费与月度阶梯退单跌破门槛回补清算引擎。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from core.accounts import (
    apply_settled_credit_repaying_debt,
    apply_settled_deduction_with_debt,
)
from core.org_rider import get_hq_id, resolve_org_snapshot
from core.periods import resolve_posting_period
from core.rules import find_active_rule
from core.utils import BizError, fmt_money, parse_iso_ts, quantize_money, to_dec
from db import TrackedConnection

VALID_CONTRACT_TARGETS = {"MERCHANT", "STORE"}


def override_contract(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    contract_id = str(payload.get("contract_id") or "").strip()
    target_id = str(payload.get("target_id") or "").strip()
    target_type = str(payload.get("target_type") or "").strip().upper()
    effective_from = str(payload.get("effective_from") or "").strip()
    raw_eff_to = payload.get("effective_to")
    effective_to = str(raw_eff_to).strip() if raw_eff_to is not None and str(raw_eff_to).strip() else None
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()

    if not contract_id or not target_id or not effective_from:
        raise BizError(400, "INVALID_CONTRACT", "contract_id, target_id, effective_from 不能为空")
    if target_type not in VALID_CONTRACT_TARGETS:
        raise BizError(400, "INVALID_TARGET_TYPE", f"target_type 必须为 MERCHANT 或 STORE: {target_type}")

    org_row = conn.execute(
        "SELECT node_type FROM org_changes WHERE node_id = ? ORDER BY seq DESC LIMIT 1",
        (target_id,),
    ).fetchone()
    if org_row is None:
        raise BizError(404, "TARGET_NOT_FOUND", f"协议目标节点不存在: {target_id}")
    if org_row["node_type"] != target_type:
        raise BizError(400, "TARGET_TYPE_MISMATCH", f"{target_id} 实际类型为 {org_row['node_type']}，与 {target_type} 不符")

    eff_from_ts = parse_iso_ts(effective_from, "effective_from")
    eff_to_ts = parse_iso_ts(effective_to, "effective_to") if effective_to else None
    if eff_to_ts is not None and eff_to_ts <= eff_from_ts:
        raise BizError(400, "INVALID_EFFECTIVE_RANGE", "effective_to 必须晚于 effective_from")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    tiers_raw = payload.get("commission_tiers") or []
    if not isinstance(tiers_raw, list) or len(tiers_raw) == 0:
        raise BizError(400, "INVALID_COMMISSION_TIERS", "commission_tiers 必须为非空数组")
    norm_tiers: list[dict[str, Any]] = []
    for idx, t in enumerate(tiers_raw):
        if not isinstance(t, dict):
            raise BizError(400, "INVALID_TIER", f"commission_tiers[{idx}] 必须为对象")
        min_g = to_dec(t.get("min_gmv", "0"), f"tier[{idx}].min_gmv")
        max_g = to_dec(t["max_gmv"], f"tier[{idx}].max_gmv") if t.get("max_gmv") is not None else None
        if max_g is not None and max_g <= min_g:
            raise BizError(400, "INVALID_TIER", "max_gmv 必须大于 min_gmv")
        p_r = to_dec(t.get("platform_rate"), f"tier[{idx}].platform_rate")
        a_r = to_dec(t.get("agent_rate", "0"), f"tier[{idx}].agent_rate")
        norm_tiers.append({
            "min_gmv": str(min_g),
            "max_gmv": str(max_g) if max_g is not None else None,
            "platform_rate": str(p_r),
            "agent_rate": str(a_r),
        })
    norm_tiers.sort(key=lambda x: Decimal(x["min_gmv"]))

    raw_delay = payload.get("settlement_delay_days")
    delay_days: int | None = None
    if raw_delay is not None:
        if not isinstance(raw_delay, int) or isinstance(raw_delay, bool) or raw_delay < 0:
            raise BizError(400, "INVALID_DELAY_DAYS", f"非法 settlement_delay_days: {raw_delay}")
        delay_days = raw_delay

    existing = conn.execute(
        "SELECT contract_id, target_id FROM contract_overrides WHERE contract_id = ?",
        (contract_id,),
    ).fetchone()
    resp = {"ok": True, "contract_id": contract_id, "target_id": target_id}
    if existing is not None:
        return 200, resp

    conn.execute(
        """
        INSERT INTO contract_overrides (
            contract_id, target_id, target_type, commission_tiers_json,
            settlement_delay_days, effective_from, effective_from_ts,
            effective_to, effective_to_ts, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            contract_id,
            target_id,
            target_type,
            json.dumps(norm_tiers, ensure_ascii=False),
            delay_days,
            effective_from,
            eff_from_ts,
            effective_to,
            eff_to_ts,
            recorded_at,
            rec_ts,
        ),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
        VALUES ('CONTRACT_OVERRIDE', ?, ?, ?, ?)
        """,
        (contract_id, target_id, json.dumps(resp, ensure_ascii=False), rec_ts),
    )
    return 200, resp


def _find_contract_override(
    conn: TrackedConnection,
    target_type: str,
    target_id: str,
    at_ts: int,
    as_of_ts: int | None = None,
) -> dict[str, Any] | None:
    clauses = [
        "target_type = ?",
        "target_id = ?",
        "effective_from_ts <= ?",
        "(effective_to_ts IS NULL OR ? < effective_to_ts)",
    ]
    params: list[Any] = [target_type, target_id, at_ts, at_ts]
    if as_of_ts is not None:
        clauses.append("recorded_at_ts <= ?")
        params.append(as_of_ts)

    row = conn.execute(
        f"""
        SELECT * FROM contract_overrides
        WHERE {' AND '.join(clauses)}
        ORDER BY recorded_at_ts DESC, effective_from_ts DESC, seq DESC
        LIMIT 1
        """,
        tuple(params),
    ).fetchone()
    if row is None:
        return None
    return {
        "contract_id": str(row["contract_id"]),
        "commission_tiers": json.loads(row["commission_tiers_json"]),
        "settlement_delay_days": row["settlement_delay_days"],
    }


def resolve_effective_rule_with_contracts(
    conn: TrackedConnection,
    *,
    country: str,
    store_id: str,
    merchant_id: str,
    at_ts: int,
    as_of_ts: int | None = None,
) -> dict[str, Any] | None:
    """按优先级（门店专属协议 > 商家专属协议 > 国家通用规则）合并生效清结算规则。"""
    base_rule = find_active_rule(conn, country, at_ts, as_of_ts)
    if base_rule is None and as_of_ts is not None:
        base_rule = find_active_rule(conn, country, at_ts)
    if base_rule is None:
        return None

    merged = dict(base_rule)
    merged["contract_id_used"] = None

    # 先查门店级覆盖，未命中再查商家级覆盖
    ctr = _find_contract_override(conn, "STORE", store_id, at_ts, as_of_ts)
    if ctr is None:
        ctr = _find_contract_override(conn, "MERCHANT", merchant_id, at_ts, as_of_ts)

    if ctr is not None:
        merged["commission_tiers"] = ctr["commission_tiers"]
        if ctr["settlement_delay_days"] is not None:
            merged["settlement_delay_days"] = int(ctr["settlement_delay_days"])
        merged["contract_id_used"] = ctr["contract_id"]
    return merged


def eval_cumulative_progressive_commission(
    gmv: Decimal,
    tiers: list[dict[str, Any]],
) -> tuple[Decimal, Decimal]:
    """计算累计成交额 [0, gmv] 在超额累进阶梯下的精确未舍入 (platform_comm, agent_comm)。"""
    if gmv <= Decimal("0") or not tiers:
        return Decimal("0"), Decimal("0")
    plat_acc = Decimal("0")
    agent_acc = Decimal("0")
    for t in tiers:
        low = Decimal(t["min_gmv"])
        high = Decimal(t["max_gmv"]) if t.get("max_gmv") is not None else None
        if gmv <= low:
            continue
        upper = min(gmv, high) if high is not None else gmv
        slice_amt = upper - low
        if slice_amt > Decimal("0"):
            plat_acc += slice_amt * Decimal(t["platform_rate"])
            agent_acc += slice_amt * Decimal(t["agent_rate"])
    return plat_acc, agent_acc


def compute_marginal_progressive_commission(
    prior_gmv: Decimal,
    order_base: Decimal,
    tiers: list[dict[str, Any]],
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """计算当单 [prior_gmv, prior_gmv + order_base] 跨档分段的超额累进佣金。"""
    if order_base <= Decimal("0"):
        z = quantize_money(Decimal("0"), decimals)
        return z, z
    p0, a0 = eval_cumulative_progressive_commission(max(Decimal("0"), prior_gmv), tiers)
    p1, a1 = eval_cumulative_progressive_commission(max(Decimal("0"), prior_gmv) + order_base, tiers)
    return quantize_money(p1 - p0, decimals), quantize_money(a1 - a0, decimals)


def extract_r1_compatible_order_commissions(order_row: Any) -> tuple[Decimal, Decimal, Decimal]:
    """兼容第 1 轮已落盘老订单与第 2 轮新订单，提取当前净 (comm_base_net, platform_comm_net, agent_comm_net)。"""
    decimals = int(order_row["currency_decimals"] or 2)
    # 若已有 initial_settlement_json 或已写入非零佣金列则直接读取
    init_raw = order_row["initial_settlement_json"] or "{}"
    if init_raw != "{}":
        return (
            Decimal(order_row["comm_base_net"]),
            Decimal(order_row["platform_comm_net"]),
            Decimal(order_row["agent_comm_net"]),
        )
    # 第 1 轮老单无优惠券：从 net_splits 与配送费无损反推实际已扣佣金
    comm_base = Decimal(order_row["comm_base_net"])
    if comm_base == Decimal("0") and Decimal(order_row["item_ex_tax_settled"] or "0") > Decimal("0"):
        comm_base = Decimal(order_row["item_ex_tax_settled"])
    splits = json.loads(order_row["net_splits_json"] or "{}")
    if not splits:
        return Decimal("0"), Decimal("0"), Decimal("0")
    fx = Decimal(order_row["fx_rate_used"] or "1")
    dp = json.loads(order_row["delivery_pricing_json"] or "{}")
    cust_deliv_ccy = quantize_money(Decimal(str(dp.get("customer_delivery_fee", "0"))) * fx, decimals)
    rider_net = Decimal(splits.get("rider_net", "0"))
    plat_net = Decimal(splits.get("platform_net", "0"))
    agent_net = Decimal(splits.get("agent_net", "0"))
    # Round 1: platform_net = platform_comm + cust_deliv - rider_net
    plat_comm = quantize_money(plat_net - cust_deliv_ccy + rider_net, decimals)
    return comm_base, plat_comm, agent_net


def settle_period_brackets(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """#25 月度超额累进阶梯清算回补：对退单跌破阶梯门槛导致的低扣/多扣佣金生成幂等 ADJUSTMENT 分录。"""
    settlement_id = str(payload.get("settlement_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    settled_at = str(payload.get("settled_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or settled_at).strip()

    if not settlement_id or not country or not period or not settled_at:
        raise BizError(400, "INVALID_BRACKET_SETTLEMENT", "settlement_id, country, period, settled_at 不能为空")

    settled_at_ts = parse_iso_ts(settled_at, "settled_at")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute(
        "SELECT response_json FROM bracket_settlements WHERE settlement_id = ?",
        (settlement_id,),
    ).fetchone()
    if existing is not None:
        return 200, json.loads(existing["response_json"])

    # 查找该国该账期所有已完成订单涉及的商家
    order_rows = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ? AND period = ? AND status = 'COMPLETED'
        ORDER BY occurred_at_ts ASC, order_id ASC
        """,
        (country, period),
    ).fetchall()

    by_merch_ccy: dict[tuple[str, str], list[Any]] = {}
    for r in order_rows:
        key = (str(r["merchant_id_occ"]), str(r["settlement_currency"]))
        by_merch_ccy.setdefault(key, []).append(r)

    orgs = resolve_org_snapshot(conn, valid_at_ts=settled_at_ts, as_of_ts=rec_ts)
    if not orgs:
        orgs = resolve_org_snapshot(conn)
    hq_id = get_hq_id(orgs)

    adjustments_out: list[dict[str, Any]] = []

    for (merch_id, ccy), m_orders in sorted(by_merch_ccy.items()):
        decimals = int(m_orders[0]["currency_decimals"])
        agent_id = str(m_orders[-1]["agent_id_occ"])

        # 按当月各单最终净有效抽成基数，从 0 重新滚动计算应缴超额累进佣金
        cum_gmv = Decimal("0")
        target_plat_comm = Decimal("0")
        target_agent_comm = Decimal("0")
        actual_plat_comm = Decimal("0")
        actual_agent_comm = Decimal("0")

        for ord_row in m_orders:
            c_base, p_actual, a_actual = extract_r1_compatible_order_commissions(ord_row)
            actual_plat_comm = quantize_money(actual_plat_comm + p_actual, decimals)
            actual_agent_comm = quantize_money(actual_agent_comm + a_actual, decimals)
            if c_base <= Decimal("0"):
                continue
            eff_rule = resolve_effective_rule_with_contracts(
                conn,
                country=country,
                store_id=str(ord_row["store_id"]),
                merchant_id=merch_id,
                at_ts=int(ord_row["occurred_at_ts"]),
                as_of_ts=rec_ts,
            )
            tiers = eff_rule["commission_tiers"] if eff_rule else []
            p_should, a_should = compute_marginal_progressive_commission(
                cum_gmv, c_base, tiers, decimals
            )
            target_plat_comm = quantize_money(target_plat_comm + p_should, decimals)
            target_agent_comm = quantize_money(target_agent_comm + a_should, decimals)
            cum_gmv = quantize_money(cum_gmv + c_base, decimals)

        # 扣除同账期历史已做过的阶梯清算差额，支持多次增量清算完全幂等
        prev_adjs = conn.execute(
            """
            SELECT delta_platform_net, delta_agent_net
            FROM merchant_period_adjustments
            WHERE merchant_id = ? AND period = ? AND currency = ?
            """,
            (merch_id, period, ccy),
        ).fetchall()
        booked_plat = quantize_money(
            actual_plat_comm + sum((Decimal(x["delta_platform_net"]) for x in prev_adjs), Decimal("0")),
            decimals,
        )
        booked_agent = quantize_money(
            actual_agent_comm + sum((Decimal(x["delta_agent_net"]) for x in prev_adjs), Decimal("0")),
            decimals,
        )

        delta_plat = quantize_money(target_plat_comm - booked_plat, decimals)
        delta_agent = quantize_money(target_agent_comm - booked_agent, decimals)
        delta_merch = quantize_money(-(delta_plat + delta_agent), decimals)

        if delta_plat == Decimal("0") and delta_agent == Decimal("0"):
            continue

        posting_period = resolve_posting_period(conn, country, period, recorded_at)

        # 写入 ADJUSTMENT 五方守恒总账分录（商家 + 平台 + 代理 = 0，若原账期已关账则顺延落入开放账期）
        cur = conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_id, order_id, entry_type, country, period, currency, decimals, store_id,
                merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                tax_breakdown_delta_json, occurred_at, occurred_at_ts, recorded_at, recorded_at_ts, explanation
            ) VALUES (NULL, ?, 'ADJUSTMENT', ?, ?, ?, ?, NULL, ?, ?, '', ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?)
            """,
            (
                f"BRACKET_{period}_{merch_id}",
                country,
                posting_period,
                ccy,
                decimals,
                merch_id,
                agent_id,
                fmt_money(delta_merch, decimals),
                fmt_money(delta_plat, decimals),
                fmt_money(delta_agent, decimals),
                fmt_money(Decimal("0"), decimals),
                fmt_money(Decimal("0"), decimals),
                fmt_money(Decimal("0"), decimals),
                settled_at,
                settled_at_ts,
                recorded_at,
                rec_ts,
                f"Monthly progressive bracket true-up ({settlement_id})",
            ),
        )
        seq = int(cur.lastrowid)
        conn.execute("UPDATE ledger_entries SET entry_id = ? WHERE seq = ?", (f"LE_{seq:04d}", seq))

        # 同步更新三方资金池（支持穿仓欠款自动记账与冲抵）
        for ent_id, d_val in ((merch_id, delta_merch), (hq_id, delta_plat), (agent_id, delta_agent)):
            if d_val > Decimal("0"):
                apply_settled_credit_repaying_debt(
                    conn,
                    entity_id=ent_id,
                    currency=ccy,
                    decimals=decimals,
                    credit_amount=d_val,
                    ref_type="BRACKET_ADJUSTMENT",
                    ref_id=settlement_id,
                    recorded_at=recorded_at,
                    recorded_at_ts=rec_ts,
                    from_pending=False,
                )
            elif d_val < Decimal("0"):
                apply_settled_deduction_with_debt(
                    conn,
                    entity_id=ent_id,
                    currency=ccy,
                    decimals=decimals,
                    deduction_abs=abs(d_val),
                    ref_type="BRACKET_ADJUSTMENT",
                    ref_id=settlement_id,
                    recorded_at=recorded_at,
                    recorded_at_ts=rec_ts,
                )

        conn.execute(
            """
            INSERT INTO merchant_period_adjustments (
                settlement_id, merchant_id, period, currency,
                delta_merchant_net, delta_platform_net, delta_agent_net, recorded_at_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                settlement_id,
                merch_id,
                period,
                ccy,
                fmt_money(delta_merch, decimals),
                fmt_money(delta_plat, decimals),
                fmt_money(delta_agent, decimals),
                rec_ts,
            ),
        )
        adjustments_out.append({
            "merchant_id": merch_id,
            "currency": ccy,
            "delta_merchant_net": fmt_money(delta_merch, decimals),
            "delta_platform_net": fmt_money(delta_plat, decimals),
            "delta_agent_net": fmt_money(delta_agent, decimals),
        })

    resp = {
        "ok": True,
        "settlement_id": settlement_id,
        "period": period,
        "adjusted_merchants_count": len(adjustments_out),
        "adjustments": adjustments_out,
    }
    conn.execute(
        """
        INSERT INTO bracket_settlements (
            settlement_id, country, period, settled_at, recorded_at, recorded_at_ts, response_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (settlement_id, country, period, settled_at, recorded_at, rec_ts, json.dumps(resp, ensure_ascii=False)),
    )
    return 200, resp
