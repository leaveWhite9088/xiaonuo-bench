# -*- coding: utf-8 -*-
"""提现、银行回单对账与退汇冲正（#32–#34）。

- 提现（withdrawals/request）：在写闸门内校验“该币种下无未清偿欠款”且“不超过可用余额”，否则 409；
  受理后原币本金从 settled 划入 pending_withdrawal。跨币种打款按不晚于申请日期的最新牌价扣点差折算。
- 对账（reconciliation/bank-statements）：银行实际划扣 = paid_amount + bank_fee，必须严格等于所核销提现单的
  payout_amount 之和。指定 withdrawal_ids 时逐单核验（单号尚未到达 → UNMATCHED 进乱序待补偿池）；
  未指定时在该主体同打款币种的全部在途提现单里按申请时间做确定性子集凑单。命中即把本金从
  pending_withdrawal 转入 withdrawn_total（RECONCILED）。atomic=true 时任一条非法整批 400 回滚。
- 退汇（reconciliation/bank-return）：无论提现单在途还是已核销，本金退回已结算资金池（先抵已有欠款），
  按原结算币种扣退汇手续费并写 BANK_RETURN_FEE 总账分录，不够扣的部分转入欠款池。
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from dataclasses import dataclass
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core import validate as v
from core.errors import ApiError, bad_request, conflict, not_found
from core.hashing import canonical_json, content_hash
from db import fault_checkpoint
from domain.parties import PLATFORM_ENTITY, TAX_ENTITY
from domain.splits import FiveWaySplit
from services.accounts import AccountService
from services.fx import FxService
from services.ledger import ENTRY_BANK_RETURN_FEE, POST_DIRECT, EntryDraft, LedgerService
from domain.org import TYPE_AGENT, TYPE_MERCHANT
from services.orgs import OrgService
from services.riders import RiderService
from services.rules import RuleService

STATUS_PENDING = "PENDING"          # 已受理，等待银行回单
STATUS_RECONCILED = "RECONCILED"    # 银行已打款并核对一致
STATUS_RETURNED = "RETURNED"        # 银行退汇，本金已退回

MATCHED = "MATCHED"
MISMATCH = "MISMATCH"              # 提现单都在但金额 / 币种 / 主体对不上，或已有单据不在在途状态
UNMATCHED = "UNMATCHED"            # 提现单尚未到达或凑不出等额子集，进乱序待补偿池

_MAX_AUTO_MATCH_CANDIDATES = 22    # 自动凑单的候选上限（按申请时间取最早的在途提现单）
_MAX_SEARCH_STEPS = 400_000        # 子集搜索的步数上限，防止病态输入拖垮事务


@dataclass(frozen=True)
class StatementInput:
    bank_txn_id: str
    entity_id: str
    currency: str
    paid_amount: Decimal
    bank_fee: Decimal
    paid_at: dt.datetime
    withdrawal_ids: tuple[str, ...] | None      # None 表示未指定 → 自动凑单


def date_of(moment: dt.datetime) -> str:
    return f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}"


def parse_statement(item: object, index: int) -> StatementInput:
    prefix = f"statements[{index}]"
    if not isinstance(item, dict):
        raise bad_request("INVALID_STATEMENT", f"{prefix} 必须是 JSON 对象")
    raw_ids = item.get("withdrawal_ids")
    withdrawal_ids: tuple[str, ...] | None
    if raw_ids is None:
        withdrawal_ids = None
    else:
        if not isinstance(raw_ids, list) or not all(isinstance(one, str) and one.strip() for one in raw_ids):
            raise bad_request("INVALID_STATEMENT", f"{prefix}.withdrawal_ids 必须是字符串数组或 null")
        withdrawal_ids = tuple(dict.fromkeys(raw_ids))
    paid_at = item.get("paid_at")
    return StatementInput(
        bank_txn_id=v.require_str(item, "bank_txn_id", max_len=64),
        entity_id=v.require_str(item, "entity_id"),
        currency=v.optional_code(item, "currency"),
        paid_amount=m.parse_amount(item.get("paid_amount"), f"{prefix}.paid_amount"),
        bank_fee=m.parse_amount(item.get("bank_fee", "0"), f"{prefix}.bank_fee"),
        paid_at=v.require_time(item, "paid_at") if paid_at is not None else dt.datetime(1970, 1, 1, tzinfo=tu.UTC),
        withdrawal_ids=withdrawal_ids,
    )


def statement_hash(statement: StatementInput) -> str:
    return content_hash({
        "entity_id": statement.entity_id, "currency": statement.currency,
        "paid_amount": format(statement.paid_amount.normalize(), "f"),
        "bank_fee": format(statement.bank_fee.normalize(), "f"),
        "paid_at": tu.key(statement.paid_at),
        "withdrawal_ids": None if statement.withdrawal_ids is None else list(statement.withdrawal_ids),
    })


def subset_sum(amounts: list[Decimal], target: Decimal) -> list[int] | None:
    """按给定顺序做确定性子集搜索：返回使子集和恰为 target 的“下标序列字典序最小”的一组；没有则 None。"""
    units = [int(amount.scaleb(6)) for amount in amounts]
    goal = int(target.scaleb(6))
    if goal < 0 or any(unit < 0 for unit in units):
        return None
    suffix = [0] * (len(units) + 1)                     # 后缀和：剩余元素全选也凑不够时直接剪枝
    for index in range(len(units) - 1, -1, -1):
        suffix[index] = suffix[index + 1] + units[index]
    chosen: list[int] = []
    steps = 0

    def search(index: int, remaining: int) -> bool:
        nonlocal steps
        steps += 1
        if remaining == 0:
            return True
        if index >= len(units) or remaining < 0 or suffix[index] < remaining or steps > _MAX_SEARCH_STEPS:
            return False
        if units[index] <= remaining:                   # 优先取更早申请的提现单
            chosen.append(index)
            if search(index + 1, remaining - units[index]):
                return True
            chosen.pop()
        return search(index + 1, remaining)

    return list(chosen) if search(0, goal) else None


class WithdrawalService:
    def __init__(
        self, accounts: AccountService, ledger: LedgerService, fx: FxService, rules: RuleService, orgs: OrgService,
        riders: RiderService, reconciliation: "ReconciliationService",
    ) -> None:
        self.accounts = accounts
        self.ledger = ledger
        self.fx = fx
        self.rules = rules
        self.orgs = orgs
        self.riders = riders
        self.reconciliation = reconciliation

    # -------------------- #32 发起账户资金提现申请 --------------------
    def request(self, conn: sqlite3.Connection, payload: dict) -> dict:
        withdrawal_id = v.require_str(payload, "withdrawal_id")
        entity_id = v.require_str(payload, "entity_id")
        currency = v.optional_code(payload, "currency")
        payout_currency = v.optional_code(payload, "payout_currency", required=False) or currency
        amount = m.parse_amount(payload.get("amount"), "amount")
        if amount <= 0:
            raise bad_request("INVALID_AMOUNT", "提现金额必须大于 0")
        requested_at = v.require_time(payload, "requested_at")
        recorded_at = v.optional_time(payload, "recorded_at") or requested_at
        chash = content_hash({
            "entity_id": entity_id, "currency": currency, "payout_currency": payout_currency,
            "amount": format(amount.normalize(), "f"), "requested_at": tu.key(requested_at),
        })

        existing = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (withdrawal_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("WITHDRAWAL_CONFLICT", f"提现单 {withdrawal_id} 已存在且内容不同")
            return self.response(existing, duplicate=True)

        amount = m.quantize(amount, self.rules.decimals_for(conn, currency))
        balance = self.accounts.current(conn, entity_id, currency)
        if balance.debt > 0:
            raise ApiError(409, "DEBT_OUTSTANDING", f"{entity_id} 在 {currency} 下尚有未清偿欠款 {m.fmt_money(balance.debt, 2)}")
        if amount > balance.available:
            raise ApiError(409, "INSUFFICIENT_AVAILABLE",
                           f"申请提现 {m.fmt_money(amount, self.rules.decimals_for(conn, currency))} 超过可用余额"
                           f" {m.fmt_money(balance.available, self.rules.decimals_for(conn, currency))}")

        fx_rate, payout_amount = m.ONE, amount
        if payout_currency != currency:
            fx_rate = self.fx.payout_rate(conn, currency, payout_currency, date_of(requested_at), as_of=recorded_at)
            if fx_rate is None:
                raise ApiError(400, "FX_RATE_NOT_FOUND", f"{currency} → {payout_currency} 在 {date_of(requested_at)} 没有可用牌价")
            payout_amount = m.quantize(amount * fx_rate, self.rules.decimals_for(conn, payout_currency))

        # 原币本金从已入账资金划入提现中；这一步与上面的校验同在写闸门内，并发提现不可能把可用余额扣穿
        self.accounts.record(conn, entity_id, currency, {"settled": -amount, "pending_withdrawal": amount},
                             ref=("WITHDRAWAL", withdrawal_id), recorded_at=recorded_at)
        conn.execute(
            "INSERT INTO withdrawals(withdrawal_id, entity_id, country, amount, currency, payout_currency,"
            " payout_amount, fx_rate, status, requested_at, recorded_at, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (withdrawal_id, entity_id, self.entity_country(conn, entity_id, currency), str(amount), currency,
             payout_currency, str(payout_amount), str(fx_rate), STATUS_PENDING, tu.key(requested_at),
             tu.key(recorded_at), chash),
        )
        fault_checkpoint("WITHDRAWAL_REQUESTED")
        # 新提现单到达：看看乱序待补偿池里有没有现在能配平的银行水单
        self.reconciliation.retry_unmatched(conn, entity_id, payout_currency, recorded_at)
        return self.response(conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (withdrawal_id,)).fetchone(),
                             duplicate=False)

    def response(self, row: sqlite3.Row, *, duplicate: bool) -> dict:
        return {
            "ok": True, "withdrawal_id": row["withdrawal_id"], "duplicate": duplicate, "status": row["status"],
            "amount": row["amount"], "currency": row["currency"], "payout_currency": row["payout_currency"],
            "payout_amount": row["payout_amount"],
        }

    def entity_country(self, conn, entity_id: str, currency: str) -> str:
        """主体所属国家：组织节点 / 骑手档案上带的 country；都没有时取以该币种结算的国家规则。"""
        node = self.orgs.current(conn, entity_id)
        if node is not None and node.country:
            return node.country
        rider = self.riders.current(conn, entity_id)
        if rider is not None and rider.country:
            return rider.country
        row = conn.execute("SELECT country FROM rules WHERE settlement_currency=? ORDER BY seq DESC LIMIT 1",
                           (currency,)).fetchone()
        return row["country"] if row is not None else ""


class ReconciliationService:
    def __init__(
        self, accounts: AccountService, ledger: LedgerService, orgs: OrgService, riders: RiderService, rules: RuleService,
    ) -> None:
        self.accounts = accounts
        self.ledger = ledger
        self.orgs = orgs
        self.riders = riders
        self.rules = rules

    # -------------------- #33 批量导入银行回单核销对账 --------------------
    def statements(self, conn: sqlite3.Connection, payload: dict) -> dict:
        batch_id = v.require_str(payload, "batch_id")
        atomic = payload.get("atomic", True)
        if not isinstance(atomic, bool):
            raise bad_request("INVALID_REQUEST", "atomic 必须是布尔值")
        recorded_at = v.require_time(payload, "recorded_at")
        items = v.optional_list(payload, "statements")

        parsed: dict[int, StatementInput] = {}
        invalid: dict[int, str] = {}
        for index, item in enumerate(items):
            try:
                parsed[index] = parse_statement(item, index)
            except ApiError as exc:
                invalid[index] = exc.detail or exc.code
        if atomic and invalid:
            first = min(invalid)
            raise bad_request("INVALID_STATEMENT", f"statements[{first}]: {invalid[first]}")

        results = []
        created_any = False
        for index in range(len(items)):
            if index in invalid:                        # 非原子模式：非法明细逐条跳过并如实报告，不影响其它水单
                bank_txn_id = items[index].get("bank_txn_id") if isinstance(items[index], dict) else None
                results.append({"bank_txn_id": bank_txn_id, "status": UNMATCHED, "matched_withdrawal_ids": [],
                                "error": invalid[index]})
                continue
            result, created = self.apply(conn, parsed[index], batch_id, recorded_at)
            created_any = created_any or created
            results.append(result)
        if parsed:
            fault_checkpoint("BANK_STATEMENTS_POSTED")
        return {"ok": True, "batch_id": batch_id, "results": results, "duplicate": not created_any}

    def apply(self, conn, statement: StatementInput, batch_id: str, recorded_at: dt.datetime) -> tuple[dict, bool]:
        """处理一条水单：同一 bank_txn_id 只处理一次（内容不同则 409）。返回 (结果, 是否本次新入账)。"""
        chash = statement_hash(statement)
        existing = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id=?", (statement.bank_txn_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("BANK_TXN_CONFLICT", f"银行流水号 {statement.bank_txn_id} 已存在且内容不同")
            return self.result(existing), False

        status, matched = self.match(conn, statement, recorded_at)
        conn.execute(
            "INSERT INTO bank_statements(bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee, paid_at,"
            " withdrawal_ids, status, matched_withdrawal_ids, matched_at, recorded_at, content_hash)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (statement.bank_txn_id, batch_id, statement.entity_id, statement.currency, str(statement.paid_amount),
             str(statement.bank_fee), tu.key(statement.paid_at),
             None if statement.withdrawal_ids is None else canonical_json(list(statement.withdrawal_ids)),
             status, canonical_json(matched) if status == MATCHED else None,
             tu.key(recorded_at) if status == MATCHED else None, tu.key(recorded_at), chash),
        )
        return {"bank_txn_id": statement.bank_txn_id, "status": status, "matched_withdrawal_ids": matched}, True

    def match(self, conn, statement: StatementInput, recorded_at: dt.datetime) -> tuple[str, list[str]]:
        """核销尝试：返回 (状态, 核销掉的提现单号)。只有 MATCHED 会改变提现单与资金池。"""
        target = statement.paid_amount + statement.bank_fee
        if statement.withdrawal_ids is not None:
            withdrawals = [conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (one,)).fetchone()
                           for one in statement.withdrawal_ids]
            if any(row is None for row in withdrawals):          # 单号尚未到达：暂存等它到了再对
                return UNMATCHED, []
        else:
            candidates = conn.execute(
                "SELECT * FROM withdrawals WHERE entity_id=? AND payout_currency=? AND status=?"
                " ORDER BY requested_at, withdrawal_id LIMIT ?",
                (statement.entity_id, statement.currency, STATUS_PENDING, _MAX_AUTO_MATCH_CANDIDATES),
            ).fetchall()
            picked = subset_sum([Decimal(row["payout_amount"]) for row in candidates], target)
            if picked is None:
                return UNMATCHED, []
            withdrawals = [candidates[index] for index in picked]

        same_scope = all(row["entity_id"] == statement.entity_id and row["payout_currency"] == statement.currency
                         and row["status"] == STATUS_PENDING for row in withdrawals)
        total = sum((Decimal(row["payout_amount"]) for row in withdrawals), Decimal(0))
        if not withdrawals or not same_scope or total != target:
            return MISMATCH, []

        # 核销：原币本金从“提现中”转入“已提现”
        for row in withdrawals:
            self.accounts.record(conn, row["entity_id"], row["currency"],
                                 {"pending_withdrawal": -Decimal(row["amount"]), "withdrawn_total": Decimal(row["amount"])},
                                 ref=("BANK_STATEMENT", statement.bank_txn_id), recorded_at=recorded_at)
            conn.execute("UPDATE withdrawals SET status=?, reconciled_at=? WHERE withdrawal_id=?",
                         (STATUS_RECONCILED, tu.key(recorded_at), row["withdrawal_id"]))
        return MATCHED, [row["withdrawal_id"] for row in withdrawals]

    def retry_unmatched(self, conn, entity_id: str, payout_currency: str, recorded_at: dt.datetime) -> int:
        """乱序补偿：某主体同打款币种的待补偿水单，在新的提现单到达后重新尝试对账。"""
        retried = 0
        rows = conn.execute(
            "SELECT * FROM bank_statements WHERE status=? AND entity_id=? AND currency=?", (UNMATCHED, entity_id, payout_currency)
        ).fetchall()
        for row in rows:
            statement = StatementInput(
                bank_txn_id=row["bank_txn_id"], entity_id=row["entity_id"], currency=row["currency"],
                paid_amount=Decimal(row["paid_amount"]), bank_fee=Decimal(row["bank_fee"]),
                paid_at=tu.unkey(row["paid_at"]),
                withdrawal_ids=None if row["withdrawal_ids"] is None else tuple(json.loads(row["withdrawal_ids"])),
            )
            status, matched = self.match(conn, statement, recorded_at)
            if status == MATCHED:
                conn.execute(
                    "UPDATE bank_statements SET status=?, matched_withdrawal_ids=?, matched_at=? WHERE bank_txn_id=?",
                    (MATCHED, canonical_json(matched), tu.key(recorded_at), row["bank_txn_id"]),
                )
                retried += 1
        return retried

    @staticmethod
    def result(row: sqlite3.Row) -> dict:
        matched = json.loads(row["matched_withdrawal_ids"]) if row["matched_withdrawal_ids"] else []
        return {"bank_txn_id": row["bank_txn_id"], "status": row["status"], "matched_withdrawal_ids": matched,
                "duplicate": True}

    # -------------------- #34 银行退汇冲正与退票费入账 --------------------
    def bank_return(self, conn: sqlite3.Connection, payload: dict) -> dict:
        return_id = v.require_str(payload, "return_id")
        withdrawal_id = v.require_str(payload, "withdrawal_id")
        return_fee = m.parse_amount(payload.get("return_fee"), "return_fee")
        reason = v.optional_str(payload, "reason", max_len=64)
        returned_at = v.require_time(payload, "returned_at")
        recorded_at = v.optional_time(payload, "recorded_at") or returned_at
        chash = content_hash(payload, exclude=("recorded_at",))

        existing = conn.execute("SELECT * FROM bank_returns WHERE return_id=?", (return_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("BANK_RETURN_CONFLICT", f"退汇单 {return_id} 已存在且内容不同")
            return {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id, "status": STATUS_RETURNED,
                    "return_fee": existing["return_fee"], "duplicate": True}
        withdrawal = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (withdrawal_id,)).fetchone()
        if withdrawal is None:
            raise not_found("WITHDRAWAL_NOT_FOUND", f"提现单 {withdrawal_id} 不存在")
        if withdrawal["status"] == STATUS_RETURNED:
            raise ApiError(409, "WITHDRAWAL_ALREADY_RETURNED", f"提现单 {withdrawal_id} 已退汇")

        entity_id, currency = withdrawal["entity_id"], withdrawal["currency"]
        amount = Decimal(withdrawal["amount"])
        decimals = self.rules.decimals_for(conn, currency)
        # 本金退回已结算资金池：在途单从“提现中”收回，已核销单冲减“已提现”
        if withdrawal["status"] == STATUS_PENDING:
            self.accounts.record(conn, entity_id, currency, {"pending_withdrawal": -amount, "settled": amount},
                                 ref=("BANK_RETURN", return_id), recorded_at=recorded_at)
        else:
            self.accounts.record(conn, entity_id, currency, {"withdrawn_total": -amount, "settled": amount},
                                 ref=("BANK_RETURN", return_id), recorded_at=recorded_at)
        # 本金退回后先抵已有欠款
        debt = self.accounts.current(conn, entity_id, currency).debt
        repaid = min(debt, amount)
        if repaid > 0:
            self.accounts.record(conn, entity_id, currency, {"debt": -repaid, "settled": -repaid},
                                 ref=("BANK_RETURN", return_id), recorded_at=recorded_at)

        # 退汇手续费：写 BANK_RETURN_FEE 总账分录并即时扣收，不够扣的部分转入欠款池
        role = self.role_of(conn, entity_id)
        entry_id = None
        if return_fee > 0:
            parties = {"merchant": m.ZERO, "platform": m.ZERO, "agent": m.ZERO, "rider": m.ZERO, "tax": m.ZERO}
            parties[role] = -return_fee
            entry_id = self.ledger.post(conn, EntryDraft(
                order_id=None, entry_type=ENTRY_BANK_RETURN_FEE, period=tu.period(returned_at),
                country=withdrawal["country"], currency=currency,
                merchant_id=entity_id if role == "merchant" else None,
                agent_id=entity_id if role == "agent" else None,
                rider_id=entity_id if role == "rider" else None,
                split=FiveWaySplit.balance(merchant=parties["merchant"], platform=parties["platform"],
                                           agent=parties["agent"], rider=parties["rider"], tax=parties["tax"],
                                           customer_paid=-return_fee),
                decimals=decimals, occurred_at=returned_at, recorded_at=recorded_at,
                explanation=f"Bank return fee {return_id} ({reason or ''})".rstrip("() "),
                due_at=None, ref=(ENTRY_BANK_RETURN_FEE, return_id),
            ), mode=POST_DIRECT)
        conn.execute("UPDATE withdrawals SET status=?, returned_at=?, return_id=? WHERE withdrawal_id=?",
                     (STATUS_RETURNED, tu.key(returned_at), return_id, withdrawal_id))
        conn.execute(
            "INSERT INTO bank_returns(return_id, withdrawal_id, return_fee, reason, returned_at, recorded_at, entry_id,"
            " content_hash) VALUES (?,?,?,?,?,?,?,?)",
            (return_id, withdrawal_id, m.fmt_money(return_fee, decimals), reason, tu.key(returned_at),
             tu.key(recorded_at), entry_id or "", chash),
        )
        fault_checkpoint("BANK_RETURN_POSTED")
        return {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id, "status": STATUS_RETURNED,
                "return_fee": m.fmt_money(return_fee, decimals), "duplicate": False}

    def role_of(self, conn, entity_id: str) -> str:
        """主体在五方分录里对应的角色列。"""
        if entity_id == PLATFORM_ENTITY:
            return "platform"
        if entity_id == TAX_ENTITY:
            return "tax"
        node = self.orgs.current(conn, entity_id)
        if node is not None and node.node_type == TYPE_MERCHANT:
            return "merchant"
        if node is not None and node.node_type == TYPE_AGENT:
            return "agent"
        if self.riders.current(conn, entity_id) is not None:
            return "rider"
        return "merchant"
