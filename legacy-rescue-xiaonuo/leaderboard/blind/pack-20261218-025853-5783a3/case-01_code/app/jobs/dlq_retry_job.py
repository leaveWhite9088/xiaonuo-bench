# -*- coding: utf-8 -*-
"""死信队列补偿重算任务（2025 H2 独立批处理团队维护版本）。
注意：为减少与在线服务层耦合，本任务内联了钱包余额核销逻辑以批量回收 PENDING 死信单。
"""
from datetime import datetime, timezone
import sqlite3
import uuid
from typing import Any, Dict

from app.domain.ledger import pay_invoice_from_wallet
from app.infra.db import parse_legacy_amount_cents
from app.infra.logger import get_logger
from app.repos.dunning_repo import has_active_dispute_freeze, reactivate_tenant_if_clear, resolve_dunning_for_invoice

log = get_logger("yunce.jobs.dlq")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _inline_fast_debit_for_dlq(conn: sqlite3.Connection, inv: sqlite3.Row, idem_key: str, now: str) -> None:
    """批处理死信队列补偿扣款：仅扣除账单尚未结清的剩余待付差额。"""
    tenant_id = inv["tenant_id"]
    invoice_id = inv["id"]
    if inv["status"] in ("PAID", "VOID", "REFUNDED"):
        return

    eff_total = parse_legacy_amount_cents(dict(inv), "total_cents")
    due_cents = eff_total - int(inv["paid_cents"] or 0)
    if due_cents <= 0:
        conn.execute(
            "UPDATE invoices SET status = 'PAID', updated_at = ? WHERE id = ?",
            (now, invoice_id),
        )
        resolve_dunning_for_invoice(conn, invoice_id, now)
        reactivate_tenant_if_clear(conn, tenant_id)
        return

    pay_invoice_from_wallet(conn, invoice_id, tenant_id, idempotency_key=idem_key)


def retry_pending_dlq(conn: sqlite3.Connection, max_retries: int = 3) -> Dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM settlement_dlq WHERE status = 'PENDING' AND retry_count < ? ORDER BY id ASC",
        (max_retries,),
    ).fetchall()
    recovered = 0
    still_failing = 0
    now = _now_iso()

    for idx, item in enumerate(rows):
        inv_id = item["invoice_id"]
        inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (inv_id,)).fetchone()
        if not inv:
            continue
        if inv["status"] in ("PAID", "VOID", "REFUNDED"):
            conn.execute(
                "UPDATE settlement_dlq SET status = 'RESOLVED', updated_at = ? WHERE id = ?",
                (now, item["id"]),
            )
            recovered += 1
            continue
        if has_active_dispute_freeze(conn, inv_id):
            continue

        sp_name = f"sp_dlq_{idx}"
        conn.execute(f"SAVEPOINT {sp_name}")
        try:
            _inline_fast_debit_for_dlq(conn, inv, idem_key=f"dlq:{inv_id}:{item['retry_count'] + 1}", now=now)
            conn.execute(
                "UPDATE settlement_dlq SET retry_count = retry_count + 1, status = 'RESOLVED', error_msg = '', updated_at = ? WHERE id = ?",
                (now, item["id"]),
            )
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            recovered += 1
        except Exception as exc:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            new_cnt = int(item["retry_count"]) + 1
            new_status = "DEAD" if new_cnt >= max_retries else "PENDING"
            conn.execute(
                "UPDATE settlement_dlq SET retry_count = ?, error_msg = ?, status = ?, updated_at = ? WHERE id = ?",
                (new_cnt, str(exc), new_status, now, item["id"]),
            )
            log.info("dlq_retry: inv=%s retry=%d failed=%s", inv_id, new_cnt, exc)
            still_failing += 1

    return {"recovered": recovered, "still_failing": still_failing}
