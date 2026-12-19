# -*- coding: utf-8 -*-
"""Merchant/store contract overrides and progressive bracket commission calculation."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from money import ZERO, json_dumps, json_loads, normalize_iso, parse_decimal, quantize_money


def override_contract(conn, payload: dict) -> tuple[int, dict]:
    contract_id = str(payload.get("contract_id") or "").strip()
    target_id = str(payload.get("target_id") or "").strip()
    target_type = str(payload.get("target_type") or "MERCHANT").strip().upper()
    if not contract_id or not target_id or target_type not in ("STORE", "MERCHANT"):
        return 400, {"ok": False, "error": "INVALID_CONTRACT_PAYLOAD"}

    tiers = payload.get("commission_tiers") or []
    delay_days = payload.get("settlement_delay_days")
    eff_from = normalize_iso(payload.get("effective_from")) or "2020-01-01T00:00:00Z"
    eff_to = normalize_iso(payload.get("effective_to")) if payload.get("effective_to") else None
    rec = normalize_iso(payload.get("recorded_at")) or eff_from

    existing = conn.execute("SELECT contract_id FROM contracts WHERE contract_id = ?", (contract_id,)).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE contracts SET
                target_id = ?, target_type = ?, commission_tiers_json = ?,
                settlement_delay_days = ?, effective_from = ?, effective_to = ?, recorded_at = ?
            WHERE contract_id = ?
            """,
            (target_id, target_type, json_dumps(tiers), delay_days, eff_from, eff_to, rec, contract_id),
        )
    else:
        conn.execute(
            """
            INSERT INTO contracts(
                contract_id, target_id, target_type, commission_tiers_json,
                settlement_delay_days, effective_from, effective_to, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (contract_id, target_id, target_type, json_dumps(tiers), delay_days, eff_from, eff_to, rec),
        )
    return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}


def resolve_effective_contract(
    conn,
    store_id: str | None,
    merchant_id: str | None,
    at: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    """Precedence: STORE contract > MERCHANT contract."""
    norm_at = normalize_iso(at) or "2099-01-01T00:00:00Z"
    norm_as_of = normalize_iso(as_of) if as_of else None

    for target_type, target_id in (("STORE", store_id), ("MERCHANT", merchant_id)):
        if not target_id:
            continue
        if norm_as_of:
            row = conn.execute(
                """
                SELECT * FROM contracts
                WHERE target_id = ? AND target_type = ?
                  AND effective_from <= ?
                  AND (effective_to IS NULL OR effective_to > ?)
                  AND recorded_at <= ?
                ORDER BY effective_from DESC, recorded_at DESC, seq DESC
                LIMIT 1
                """,
                (target_id, target_type, norm_at, norm_at, norm_as_of),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT * FROM contracts
                WHERE target_id = ? AND target_type = ?
                  AND effective_from <= ?
                  AND (effective_to IS NULL OR effective_to > ?)
                ORDER BY effective_from DESC, recorded_at DESC, seq DESC
                LIMIT 1
                """,
                (target_id, target_type, norm_at, norm_at),
            ).fetchone()
        if row is not None:
            return {
                "contract_id": row["contract_id"],
                "target_id": row["target_id"],
                "target_type": row["target_type"],
                "commission_tiers": json_loads(row["commission_tiers_json"], []) or [],
                "settlement_delay_days": row["settlement_delay_days"],
            }
    return None


def compute_progressive_commission(
    tiers: list[dict[str, Any]],
    start_gmv: Decimal,
    delta_gmv: Decimal,
    decimals: int = 2,
) -> tuple[Decimal, Decimal]:
    """Compute progressive/marginal commission over [start_gmv, start_gmv + delta_gmv)."""
    if delta_gmv <= ZERO or not tiers:
        return quantize_money(ZERO, decimals), quantize_money(ZERO, decimals)

    sorted_tiers = sorted(
        tiers, key=lambda t: parse_decimal(t.get("min_gmv"), ZERO) or ZERO
    )
    end_gmv = start_gmv + delta_gmv
    plat_total = ZERO
    agent_total = ZERO

    for t in sorted_tiers:
        lo = parse_decimal(t.get("min_gmv"), ZERO) or ZERO
        hi = parse_decimal(t.get("max_gmv"), None)
        seg_lo = max(start_gmv, lo)
        seg_hi = end_gmv if hi is None else min(end_gmv, hi)
        if seg_hi > seg_lo:
            span = seg_hi - seg_lo
            p_rate = parse_decimal(t.get("platform_rate"), ZERO) or ZERO
            a_rate = parse_decimal(t.get("agent_rate"), ZERO) or ZERO
            plat_total += span * p_rate
            agent_total += span * a_rate

    return quantize_money(plat_total, decimals), quantize_money(agent_total, decimals)
