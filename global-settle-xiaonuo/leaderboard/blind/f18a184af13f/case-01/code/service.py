# -*- coding: utf-8 -*-
"""业务服务门面：把各领域模块组装成契约要求的一组业务方法。

分层约定：

* ``app.py``  只做 HTTP 协议适配（路由、请求头、状态码）；
* ``service.py`` 负责事务边界与用例编排（写操作全部单事务，异常整体回滚）；
* ``orgs / rules / pricing / orders / ledger`` 负责各自领域逻辑。

写接口全部包在 ``BEGIN IMMEDIATE`` 事务里：并发场景下写写互斥，
且中途故障注入时整笔业务（订单状态 + 分录 + 资金池）一起回滚，
不会出现"订单已完单但钱没入账"的半截状态。
"""
from __future__ import annotations

import json
import sqlite3

import db as dbmod
import audit
import brackets
import campaigns
import charges
import contracts
import disputes
import fx
import ledger
import orgs
import orders
import periods
import rebates
import refunds
import reports
import rules
import schema
import timeutil
import transfers
import withdrawals
from money import ZERO, fmt, to_decimal

FUNDS_PENDING = "PENDING"
FUNDS_RELEASED = "RELEASED"
FUNDS_NOT_SETTLED = "NOT_SETTLED"


