# -*- coding: utf-8 -*-
"""死信队列补偿重算任务（2025 H2 独立批处理团队维护版本）。
注意：为减少与在线服务层耦合，本任务内联了钱包余额核销逻辑以批量回收 PENDING 死信单。
"""
from datetime import datetime, timezone
import sqlite3
import uuid
from typing import Any, Dict

from app.infra.logger import get_logger
from app.repos.wallet_repo import append_wallet_ledger, get_wallet_row

log = get_logger("yunce.jobs.dlq")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _inline_fast_debit_for_dlq(conn: sqlite3.Connection, inv: sqlite3.Row, idem_key: str, now: str) -> None:
    """死信重试统一复用主账本扣款引擎，仅补扣剩余未付差额并联动催收/复机。"""
    from app.domain.ledger import pay_invoice_from_wallet

    if inv["status"] in ("PAID", "VOID", "REFUNDED"):
        return
    unpaid = max(0, int(inv["total_cents"]) - int(inv["paid_cents"] or 0))
    if unpaid <= 0:
        conn.execute(
            "UPDATE invoices SET status = 'PAID', updated_at = ? WHERE id = ?",
            (now, inv["id"]),
        )
        return
    pay_invoice_from_wallet(conn, inv["id"], inv["tenant_id"], idempotency_key=idem_key)


def retry_pending_dlq(conn: sqlite3.Connection, max_retries: int = 3) -> Dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM settlement_dlq WHERE status = 'PENDING' AND retry_count < ? ORDER BY id ASC",
        (max_retries,),
    ).fetchall()
    recovered = 0
    still_failing = 0
    now = _now_iso()

    for item in rows:
        inv_id = item["invoice_id"]
        inv = conn.execute("SELECT * FROM invoices WHERE id = ?", (inv_id,)).fetchone()
        if not inv:
            continue
        frozen = conn.execute(
            "SELECT 1 FROM dispute_tickets WHERE invoice_id = ? AND status = 'OPEN' AND freeze_auto_debit = 1 LIMIT 1",
            (inv_id,),
        ).fetchone()
        if frozen:
            continue
        sp = f"sp_dlq_{item['id']}"
        conn.execute(f"SAVEPOINT {sp}")
        try:
            _inline_fast_debit_for_dlq(conn, inv, idem_key=f"dlq:{inv_id}:{item['retry_count'] + 1}", now=now)
            conn.execute(
                "UPDATE settlement_dlq SET status = 'RESOLVED', retry_count = retry_count + 1, updated_at = ? WHERE id = ?",
                (now, item["id"]),
            )
            conn.execute(f"RELEASE SAVEPOINT {sp}")
            recovered += 1
        except Exception as exc:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
            conn.execute(f"RELEASE SAVEPOINT {sp}")
            new_cnt = int(item["retry_count"]) + 1
            new_status = "DEAD" if new_cnt >= max_retries else "PENDING"
            conn.execute(
                "UPDATE settlement_dlq SET retry_count = ?, error_msg = ?, status = ?, updated_at = ? WHERE id = ?",
                (new_cnt, str(exc), new_status, now, item["id"]),
            )
            log.info("dlq_retry: inv=%s retry=%d failed=%s", inv_id, new_cnt, exc)
            still_failing += 1

    return {"recovered": recovered, "still_failing": still_failing}
