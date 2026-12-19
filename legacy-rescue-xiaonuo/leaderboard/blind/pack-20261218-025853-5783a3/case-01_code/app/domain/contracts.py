# -*- coding: utf-8 -*-
"""企业大客户框架协议：最低月度保底消费 (Minimum Commit) 与超额协议折扣。"""
import sqlite3
from typing import Any, Dict, Optional

from app.domain.money import apply_bps
from app.repos.tenant_repo import get_active_enterprise_contract
from app.utils.date_windows import utc_now_iso


def apply_enterprise_contract_terms(
    conn: sqlite3.Connection,
    tenant_id: str,
    base_fee_cents: int,
    overage_fee_cents: int,
    as_of_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """若租户签有有效企业大客户协议，应用超额折扣、整单协议折让与最低消费保底补足。"""
    contract = get_active_enterprise_contract(conn, tenant_id)
    if not contract or contract.get("status") != "ACTIVE":
        return {
            "has_contract": False,
            "base_fee_cents": base_fee_cents,
            "overage_fee_cents": overage_fee_cents,
            "commit_topup_cents": 0,
            "subtotal_cents": base_fee_cents + overage_fee_cents,
        }

    ref_iso = as_of_iso or utc_now_iso()
    if ref_iso < str(contract["valid_from"]) or ref_iso > str(contract["valid_until"]):
        return {
            "has_contract": False,
            "base_fee_cents": base_fee_cents,
            "overage_fee_cents": overage_fee_cents,
            "commit_topup_cents": 0,
            "subtotal_cents": base_fee_cents + overage_fee_cents,
        }

    disc_bps = int(contract.get("custom_overage_discount_bps", 0) or 0)
    discounted_overage = max(0, overage_fee_cents - apply_bps(overage_fee_cents, disc_bps))

    raw_sub = base_fee_cents + discounted_overage
    memo_bps = int(contract.get("credit_memo_bps", 0) or 0)
    memo_discount = apply_bps(raw_sub, memo_bps) if memo_bps > 0 else 0
    after_memo_sub = max(0, raw_sub - memo_discount)

    min_commit = int(contract.get("min_monthly_commit_cents", 0) or 0)
    commit_topup = max(0, min_commit - after_memo_sub)
    floored_sub = after_memo_sub + commit_topup

    return {
        "has_contract": True,
        "contract_id": contract["id"],
        "base_fee_cents": base_fee_cents,
        "overage_fee_cents": discounted_overage,
        "commit_topup_cents": floored_sub - raw_sub,
        "subtotal_cents": floored_sub,
    }
