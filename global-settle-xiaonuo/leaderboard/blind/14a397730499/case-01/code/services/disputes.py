# -*- coding: utf-8 -*-
"""投诉争议仲裁闭环（#20–#22）：立案挂冻 → 仲裁结案 → 全部进总账。

- open：冻结涉案商家的对应金额。只增加 frozen、允许超过当前可用额度（超额挂冻），用来锁定后续入账；
  available = settled − frozen − debt 相应减少。
- resolve：
  - DISMISS：无责撤案，全额解冻，不产生分录；
  - MERCHANT_PENALTY：商家全责，商家 −penalty_total、平台 +penalty_total；
  - SPLIT_LIABILITY：商家承担 merchant_penalty_ratio，所属区域代理承担其余部分，合计转入平台。
  罚没一律写 DISPUTE_PENALTY 总账分录（五方和为 0）并即时生效，同时解除该争议单的全部冻结。
"""
from __future__ import annotations

import sqlite3
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core import validate as v
from core.errors import conflict, not_found
from core.hashing import content_hash
from db import fault_checkpoint
from domain.splits import FiveWaySplit
from services import access
from services.accounts import AccountService
from services.ledger import ENTRY_DISPUTE_PENALTY, POST_DIRECT, EntryDraft, LedgerService
from services.order_repo import load_order
from services.orgs import OrgService
from services.riders import RiderService
from services.rules import RuleService
from services.transfers import TransferService

STATUS_OPEN = "OPEN"
STATUS_RESOLVED = "RESOLVED"
VERDICT_DISMISS = "DISMISS"
VERDICT_MERCHANT_PENALTY = "MERCHANT_PENALTY"
VERDICT_SPLIT_LIABILITY = "SPLIT_LIABILITY"
VERDICTS = (VERDICT_DISMISS, VERDICT_MERCHANT_PENALTY, VERDICT_SPLIT_LIABILITY)

_SELECT_DISPUTE = "SELECT * FROM disputes WHERE dispute_id=?"


