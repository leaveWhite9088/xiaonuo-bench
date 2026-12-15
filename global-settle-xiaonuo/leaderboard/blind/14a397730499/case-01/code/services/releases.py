# -*- coding: utf-8 -*-
"""担保释放服务：把到期的在途资金从 pending 担保池批量结转到 settled 已入账池。

到期口径：业务完成时间 + 规则担保天数 <= release_until（到期时刻在结算入账时已固化到分录的 due_at）。
一次释放 = 归集分录 + 账户池间搬移 + 分录状态翻转 + 释放批次留痕，全部在同一事务内完成。
结转时正数入账自动优先冲抵欠款，负数（如商家赔付骑手的空跑费）走扣款、不足转欠款。
"""
from __future__ import annotations

import sqlite3

from core import timeutil as tu
from core import validate as v
from core.errors import conflict
from core.hashing import content_hash
from db import fault_checkpoint
from services.ledger import LedgerService


class ReleaseService:
    def __init__(self, ledger: LedgerService) -> None:
        self.ledger = ledger

    # -------------------- #10 担保期满待结算资金释放 --------------------
    def release(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        release_id = v.require_str(payload, "release_id")
        country = v.optional_code(payload, "country", required=False)
        release_until = v.require_time(payload, "release_until")
        recorded_at = v.optional_time(payload, "recorded_at") or release_until
        chash = content_hash(payload, exclude=("release_id", "recorded_at"))

        existing = conn.execute("SELECT * FROM releases WHERE release_id=?", (release_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("RELEASE_CONFLICT", f"release_id {release_id} 已被内容不同的释放请求占用")
            return 200, {
                "ok": True, "release_id": release_id,
                "released_orders_count": existing["released_orders_count"], "duplicate": True,
            }

        seqs, order_ids = self.ledger.find_releasable(conn, country, tu.key(release_until))
        self.ledger.release_entries(conn, seqs, release_id, recorded_at)
        fault_checkpoint("RELEASE_POSTED")
        conn.execute(
            "INSERT INTO releases(release_id, country, release_until, recorded_at, released_orders_count, content_hash)"
            " VALUES (?,?,?,?,?,?)",
            (release_id, country, tu.key(release_until), tu.key(recorded_at), len(order_ids), chash),
        )
        return 200, {"ok": True, "release_id": release_id, "released_orders_count": len(order_ids), "duplicate": False}
