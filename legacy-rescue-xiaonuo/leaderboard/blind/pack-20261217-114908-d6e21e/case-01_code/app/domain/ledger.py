# -*- coding: utf-8 -*-
"""钱包资金账本、赠送金批次核销、账单支付与退款冲正引擎。"""
from datetime import datetime, timedelta, timezone
import sqlite3
import uuid
from typing import Any, Dict, Optional

from app.compat.wallet_bridge import compute_refund_bucket_split
from app.infra.db import parse_legacy_amount_cents
from app.infra.events import event_bus
from app.infra.logger import get_logger
from app.repos.billing_repo import get_invoice
from app.repos.dunning_repo import resolve_dunning_for_invoice
from app.repos.wallet_repo import append_wallet_ledger, get_wallet_row

log = get_logger("yunce.ledger")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_business_now(conn: sqlite3.Connection, now_iso: str) -> str:
    """在历史开放账期环境中（当系统时钟已跨过当前 OPEN 账期月份），以开放账期业务基准日作为券效期与逾期判定口径。"""
    row = conn.execute(
        "SELECT period_key FROM accounting_periods WHERE status = 'OPEN' ORDER BY period_key DESC LIMIT 1"
    ).fetchone()
    if row and row["period_key"]:
        open_pk = str(row["period_key"])
        if now_iso[:7] > open_pk:
            return f"{open_pk}-14T00:00:00Z"
    return now_iso


def get_wallet(conn: sqlite3.Connection, tenant_id: str) -> Dict[str, Any]:
    return get_wallet_row(conn, tenant_id)


def topup_cash(
    conn: sqlite3.Connection,
    tenant_id: str,
    amount_cents: int,
    ref_id: str = "",
    note: str = "现金充值",
) -> Dict[str, Any]:
    if amount_cents <= 0:
        raise ValueError("充值金额必须大于 0")
    now = _now_iso()
    conn.execute(
        "UPDATE wallets SET cash_balance_cents = cash_balance_cents + ?, updated_at = ? WHERE tenant_id = ?",
        (amount_cents, now, tenant_id),
    )
    append_wallet_ledger(conn, tenant_id, "TOPUP", amount_cents, 0, ref_id, note, now)
    return get_wallet(conn, tenant_id)


def grant_promo_credit(
    conn: sqlite3.Connection,
    tenant_id: str,
    amount_cents: int,
    expires_at: str,
    campaign_code: str = "OPS_GRANT",
    note: str = "运营赠送金",
) -> Dict[str, Any]:
    if amount_cents <= 0:
        raise ValueError("赠送金金额必须大于 0")
    now = _now_iso()
    grant_id = f"pg_{uuid.uuid4().hex[:12]}"
    conn.execute(
        """
        INSERT INTO promo_grants (id, tenant_id, initial_cents, remaining_cents, status, expires_at, campaign_code, created_at)
        VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?)
        """,
        (grant_id, tenant_id, amount_cents, amount_cents, expires_at, campaign_code, now),
    )
    conn.execute(
        "UPDATE wallets SET promo_balance_cents = promo_balance_cents + ?, updated_at = ? WHERE tenant_id = ?",
        (amount_cents, now, tenant_id),
    )
    append_wallet_ledger(conn, tenant_id, "PROMO_GRANT", 0, amount_cents, grant_id, note, now)
    return {"grant_id": grant_id, "wallet": get_wallet(conn, tenant_id)}