class DisputeService:
    def __init__(
        self, ledger: LedgerService, accounts: AccountService, orgs: OrgService, riders: RiderService,
        rules: RuleService, transfers: TransferService,
    ) -> None:
        self.ledger = ledger
        self.accounts = accounts
        self.orgs = orgs
        self.riders = riders
        self.rules = rules
        self.transfers = transfers

    # -------------------- #20 立案发起投诉争议冻结 --------------------
    def open(self, conn: sqlite3.Connection, payload: dict) -> dict:
        dispute_id = v.require_str(payload, "dispute_id")
        order_id = v.require_str(payload, "order_id")
        merchant_id = v.require_str(payload, "merchant_id")
        freeze_amount = m.parse_amount(payload.get("freeze_amount"), "freeze_amount")
        currency = v.optional_code(payload, "currency")
        reason = v.optional_str(payload, "reason", max_len=256)
        opened_at = v.require_time(payload, "opened_at")
        recorded_at = v.optional_time(payload, "recorded_at") or opened_at
        chash = content_hash(payload, exclude=("recorded_at",))

        existing = conn.execute(_SELECT_DISPUTE, (dispute_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("DISPUTE_CONFLICT", f"争议 {dispute_id} 已存在且内容不同")
            return self._open_body(dispute_id, existing["status"], existing["freeze_amount"], duplicate=True)
        order = load_order(conn, order_id)
        if order is None:
            raise not_found("ORDER_NOT_FOUND", f"订单 {order_id} 不存在")

        self.accounts.freeze(conn, merchant_id, currency, freeze_amount, ref=("DISPUTE", dispute_id), recorded_at=recorded_at)
        fault_checkpoint("DISPUTE_OPENED")
        conn.execute(
            "INSERT INTO disputes(dispute_id, order_id, merchant_id, agent_id, store_id, currency, freeze_amount, reason,"
            " status, opened_at, recorded_at, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (dispute_id, order_id, merchant_id, order["agent_id"], order["store_id"], currency, str(freeze_amount), reason,
             STATUS_OPEN, tu.key(opened_at), tu.key(recorded_at), chash),
        )
        return self._open_body(dispute_id, STATUS_OPEN, str(freeze_amount))

    # -------------------- #21 仲裁结案与责任扣罚 --------------------
    def resolve(self, conn: sqlite3.Connection, dispute_id: str, payload: dict) -> dict:
        event_id = v.require_str(payload, "event_id")
        verdict = v.require_enum(payload, "verdict", VERDICTS)
        penalty_total = m.parse_amount(payload.get("penalty_total", "0"), "penalty_total")
        ratio_raw = payload.get("merchant_penalty_ratio")
        merchant_ratio = m.ONE if ratio_raw is None else m.parse_rate(ratio_raw, "merchant_penalty_ratio")
        occurred_at = v.require_time(payload, "occurred_at")
        recorded_at = v.optional_time(payload, "recorded_at") or occurred_at

        dispute = conn.execute(_SELECT_DISPUTE, (dispute_id,)).fetchone()
        if dispute is None:
            raise not_found("DISPUTE_NOT_FOUND", f"争议 {dispute_id} 不存在")
        body = {"ok": True, "dispute_id": dispute_id, "status": STATUS_RESOLVED, "verdict": None}
        if dispute["status"] == STATUS_RESOLVED:
            if dispute["resolve_event_id"] != event_id:
                raise conflict("DISPUTE_ALREADY_RESOLVED", f"争议 {dispute_id} 已结案，不能重复仲裁")
            return {**body, "verdict": dispute["verdict"], "duplicate": True}

        currency = dispute["currency"]
        decimals = self.rules.decimals_for(conn, currency)
        # 责任方：承债过户生效后，历史老订单的争议罚没由新商家（及其上级代理）承担；冻结仍挂在立案时的商家上
        order = load_order(conn, dispute["order_id"])
        if order is not None:
            merchant_id, agent_id = self.transfers.liable_party(conn, order, occurred_at)
        else:
            merchant_id, agent_id = dispute["merchant_id"], dispute["agent_id"]
        # 先解除该争议单的全部冻结，再按裁决即时扣罚（原被冻结的资金重新可用，优先用于承担罚没）
        self.accounts.unfreeze(conn, dispute["merchant_id"], currency, Decimal(dispute["freeze_amount"]),
                               ref=("DISPUTE", dispute_id), recorded_at=recorded_at)
        fault_checkpoint("DISPUTE_RESOLVING")

        penalty_total = m.ZERO if verdict == VERDICT_DISMISS else penalty_total
        entry_id = None
        if penalty_total > 0:
            merchant_part = m.quantize(penalty_total * merchant_ratio, decimals) if verdict == VERDICT_SPLIT_LIABILITY else penalty_total
            agent_part = penalty_total - merchant_part
            entry_id = self.ledger.post(conn, EntryDraft(
                order_id=dispute["order_id"], entry_type=ENTRY_DISPUTE_PENALTY, period=tu.period(occurred_at),
                country=order["country"] if order is not None else "", currency=currency,
                merchant_id=merchant_id, agent_id=agent_id if agent_part > 0 else None, rider_id=None,
                split=FiveWaySplit.balance(merchant=-merchant_part, platform=penalty_total, agent=-agent_part,
                                           rider=m.ZERO, tax=m.ZERO, customer_paid=m.ZERO),
                decimals=decimals, occurred_at=occurred_at, recorded_at=recorded_at,
                explanation=f"Dispute {dispute_id} penalty ({verdict})", due_at=None,
                store_id=dispute["store_id"], ref=(ENTRY_DISPUTE_PENALTY, dispute_id),
            ), mode=POST_DIRECT)
        conn.execute(
            "UPDATE disputes SET status=?, verdict=?, penalty_total=?, merchant_penalty_ratio=?, resolve_event_id=?,"
            " resolved_at=?, entry_id=? WHERE dispute_id=?",
            (STATUS_RESOLVED, verdict, m.fmt_money(penalty_total, decimals),
             None if ratio_raw is None else str(merchant_ratio), event_id, tu.key(recorded_at), entry_id, dispute_id),
        )
        return {**body, "verdict": verdict}

    # -------------------- #22 查询争议详情 --------------------
    def get(self, conn: sqlite3.Connection, dispute_id: str, actor_id: str, as_of=None) -> dict:
        dispute = conn.execute(_SELECT_DISPUTE, (dispute_id,)).fetchone()
        if dispute is None:
            raise not_found("DISPUTE_NOT_FOUND", f"争议 {dispute_id} 不存在")
        access.ensure_dispute_visible(conn, self.orgs, self.riders, actor_id, dispute)
        decimals = self.rules.decimals_for(conn, dispute["currency"])
        if as_of is not None and dispute["recorded_at"] > tu.key(as_of):
            raise not_found("DISPUTE_NOT_FOUND", f"{tu.fmt(as_of)} 时点尚未知晓争议 {dispute_id}")
        resolved = dispute["resolved_at"] is not None and (as_of is None or dispute["resolved_at"] <= tu.key(as_of))
        return {
            "ok": True, "dispute_id": dispute_id, "order_id": dispute["order_id"], "merchant_id": dispute["merchant_id"],
            "currency": dispute["currency"], "as_of": None if as_of is None else tu.fmt(as_of),
            "status": STATUS_RESOLVED if resolved else STATUS_OPEN,
            "verdict": dispute["verdict"] if resolved else None,
            "frozen_amount": m.fmt_money(m.ZERO if resolved else Decimal(dispute["freeze_amount"]), decimals),
            "penalty_total": (dispute["penalty_total"] if resolved else m.fmt_money(m.ZERO, decimals)),
        }

    @staticmethod
    def _open_body(dispute_id: str, status: str, freeze_amount: str, *, duplicate: bool = False) -> dict:
        return {"ok": True, "dispute_id": dispute_id, "status": status, "frozen_amount": freeze_amount, "duplicate": duplicate}
