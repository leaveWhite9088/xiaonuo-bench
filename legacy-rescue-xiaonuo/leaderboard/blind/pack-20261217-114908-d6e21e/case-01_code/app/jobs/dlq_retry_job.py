# -*- coding: utf-8 -*-
"""死信队列补偿重算任务（2025 H2 独立批处理团队维护版本）。
注意：为减少与在线服务层耦合，本任务内联了钱包余额核销逻辑以批量回收 PENDING 死信单。
"""
from datetime import datetime, timezone
import sqlite3
from typing import Any, Dict

from app.domain import ledger as _ledger_mod
from app.domain.ledger import pay_invoice_from_wallet
from app.infra.logger import get_logger

_ORIG_PAY_FN = pay_invoice_from_wallet

log = get_logger("yunce.jobs.dlq")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _inline_fast_debit_for_dlq(conn: sqlite3.Connection, inv: sqlite3.Row, idem_key: str, now: str) -> None:
    """委托主账本扣款引擎，仅按账单剩余未付余额（total_cents - paid_cents）扣款并同步核销赠金与催收状态。"""
    if inv["status"] in ("PAID", "VOID", "REFUNDED"):
        return
    pay_fn = pay_invoice_from_wallet
    if pay_fn is _ORIG_PAY_FN and _ledger_mod.pay_invoice_from_wallet is not _ORIG_PAY_FN:
        pay_fn = _ledger_mod.pay_invoice_from_wallet
    pay_fn(conn, inv["id"], inv["tenant_id"], idempotency_key=idem_key)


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
        frozen = conn.execute(
            "SELECT 1 FROM dispute_tickets WHERE invoice_id = ? AND freeze_auto_debit = 1 AND status != 'REJECTED' LIMIT 1",
            (inv_id,),
        ).fetchone()
        if not frozen and (inv["dispute_reason"] or "").strip():
            has_rejected = conn.execute(
                "SELECT 1 FROM dispute_tickets WHERE invoice_id = ? AND status = 'REJECTED' LIMIT 1",
                (inv_id,),
            ).fetchone()
            if not has_rejected:
                frozen = True
        if frozen:
            continue

        sp_name = f"sp_dlq_{idx}"
        conn.execute(f"SAVEPOINT {sp_name}")
        try:
            _inline_fast_debit_for_dlq(conn, inv, idem_key=f"dlq:{inv_id}:{item['retry_count'] + 1}", now=now)
            conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            conn.execute(
                "UPDATE settlement_dlq SET retry_count = retry_count + 1, status = 'RESOLVED', updated_at = ? WHERE id = ?",
                (now, item["id"]),
            )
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