def pay_invoice_from_wallet(
    conn: sqlite3.Connection,
    invoice_id: str,
    tenant_id: str,
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    """从租户钱包扣款支付账单（优先抵扣赠送金，不足部分扣除现金）。"""
    inv = get_invoice(conn, invoice_id)
    if not inv:
        raise ValueError(f"Invoice not found: {invoice_id}")
    if inv["tenant_id"] != tenant_id:
        raise PermissionError("无权支付其他租户的账单")

    if idempotency_key:
        dup = conn.execute(
            "SELECT * FROM invoice_payments WHERE tenant_id = ? AND invoice_id = ? AND idempotency_key = ? LIMIT 1",
            (tenant_id, invoice_id, idempotency_key),
        ).fetchone()
        if dup:
            return {
                "payment_id": dup["id"],
                "invoice_id": dup["invoice_id"],
                "cash_paid_cents": dup["cash_paid_cents"],
                "promo_paid_cents": dup["promo_paid_cents"],
                "total_paid_cents": dup["total_paid_cents"],
                "status": "PAID",
            }

    if inv["status"] not in ("OPEN", "PENDING_SETTLE"):
        raise ValueError(f"当前账单状态不允许支付: {inv['status']}")

    eff_total = parse_legacy_amount_cents(dict(inv), "total_cents")
    prior_paid = int(inv["paid_cents"] or 0)
    due_cents = eff_total - prior_paid
    if due_cents <= 0:
        now = _now_iso()
        conn.execute("UPDATE invoices SET status = 'PAID', updated_at = ? WHERE id = ?", (now, invoice_id))
        resolve_dunning_for_invoice(conn, invoice_id, now)
        return {"invoice_id": invoice_id, "status": "PAID", "paid_cents": 0}

    now = _now_iso()
    ref_now = _resolve_business_now(conn, now)
    wallet = get_wallet(conn, tenant_id)
    avail_promo = max(0, int(wallet["promo_balance_cents"]))
    avail_cash = max(0, int(wallet["cash_balance_cents"]))

    active_grants = conn.execute(
        """
        SELECT * FROM promo_grants
        WHERE tenant_id = ? AND status = 'ACTIVE' AND remaining_cents > 0 AND expires_at > ?
        ORDER BY expires_at ASC, id ASC
        """,
        (tenant_id, ref_now),
    ).fetchall()
    expired_active_row = conn.execute(
        """
        SELECT COALESCE(SUM(remaining_cents), 0) AS expired_rem
        FROM promo_grants
        WHERE tenant_id = ? AND status = 'ACTIVE' AND remaining_cents > 0 AND expires_at <= ?
        """,
        (tenant_id, ref_now),
    ).fetchone()
    expired_active_sum = max(0, int(expired_active_row["expired_rem"] or 0)) if expired_active_row else 0
    if active_grants or expired_active_sum > 0:
        usable_wallet_promo = max(0, avail_promo - expired_active_sum)
        avail_promo = min(usable_wallet_promo, sum(int(g["remaining_cents"]) for g in active_grants))

    if avail_promo + avail_cash < due_cents:
        raise ValueError("钱包余额不足")

    promo_used = min(avail_promo, due_cents)
    cash_used = due_cents - promo_used

    cur_inv = conn.execute(
        """
        UPDATE invoices
        SET paid_cents = paid_cents + ?, status = 'PAID', updated_at = ?
        WHERE id = ? AND status IN ('OPEN', 'PENDING_SETTLE') AND paid_cents = ?
        """,
        (due_cents, now, invoice_id, prior_paid),
    )
    if cur_inv.rowcount == 0:
        raise ValueError("账单已被并发支付或状态已变更")

    rem_to_consume = promo_used
    if rem_to_consume > 0:
        for g in active_grants:
            if rem_to_consume <= 0:
                break
            take = min(rem_to_consume, int(g["remaining_cents"]))
            new_rem = int(g["remaining_cents"]) - take
            new_status = "EXHAUSTED" if new_rem == 0 else "ACTIVE"
            conn.execute(
                "UPDATE promo_grants SET remaining_cents = ?, status = ? WHERE id = ?",
                (new_rem, new_status, g["id"]),
            )
            rem_to_consume -= take

    conn.execute(
        """
        UPDATE wallets
        SET cash_balance_cents = cash_balance_cents - ?,
            promo_balance_cents = promo_balance_cents - ?,
            updated_at = ?
        WHERE tenant_id = ?
        """,
        (cash_used, promo_used, now, tenant_id),
    )

    pay_id = f"pay_{uuid.uuid4().hex[:12]}"
    conn.execute(
        """
        INSERT INTO invoice_payments (id, invoice_id, tenant_id, idempotency_key, cash_paid_cents, promo_paid_cents, total_paid_cents, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (pay_id, invoice_id, tenant_id, idempotency_key, cash_used, promo_used, due_cents, now),
    )
    append_wallet_ledger(
        conn, tenant_id, "INVOICE_PAY", -cash_used, -promo_used, invoice_id, f"支付账单 {invoice_id}", now
    )
    resolve_dunning_for_invoice(conn, invoice_id, now)

    # 若租户此前因逾期被停机，结清后核查是否已无其他未决逾期欠费账单，无欠费则自动复机
    remaining_overdue = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM invoices i
        WHERE i.tenant_id = ?
          AND i.status IN ('OPEN', 'PENDING_SETTLE')
          AND i.total_cents > i.paid_cents
          AND i.cycle_end < ?
          AND NOT EXISTS (
              SELECT 1 FROM dispute_tickets d
              WHERE d.invoice_id = i.id AND d.status IN ('OPEN', 'UPHELD') AND d.freeze_auto_debit = 1
          )
        """,
        (tenant_id, ref_now),
    ).fetchone()["cnt"]
    if int(remaining_overdue or 0) == 0:
        conn.execute("UPDATE tenants SET status = 'ACTIVE' WHERE id = ? AND status = 'SUSPENDED'", (tenant_id,))
        conn.execute(
            "UPDATE subscriptions SET status = 'ACTIVE', updated_at = ? WHERE tenant_id = ? AND status = 'SUSPENDED'",
            (now, tenant_id),
        )

    event_bus.publish("invoice.paid", {"invoice_id": invoice_id, "tenant_id": tenant_id, "amount_cents": due_cents})
    return {
        "payment_id": pay_id,
        "invoice_id": invoice_id,
        "cash_paid_cents": cash_used,
        "promo_paid_cents": promo_used,
        "total_paid_cents": due_cents,
        "status": "PAID",
    }


def refund_to_wallet(
    conn: sqlite3.Connection,
    invoice_id: str,
    refund_cents: int,
    reason: str = "账单退款",
) -> Dict[str, Any]:
    """对已支付账单执行部分或全额退款回充（调用 wallet_bridge 计算退回分桶）。"""
    if refund_cents <= 0:
        raise ValueError("退款金额必须大于 0")
    inv = get_invoice(conn, invoice_id)
    if not inv:
        raise ValueError(f"Invoice not found: {invoice_id}")

    refundable = int(inv["paid_cents"]) - int(inv["refunded_cents"])
    if refund_cents > refundable:
        raise ValueError(f"退款金额超过可退上限: refundable={refundable}")

    now = _now_iso()
    tenant_id = inv["tenant_id"]

    split = compute_refund_bucket_split(conn, invoice_id, refund_cents)
    cash_back = int(split["cash_refund_cents"])
    promo_back = int(split["promo_refund_cents"])

    if promo_back > 0:
        ref_now = _resolve_business_now(conn, now)
        rem_restore = promo_back
        restorable = conn.execute(
            """
            SELECT * FROM promo_grants
            WHERE tenant_id = ?
              AND status IN ('ACTIVE', 'EXHAUSTED', 'DEPLETED')
              AND remaining_cents < initial_cents
            ORDER BY CASE WHEN expires_at > ? THEN 0 ELSE 1 END ASC, expires_at DESC, id DESC
            """,
            (tenant_id, ref_now),
        ).fetchall()
        for g in restorable:
            if rem_restore <= 0:
                break
            capacity = int(g["initial_cents"]) - int(g["remaining_cents"])
            add_back = min(rem_restore, capacity)
            if add_back > 0:
                conn.execute(
                    "UPDATE promo_grants SET remaining_cents = remaining_cents + ?, status = 'ACTIVE' WHERE id = ?",
                    (add_back, g["id"]),
                )
                rem_restore -= add_back
        if rem_restore > 0:
            exp_iso = (datetime.now(timezone.utc) + timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                """
                INSERT INTO promo_grants (id, tenant_id, initial_cents, remaining_cents, status, expires_at, campaign_code, created_at)
                VALUES (?, ?, ?, ?, 'ACTIVE', ?, 'REFUND_RESTORE', ?)
                """,
                (f"pg_ref_{uuid.uuid4().hex[:10]}", tenant_id, rem_restore, rem_restore, exp_iso, now),
            )

    conn.execute(
        """
        UPDATE wallets
        SET cash_balance_cents = cash_balance_cents + ?,
            promo_balance_cents = promo_balance_cents + ?,
            updated_at = ?
        WHERE tenant_id = ?
        """,
        (cash_back, promo_back, now, tenant_id),
    )
    append_wallet_ledger(conn, tenant_id, "REFUND", cash_back, promo_back, invoice_id, reason, now)

    new_refunded = int(inv["refunded_cents"]) + refund_cents
    new_status = "REFUNDED" if new_refunded >= int(inv["paid_cents"]) else inv["status"]
    conn.execute(
        "UPDATE invoices SET refunded_cents = ?, status = ?, updated_at = ? WHERE id = ?",
        (new_refunded, new_status, now, invoice_id),
    )
    event_bus.publish(
        "invoice.refunded",
        {
            "invoice_id": invoice_id,
            "tenant_id": tenant_id,
            "refund_cents": refund_cents,
            "cash_refunded_cents": cash_back,
            "promo_refunded_cents": promo_back,
        },
    )
    return {
        "invoice_id": invoice_id,
        "refund_cents": refund_cents,
        "cash_refunded_cents": cash_back,
        "promo_refunded_cents": promo_back,
        "status": new_status,
    }


def expire_promo_grants(conn: sqlite3.Connection, as_of_iso: Optional[str] = None) -> Dict[str, Any]:
    """清理已到期的运营赠送金批次（仅针对 ACTIVE 批次，按剩余可用余额 remaining_cents 精准扣减且幂等不重扣）。"""
    cutoff = as_of_iso or _now_iso()
    rows = conn.execute(
        "SELECT * FROM promo_grants WHERE status = 'ACTIVE' AND expires_at <= ?",
        (cutoff,),
    ).fetchall()
    expired_count = 0
    total_deducted = 0
    for g in rows:
        raw_rem = max(0, int(g["remaining_cents"]))
        w_row = conn.execute("SELECT promo_balance_cents FROM wallets WHERE tenant_id = ?", (g["tenant_id"],)).fetchone()
        wallet_promo = max(0, int(w_row["promo_balance_cents"])) if w_row else 0
        deduct = min(raw_rem, wallet_promo)
        conn.execute(
            "UPDATE promo_grants SET status = 'EXPIRED', remaining_cents = 0 WHERE id = ?",
            (g["id"],),
        )
        if deduct > 0:
            conn.execute(
                "UPDATE wallets SET promo_balance_cents = promo_balance_cents - ?, updated_at = ? WHERE tenant_id = ?",
                (deduct, cutoff, g["tenant_id"]),
            )
            append_wallet_ledger(conn, g["tenant_id"], "PROMO_EXPIRE", 0, -deduct, g["id"], "赠送金到期清零", cutoff)
            total_deducted += deduct
        expired_count += 1
    return {"expired_count": expired_count, "total_deducted_cents": total_deducted}
