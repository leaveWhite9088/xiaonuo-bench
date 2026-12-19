# -*- coding: utf-8 -*-
"""服务门面：把 HTTP 层解析后的请求分派到各领域服务，并统一收口事务边界。

约定：**每个请求一个数据库事务**（BEGIN IMMEDIATE），任何中途异常都整体回滚，
配合 `db.py` 的 X-Fault-After-Writes / X-Fault-Inject 故障注入钩子实现原子性。
"""
from __future__ import annotations

import account_service
import audit
import brackets
import campaigns
import charges
import contracts
import db as db_module
import fx
import disputes
import order_service
import period_router
import permissions
import rebates
import refunds
import reports
import rules_engine
import transfers
import withdrawals
from schema import apply_schema


class SettlementApplication:
    def __init__(self, db_manager) -> None:
        self.db = db_manager
        self.init_schema()

    # ---------------- 基础设施 ----------------
    def init_schema(self) -> None:
        """幂等建表 + 在线增量补列；老库中的历史数据一律保留。"""
        with self.db.transaction() as conn:
            apply_schema(conn)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    def _actor(self) -> str:
        return db_module.get_actor_id()

    # ---------------- 组织与主数据 ----------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return permissions.upsert_node(conn, payload)

    def get_org_tree(self, org_id: str, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return permissions.org_tree_response(conn, org_id, self._actor(), query.get("as_of"))

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return permissions.update_store_status(conn, store_id, payload)

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return permissions.upsert_rider(conn, payload)

    # ---------------- 规则与协议 ----------------
    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return rules_engine.publish_rule(conn, payload)

    def get_active_rule(self, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return rules_engine.active_rule(conn, query)

    def upsert_contract(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return contracts.upsert_contract(conn, payload)

    # ---------------- 营销活动与券 ----------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return campaigns.upsert_campaign(conn, payload)

    def get_campaign(self, campaign_id: str, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return campaigns.get_campaign(conn, campaign_id, query)

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return campaigns.bind_coupon(conn, payload)

    # ---------------- 订单 ----------------
    def create_order(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return order_service.create_order(conn, payload)

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return order_service.complete_order(conn, order_id, payload)

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return order_service.cancel_order(conn, order_id, payload)

    def explain_order(self, order_id: str, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return order_service.explain_order(conn, order_id, self._actor(), query.get("as_of"))

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return order_service.adjust_delivery(conn, order_id, payload)

    # ---------------- 售后退款 ----------------
    def request_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return refunds.request_refund(conn, order_id, payload)

    def list_refunds(self, order_id: str, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return refunds.list_refunds(conn, order_id, query, self._actor())

    # ---------------- 争议仲裁 ----------------
    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return disputes.open_dispute(conn, payload)

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return disputes.resolve_dispute(conn, dispute_id, payload)

    def get_dispute(self, dispute_id: str, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return disputes.get_dispute(conn, dispute_id, query, self._actor())

    # ---------------- 增值服务与欠款 ----------------
    def value_added_charge(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return charges.value_added_charge(conn, payload)

    def debt_clawback(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return charges.debt_clawback(conn, payload)

    # ---------------- 阶梯清算 ----------------
    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return brackets.settle_brackets(conn, payload)

    # ---------------- 账户与结算 ----------------
    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return account_service.release_settlements(conn, payload)

    def get_account_balance(self, entity_id: str, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return account_service.get_balance(conn, entity_id, query, self._actor())

    # ---------------- 审计报表 ----------------
    def org_ledger(self, org_id: str, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return reports.org_ledger(conn, org_id, query, self._actor())

    def rider_statement(self, rider_id: str, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return reports.rider_statement(conn, rider_id, query, self._actor())

    def invoice_preview(self, merchant_id: str, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return reports.invoice_preview(conn, merchant_id, query, self._actor())

    # ---------------- 汇率与换汇 ----------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return fx.upsert_fx(conn, payload)

    def fx_quote(self, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return fx.fx_quote(conn, query)

    # ---------------- 门店并购过户 ----------------
    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return transfers.transfer_store(conn, store_id, payload)

    # ---------------- 提现与银行对账 ----------------
    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return withdrawals.request_withdrawal(conn, payload)

    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return withdrawals.import_bank_statements(conn, payload)

    def bank_return(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return withdrawals.bank_return(conn, payload)

    # ---------------- 会计期间与追溯重算 ----------------
    def close_period(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return period_router.close_period(conn, payload)

    def period_status(self, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return period_router.period_status(conn, query)

    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return rebates.recalculate(conn, payload)

    def audit_snapshot(self, query: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            return audit.snapshot(conn, query, self._actor())