class SettlementService:
    """契约接口的业务实现集合。"""

    def __init__(self, db_manager) -> None:
        self.db = db_manager
        self.init_schema()

    # ------------------------------------------------------------ 基础设施 --
    def init_schema(self) -> None:
        """启动时执行幂等的在线迁移（绝不删表清空既有数据）。"""
        with self.db.transaction() as conn:
            schema.migrate(conn)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    def _read(self, fn):
        conn = self.db.connect()
        try:
            return fn(conn)
        finally:
            conn.close()

    def _write(self, fn):
        with self.db.transaction() as conn:
            return fn(conn)

    # ------------------------------------------------------- #01 ~ #06 ------
    def upsert_org(self, payload: dict):
        return self._write(lambda conn: orgs.upsert_org(conn, payload))

    def get_org_tree(self, org_id: str, query: dict):
        return self._read(lambda conn: orgs.org_tree(conn, org_id, query))

    def update_store_status(self, store_id: str, payload: dict):
        return self._write(lambda conn: orgs.update_store_status(conn, store_id, payload))

    def upsert_rider(self, payload: dict):
        return self._write(lambda conn: orgs.upsert_rider(conn, payload))

    def publish_rule(self, payload: dict):
        return self._write(lambda conn: rules.publish_rule(conn, payload))

    def get_active_rule(self, query: dict):
        return self._read(lambda conn: rules.get_active_rule(conn, query))

    # ------------------------------------------------------- #07 ~ #10 ------
    def create_order(self, payload: dict):
        return self._write(lambda conn: orders.create_order(conn, payload))

    def complete_order(self, order_id: str, payload: dict):
        return self._write(lambda conn: orders.complete_order(conn, order_id, payload))

    def cancel_order(self, order_id: str, payload: dict):
        return self._write(lambda conn: orders.cancel_order(conn, order_id, payload))

    def release_settlements(self, payload: dict):
        return self._write(lambda conn: ledger.release_settlements(conn, payload))

    # ------------------------------------------------------- #11 ~ #12 ------
    def get_account_balance(self, entity_id: str, query: dict):
        return self._read(lambda conn: self._account_balance(conn, entity_id, query))

    def explain_order(self, order_id: str, query: dict):
        return self._read(lambda conn: self._explain_order(conn, order_id, query))

    # ------------------------------------------- #13 ~ #15 营销活动与券 ------
    def upsert_campaign(self, payload: dict):
        return self._write(lambda conn: campaigns.upsert_campaign(conn, payload))

    def get_campaign(self, campaign_id: str, query: dict):
        return self._read(lambda conn: campaigns.get_campaign(conn, campaign_id, query))

    def bind_coupon(self, payload: dict):
        return self._write(lambda conn: campaigns.bind_coupon(conn, payload))

    # ------------------------------------------------------- #16 协议覆盖 ---
    def upsert_contract(self, payload: dict):
        return self._write(lambda conn: contracts.upsert_contract(conn, payload))

    # ------------------------------------------- #17 ~ #19 退款与配送补贴 ----
    def create_refund(self, order_id: str, payload: dict):
        def run(conn):
            order = orders.order_detail(conn, order_id)
            if order is None or order["status"] != orders.STATUS_COMPLETED:
                # 乱序：先暂存，等完单落账后自动依序回冲
                orders.stage_refund_event(conn, order_id, payload)
                return 202, {
                    "ok": True,
                    "refund_id": str(payload.get("refund_id") or ""),
                    "order_id": order_id,
                    "duplicate": False,
                    "status": refunds.STATUS_PENDING_ORDER,
                }
            rule = orders.order_rule(conn, order)
            order_ctx = dict(order)
            order_ctx["_rule"] = rule
            return 200, refunds.apply_refund(conn, order_ctx, payload, int(rule["currency_decimals"]))

        return self._write(run)

    def list_order_refunds(self, order_id: str, query: dict):
        def run(conn):
            order = orders.order_detail(conn, order_id)
            if order is None:
                raise orders.OrderError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
            actor = str(query.get("__actor__") or orgs.HQ_ID)
            if not orgs.can_view_order(conn, actor, dict(order)):
                raise orgs.DomainError(403, "FORBIDDEN", f"无权查看订单 {order_id} 的退款记录")
            as_of = query.get("as_of")
            as_of_ts = timeutil.sort_key(as_of, "as_of") if as_of else None
            return 200, refunds.list_refunds(conn, order_id, as_of_ts)

        return self._read(run)

    def adjust_delivery(self, order_id: str, payload: dict):
        def run(conn):
            order = orders.order_detail(conn, order_id)
            if order is None:
                raise orders.OrderError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
            rule = orders.order_rule(conn, order)
            order_ctx = dict(order)
            order_ctx["_rule"] = rule
            return 200, refunds.adjust_delivery(conn, order_ctx, payload, int(rule["currency_decimals"]))

        return self._write(run)

    # ------------------------------------------- #20 ~ #22 争议与仲裁 --------
    def open_dispute(self, payload: dict):
        def run(conn):
            order = None
            order_id = payload.get("order_id")
            if order_id:
                order = orders.order_detail(conn, str(order_id))
            return disputes.open_dispute(conn, payload, order)

        return self._write(run)

    def resolve_dispute(self, dispute_id: str, payload: dict):
        def run(conn):
            row = conn.execute(
                "SELECT order_id FROM disputes WHERE dispute_id=?", (dispute_id,)
            ).fetchone()
            order = None
            if row is not None and row["order_id"]:
                order = orders.order_detail(conn, row["order_id"])
            return disputes.resolve_dispute(conn, dispute_id, payload, order)

        return self._write(run)

    def get_dispute(self, dispute_id: str, query: dict):
        def run(conn):
            row = conn.execute(
                "SELECT merchant_id FROM disputes WHERE dispute_id=?", (dispute_id,)
            ).fetchone()
            if row is None:
                raise disputes.DisputeError(404, "DISPUTE_NOT_FOUND", f"争议不存在: {dispute_id}")
            actor = str(query.get("__actor__") or orgs.HQ_ID)
            if actor != orgs.HQ_ID and not orgs.can_view_entity(conn, actor, row["merchant_id"]):
                raise orgs.DomainError(403, "FORBIDDEN", f"无权查看争议 {dispute_id}")
            return disputes.get_dispute(conn, dispute_id, query)

        return self._read(run)

    # ------------------------------------ #23 ~ #24 增值扣费与欠款追偿 -------
    def value_added_charge(self, payload: dict):
        def run(conn):
            currency = str(payload.get("currency") or "EUR").strip().upper()
            decimals = rules.decimals_for_currency(conn, currency)
            return charges.value_added_charge(conn, payload, decimals)

        return self._write(run)

    def debt_clawback(self, payload: dict):
        def run(conn):
            currency = str(payload.get("currency") or "EUR").strip().upper()
            decimals = rules.decimals_for_currency(conn, currency)
            return charges.clawback(conn, payload, decimals)

        return self._write(run)

    # ------------------------------------------------- #25 月度阶梯清算 -----
    def settle_brackets(self, payload: dict):
        return self._write(lambda conn: brackets.settle_brackets(conn, payload))

    # ---------------------------------- #29 ~ #30 汇率牌价与折后报价 -----
    def upsert_fx_rate(self, payload: dict):
        return self._write(lambda conn: fx.upsert_rate(conn, payload))

    def quote_fx(self, query: dict):
        return self._read(lambda conn: fx.quote_rate(conn, query))

    # --------------------------------------------------- #31 门店过户 ------
    def transfer_store(self, store_id: str, payload: dict):
        return self._write(lambda conn: transfers.transfer_store(conn, store_id, payload))

    # --------------------------------------- #32 ~ #34 提现与银行对账 -----
    def request_withdrawal(self, payload: dict):
        return self._write(lambda conn: withdrawals.request_withdrawal(conn, payload))

    def import_statements(self, payload: dict):
        return self._write(lambda conn: withdrawals.import_statements(conn, payload))

    def bank_return(self, payload: dict):
        return self._write(lambda conn: withdrawals.bank_return(conn, payload))

    # ------------------------------------------- #35 ~ #36 会计期间关账 ----
    def close_period(self, payload: dict):
        return self._write(lambda conn: periods.close_period(conn, payload))

    def period_status(self, query: dict):
        return self._read(lambda conn: periods.period_status(conn, query))

    # ------------------------------------------------- #37 年度返点重算 ---
    def recalculate_rebates(self, payload: dict):
        return self._write(lambda conn: rebates.recalculate(conn, payload))

    # ------------------------------------------------- #38 审计快照 -------
    def audit_snapshot(self, query: dict):
        return self._read(lambda conn: audit.snapshot(conn, query))

    # --------------------------------------------------- #26 ~ #28 报表 -----
    def org_ledger(self, org_id: str, query: dict):
        return self._read(lambda conn: reports.org_ledger(conn, org_id, query))

    def rider_statement(self, rider_id: str, query: dict):
        return self._read(lambda conn: reports.rider_statement(conn, rider_id, query))

    def merchant_invoice_preview(self, merchant_id: str, query: dict):
        return self._read(lambda conn: reports.merchant_invoice_preview(conn, merchant_id, query))

    # ------------------------------------------------------------ 内部实现 --
    def _account_balance(self, conn: sqlite3.Connection, entity_id: str, query: dict):
        actor = str(query.get("__actor__") or orgs.HQ_ID)
        if not orgs.can_view_entity(conn, actor, entity_id):
            raise orgs.DomainError(403, "FORBIDDEN", f"无权查看 {entity_id} 的账户")
        currency = str(query.get("currency") or "").strip().upper()
        if not currency:
            currency = self._default_currency(conn, entity_id)
        decimals = rules.decimals_for_currency(conn, currency)
        as_of = query.get("as_of")
        as_of_ts = timeutil.sort_key(as_of, "as_of") if as_of else None
        balances = ledger.account_balance(conn, entity_id, currency, decimals, as_of_ts)
        return 200, {
            "ok": True,
            "entity_id": entity_id,
            "currency": currency,
            "as_of": timeutil.display(as_of),
            **balances,
        }

    def _default_currency(self, conn: sqlite3.Connection, entity_id: str) -> str:
        node = orgs.current_node(conn, entity_id)
        country = node.get("country") if node else None
        if country:
            rule = rules.active_rule(conn, country)
            if rule:
                return rule["settlement_currency"]
        return "EUR"

    def _explain_order(self, conn: sqlite3.Connection, order_id: str, query: dict):
        actor = str(query.get("__actor__") or orgs.HQ_ID)
        order = orders.order_detail(conn, order_id)
        if order is None:
            raise orders.OrderError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
        order_dict = dict(order)
        if not orgs.can_view_order(conn, actor, order_dict):
            raise orgs.DomainError(403, "FORBIDDEN", f"无权查看订单 {order_id}")

        as_of = query.get("as_of")
        as_of_ts = timeutil.sort_key(as_of, "as_of") if as_of else None
        currency = order["settlement_currency"]
        decimals = rules.decimals_for_currency(conn, currency)

        rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE order_id=? ORDER BY seq", (order_id,)
        ).fetchall()
        entries = []
        totals = {
            "customer_paid": ZERO,
            "merchant_net": ZERO,
            "platform_net": ZERO,
            "agent_net": ZERO,
            "rider_net": ZERO,
            "tax_amount": ZERO,
        }
        funds_stage = FUNDS_NOT_SETTLED
        tax_breakdown: dict = {}
        for row in rows:
            if as_of_ts is not None and row["occurred_ts"] > as_of_ts:
                continue
            entries.append(_entry_payload(row))
            totals["customer_paid"] += to_decimal(row["customer_cash_delta"])
            totals["merchant_net"] += to_decimal(row["merchant_delta"])
            totals["platform_net"] += to_decimal(row["platform_delta"])
            totals["agent_net"] += to_decimal(row["agent_delta"])
            totals["rider_net"] += to_decimal(row["rider_delta"])
            totals["tax_amount"] += to_decimal(row["tax_delta"])
            funds_stage = FUNDS_RELEASED if row["stage"] == ledger.STAGE_RELEASED else FUNDS_PENDING
            if not tax_breakdown:
                tax_breakdown = json.loads(row["tax_breakdown"] or "{}")

        current_merchant, current_agent = orgs.store_chain(conn, order["store_id"])
        fx_rate = order["fx_rate"]
        fx_used = fmt(to_decimal(fx_rate, "fx_rate"), 4) if fx_rate else "1.0000"

        return 200, {
            "ok": True,
            "order_id": order_id,
            "status": order["status"],
            "funds_stage": funds_stage,
            "as_of": timeutil.display(as_of),
            "settlement_currency": currency,
            "fx_rate_used": fx_used,
            "rule_id_used": order["rule_id"],
            "attribution": {
                "store_id": order["store_id"],
                "merchant_id_at_occurrence": order["merchant_id"],
                "agent_id_at_occurrence": order["agent_id"],
                "current_merchant_id": current_merchant,
                "current_agent_id": current_agent,
            },
            "tax_breakdown": {key: fmt(to_decimal(value, "tax"), decimals) for key, value in tax_breakdown.items()},
            "net_splits": {key: fmt(value, decimals) for key, value in totals.items()},
            "ledger_entries": entries,
        }


def _entry_payload(row) -> dict:
    """账本分录对外投影（严格对齐契约字段）。"""
    return {
        "entry_id": row["entry_id"],
        "order_id": row["order_id"],
        "entry_type": row["entry_type"],
        "period": row["period"],
        "currency": row["currency"],
        "merchant_id": row["merchant_id"],
        "agent_id": row["agent_id"],
        "rider_id": row["rider_id"],
        "merchant_delta": row["merchant_delta"],
        "platform_delta": row["platform_delta"],
        "agent_delta": row["agent_delta"],
        "rider_delta": row["rider_delta"],
        "tax_delta": row["tax_delta"],
        "customer_cash_delta": row["customer_cash_delta"],
        "occurred_at": row["occurred_at"],
        "recorded_at": row["recorded_at"],
        "explanation": row["explanation"],
    }
