# -*- coding: utf-8 -*-
"""专属协议服务：商家 / 门店协议的发布与命中解析（优先级 门店协议 > 商家协议 > 国家通用规则）。

协议是双时间线的不可变版本：按订单下单业务时间找出生效中的协议；同一目标有多份时，后登记（recorded_at 更晚）的优先。
协议只覆盖阶梯费率与担保期，税率、结算币种等仍取国家通用规则。
"""
from __future__ import annotations

import datetime as dt
import json

from core import timeutil as tu
from core.errors import bad_request, conflict
from core.hashing import canonical_json, content_hash
from db import fault_checkpoint
from domain.contracts import Contract, parse_contract
from domain.org import TYPE_MERCHANT, TYPE_STORE
from domain.rules import CommissionTier, parse_commission_tiers


class ContractService:
    def __init__(self, orgs) -> None:
        self.orgs = orgs
        self._cache: dict[int, Contract] = {}

    def invalidate(self) -> None:
        self._cache.clear()

    # -------------------- #16 商家/门店专属协议覆盖 --------------------
    def upsert(self, conn, payload: dict) -> dict:
        contract = parse_contract(payload)
        node = self.orgs.current(conn, contract.target_id)
        expected = TYPE_STORE if contract.target_type == TYPE_STORE else TYPE_MERCHANT
        if node is not None and node.node_type != expected:
            raise bad_request("INVALID_REQUEST", f"目标 {contract.target_id} 是 {node.node_type}，与 target_type={contract.target_type} 不符")
        chash = content_hash(payload)
        existing = conn.execute(
            "SELECT content_hash FROM contracts WHERE contract_id=? AND recorded_at=?",
            (contract.contract_id, tu.key(contract.recorded_at)),
        ).fetchone()
        body = {"ok": True, "contract_id": contract.contract_id, "target_id": contract.target_id}
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("CONTRACT_VERSION_CONFLICT", f"协议 {contract.contract_id} 在同一登记时间已存在内容不同的版本")
            return {**body, "duplicate": True}
        conn.execute(
            "INSERT INTO contracts(contract_id, target_id, target_type, commission_tiers, settlement_delay_days,"
            " effective_from, effective_to, recorded_at, content_hash) VALUES (?,?,?,?,?,?,?,?,?)",
            (contract.contract_id, contract.target_id, contract.target_type, canonical_json(payload.get("commission_tiers")),
             contract.settlement_delay_days, tu.key(contract.effective_from),
             None if contract.effective_to is None else tu.key(contract.effective_to), tu.key(contract.recorded_at), chash),
        )
        fault_checkpoint("CONTRACT_REGISTERED")
        return {**body, "duplicate": False}

    # -------------------- 命中解析 --------------------
    def active_for(self, conn, target_id: str, at: dt.datetime, as_of: dt.datetime | None = None) -> Contract | None:
        """at 时点生效的协议；给出 as_of 时还要求在 as_of 时点已登记（期间清算 / 年度重算用）。"""
        at_key = tu.key(at)
        sql = (
            "SELECT seq, contract_id, target_id, target_type, commission_tiers, settlement_delay_days, effective_from,"
            " effective_to, recorded_at FROM contracts"
            " WHERE target_id=? AND effective_from<=? AND (effective_to IS NULL OR effective_to>?)"
        )
        args: list[str] = [target_id, at_key, at_key]
        if as_of is not None:
            sql += " AND recorded_at<=?"
            args.append(tu.key(as_of))
        row = conn.execute(sql + " ORDER BY recorded_at DESC, effective_from DESC, seq DESC LIMIT 1", args).fetchone()
        return self._from_row(row) if row is not None else None

    def resolve_for_order(self, conn, store_id: str, merchant_id: str, at: dt.datetime) -> Contract | None:
        store_contract = self.active_for(conn, store_id, at)
        return store_contract if store_contract is not None else self.active_for(conn, merchant_id, at)

    def resolve_for_order_as_of(self, conn, store_id: str, merchant_id: str, at: dt.datetime) -> Contract | None:
        """截至 at 已登记且生效的协议（门店协议优先于商家协议）。"""
        store_contract = self.active_for(conn, store_id, at, as_of=at)
        return store_contract if store_contract is not None else self.active_for(conn, merchant_id, at, as_of=at)

    def by_seq(self, conn, seq: int | None) -> Contract | None:
        if seq is None:
            return None
        cached = self._cache.get(seq)
        if cached is not None:
            return cached
        row = conn.execute(
            "SELECT seq, contract_id, target_id, target_type, commission_tiers, settlement_delay_days, effective_from,"
            " effective_to, recorded_at FROM contracts WHERE seq=?", (seq,)
        ).fetchone()
        if row is None:
            raise KeyError(f"contract seq {seq} not found")
        contract = self._from_row(row)
        self._cache[seq] = contract
        return contract

    def _from_row(self, row) -> Contract:
        return Contract(
            seq=row["seq"], contract_id=row["contract_id"], target_id=row["target_id"], target_type=row["target_type"],
            commission_tiers=tuple(parse_commission_tiers(json.loads(row["commission_tiers"]))),
            settlement_delay_days=row["settlement_delay_days"], effective_from=tu.unkey(row["effective_from"]),
            effective_to=None if row["effective_to"] is None else tu.unkey(row["effective_to"]),
            recorded_at=tu.unkey(row["recorded_at"]),
        )


def tiers_of(contract: Contract | None, fallback: tuple[CommissionTier, ...]) -> tuple[CommissionTier, ...]:
    return contract.commission_tiers if contract is not None else fallback
