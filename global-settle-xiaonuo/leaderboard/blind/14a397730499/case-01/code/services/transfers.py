# -*- coding: utf-8 -*-
"""门店所有权并购过户（#31）与“谁对一笔订单负责”的归属判定。

两种交割模式（自 effective_from 起）：
- CLEAN_CUTOFF（净资产切割）：只有过户后的新订单归新商家；历史老订单的担保款、售后退款、争议扣罚、
  年度重算一律仍归发生时商家及其原代理。
- ASSUME_LIABILITIES（承债整体收购）：
  1) 过户前已下达的历史老订单，其在途担保款的净头寸由新商家（及其上级代理）承接——用承接表记录、
     搬动资金池，但不改写任何分录；之后释放进新商家的结算池；门店再次转手时，在途款从现持有人名下转给下一家；
  2) 过户生效后针对这些老订单新发生的售后退款与订单关联争议扣罚，商家与代理责任由新商家（及其上级代理）承担；
  3) 年度返点与佣金重算时，该门店全年订单整体并入新商家名下。

过户同时给门店的 org 节点追加一个新版本（parent 指向新商家），组织树与 explain 的“当前归属”随之切换。
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core import validate as v
from core.errors import bad_request, conflict, not_found
from core.hashing import content_hash
from db import fault_checkpoint
from domain.org import TYPE_AGENT, TYPE_MERCHANT, TYPE_STORE
from services.accounts import AccountService
from services.orgs import OrgService

MODE_CLEAN_CUTOFF = "CLEAN_CUTOFF"
MODE_ASSUME_LIABILITIES = "ASSUME_LIABILITIES"
TRANSFER_MODES = (MODE_CLEAN_CUTOFF, MODE_ASSUME_LIABILITIES)

_PENDING_ENTRY_COLUMNS = "seq, order_id, merchant_id, agent_id, merchant_delta, agent_delta, currency"


class TransferService:
    def __init__(self, orgs: OrgService, accounts: AccountService) -> None:
        self.orgs = orgs
        self.accounts = accounts

    # -------------------- #31 门店所有权并购过户 --------------------
    def transfer(self, conn: sqlite3.Connection, store_id: str, payload: dict) -> dict:
        transfer_id = v.require_str(payload, "transfer_id")
        new_merchant_id = v.require_str(payload, "new_merchant_id")
        transfer_mode = v.require_enum(payload, "transfer_mode", TRANSFER_MODES)
        effective_from = v.require_time(payload, "effective_from")
        recorded_at = v.optional_time(payload, "recorded_at") or effective_from
        chash = content_hash(payload, exclude=("recorded_at",))

        body = {"ok": True, "transfer_id": transfer_id, "store_id": store_id, "new_merchant_id": new_merchant_id,
                "transfer_mode": transfer_mode}
        existing = conn.execute("SELECT * FROM store_transfers WHERE transfer_id=?", (transfer_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("TRANSFER_CONFLICT", f"过户单 {transfer_id} 已存在且内容不同")
            return {**body, "duplicate": True}

        store = self.orgs.current(conn, store_id)
        if store is None or store.node_type != TYPE_STORE:
            raise not_found("STORE_NOT_FOUND", f"门店 {store_id} 不存在")
        new_merchant = self.orgs.current(conn, new_merchant_id)
        if new_merchant is not None and new_merchant.node_type != TYPE_MERCHANT:
            raise bad_request("INVALID_REQUEST", f"接手方 {new_merchant_id} 不是商家")

        # 组织树切换：给门店追加一个新版本（新商家可以尚未注册，允许前向引用）
        self.orgs.upsert(conn, {
            "change_id": f"TRANSFER:{transfer_id}", "node_id": store_id, "node_type": TYPE_STORE,
            "parent_id": new_merchant_id, "country": store.country, "effective_from": tu.fmt(effective_from),
            "recorded_at": tu.fmt(recorded_at), "metadata": store.metadata,
        })
        conn.execute(
            "INSERT INTO store_transfers(transfer_id, store_id, old_merchant_id, new_merchant_id, transfer_mode,"
            " effective_from, recorded_at, content_hash) VALUES (?,?,?,?,?,?,?,?)",
            (transfer_id, store_id, store.parent_id, new_merchant_id, transfer_mode, tu.key(effective_from),
             tu.key(recorded_at), chash),
        )
        if transfer_mode == MODE_ASSUME_LIABILITIES:
            rows = conn.execute(
                "SELECT e.seq, e.order_id, e.merchant_id, e.agent_id, e.merchant_delta, e.agent_delta, e.currency"
                " FROM ledger_entries e JOIN orders o ON o.order_id = e.order_id"
                " WHERE e.funds_stage = 'PENDING' AND o.store_id = ? AND o.ordered_at < ? ORDER BY e.seq",
                (store_id, tu.key(effective_from)),
            ).fetchall()
            self.takeover_rows(conn, rows, transfer_id, new_merchant_id, effective_from, recorded_at)
        fault_checkpoint("STORE_TRANSFERRED")
        return {**body, "duplicate": False}

    # -------------------- 在途担保款承接 --------------------
    def agent_of(self, conn, merchant_id: str | None, at: dt.datetime, fallback: str | None = None) -> str | None:
        """商家在 at 时点的上级代理；组织链上解析不到时退回 fallback（不让代理份额凭空消失）。"""
        if merchant_id:
            agent = next((node.node_id for node in self.orgs.lineage(conn, merchant_id, at=at)
                          if node.node_type == TYPE_AGENT), None)
            if agent is not None:
                return agent
        return fallback

    def takeover_rows(self, conn, rows, transfer_id: str, new_merchant_id: str,
                      effective_from: dt.datetime, recorded_at: dt.datetime) -> int:
        """把一批在途分录的商家 / 代理份额承接给新商家及其上级代理：记承接表 + 搬资金池，分录本身不改写。

        分录可能已被更早一次承债过户承接过（门店多次转手）：承接表以分录为键更新成“现持有人 → 新商家”，
        资金也从现持有人名下搬走；现持有人已是新商家的分录不动。返回本次实际承接的分录数。
        """
        takeovers = {row["entry_seq"]: row for row in conn.execute("SELECT * FROM entry_takeovers")}
        moves: dict[tuple[str, str], Decimal] = {}
        taken = 0
        for row in rows:
            from_merchant, from_agent = owners_after_takeover(row["merchant_id"], row["agent_id"], takeovers.get(row["seq"]))
            if from_merchant == new_merchant_id:
                continue
            new_agent = self.agent_of(conn, new_merchant_id, effective_from, from_agent)
            conn.execute(
                "INSERT INTO entry_takeovers(entry_seq, transfer_id, from_merchant_id, to_merchant_id, from_agent_id,"
                " to_agent_id, recorded_at) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(entry_seq) DO UPDATE SET transfer_id=excluded.transfer_id,"
                " from_merchant_id=excluded.from_merchant_id, from_agent_id=excluded.from_agent_id,"
                " to_merchant_id=excluded.to_merchant_id, to_agent_id=excluded.to_agent_id,"
                " recorded_at=excluded.recorded_at",
                (row["seq"], transfer_id, from_merchant, new_merchant_id, from_agent, new_agent, tu.key(recorded_at)),
            )
            taken += 1
            for from_entity, to_entity, delta in (
                (from_merchant, new_merchant_id, Decimal(row["merchant_delta"])),
                (from_agent, new_agent, Decimal(row["agent_delta"])),
            ):
                if from_entity and to_entity and delta != 0:
                    moves[(from_entity, row["currency"])] = moves.get((from_entity, row["currency"]), m.ZERO) - delta
                    moves[(to_entity, row["currency"])] = moves.get((to_entity, row["currency"]), m.ZERO) + delta
        self.accounts.credit(conn, "pending", moves, ref=("TRANSFER", transfer_id), recorded_at=recorded_at)
        return taken

    def takeover_entry(self, conn, entry_id: str, transfer, recorded_at: dt.datetime) -> None:
        """过户生效后才完成结算的历史老订单：它新入账的在途分录同样由新商家承接。"""
        row = conn.execute(
            f"SELECT {_PENDING_ENTRY_COLUMNS} FROM ledger_entries WHERE entry_id=? AND funds_stage = 'PENDING'",
            (entry_id,),
        ).fetchone()
        if row is None:
            return
        self.takeover_rows(conn, [row], transfer["transfer_id"], transfer["new_merchant_id"],
                           tu.unkey(transfer["effective_from"]), recorded_at)

    # -------------------- 归属判定 --------------------
    def merchant_of(self, conn, order: sqlite3.Row, at: dt.datetime) -> str:
        """订单在 at 时点核算上的归属商家：承债过户已生效且订单早于过户生效时点 → 接手商家；否则是下单时的商家。

        月度阶梯清算与年度重算共用这一口径，两边才不会对同一批订单各认一个商家、来回翻转。
        """
        transfer = self.assuming_transfer(conn, order["store_id"], at)
        if transfer is None or order["ordered_at"] >= transfer["effective_from"]:
            return order["merchant_id"]
        return transfer["new_merchant_id"]

    def assuming_transfer(self, conn, store_id: str, at: dt.datetime):
        """门店在 at 时点已生效、且采用承债模式的过户；没有则 None。"""
        return conn.execute(
            "SELECT * FROM store_transfers WHERE store_id=? AND transfer_mode=? AND effective_from<=?"
            " ORDER BY effective_from DESC, recorded_at DESC LIMIT 1",
            (store_id, MODE_ASSUME_LIABILITIES, tu.key(at)),
        ).fetchone()

    def liable_party(self, conn, order: sqlite3.Row, at: dt.datetime) -> tuple[str, str | None]:
        """订单在 at 时点的责任方（商家, 代理）：承债过户生效后，老订单的售后退款 / 争议扣罚由新商家及其上级代理承担。"""
        transfer = self.assuming_transfer(conn, order["store_id"], at)
        if transfer is None or order["ordered_at"] >= transfer["effective_from"]:
            return order["merchant_id"], order["agent_id"]
        return transfer["new_merchant_id"], self.agent_of(conn, transfer["new_merchant_id"], at, order["agent_id"])


def owners_after_takeover(merchant_id: str | None, agent_id: str | None,
                          takeover: sqlite3.Row | None) -> tuple[str | None, str | None]:
    """分录承接后的归属 (商家, 代理)：有承接记录归接手方（接手方解析不到代理时仍归原代理），否则是分录原值。

    释放入账与关账校验共用这一条规则——承债过户只搬资金池、不改写分录，两边必须按同一口径认人。
    """
    if takeover is None:
        return merchant_id, agent_id
    return takeover["to_merchant_id"], takeover["to_agent_id"] or agent_id
