# -*- coding: utf-8 -*-
"""业务服务门面：HTTP 层只做路由，业务模块由这里装配。"""
from __future__ import annotations

from accounts import AccountService
from audit import AuditService
from campaigns import CampaignService
from contracts import ContractService
from db import DatabaseManager
from orgs import OrgService
from orders import OrderService
from periods import PeriodService
from refunds import RefundService
from reports import ReportService
from treasury import TreasuryService
from transfers import TransferService
from fx import FXService
from risk import RiskService
from rules import RuleService
from schema import init_schema


class SettlementApplication:
    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.orgs = OrgService(db_manager)
        self.rules = RuleService(db_manager)
        self.accounts = AccountService(db_manager)
        self.fx = FXService(db_manager)
        self.treasury = TreasuryService(db_manager, self.accounts, self.orgs, self.fx)
        self.transfers = TransferService(db_manager, self.accounts, self.orgs)
        self.campaigns = CampaignService(db_manager)
        self.contracts = ContractService(db_manager)
        self.refunds = RefundService(db_manager, self.accounts, self.orgs)
        self.orders = OrderService(db_manager, self.orgs, self.accounts, self.rules,
                                   self.campaigns, self.contracts, self.refunds, self.fx)
        self.risk = RiskService(db_manager, self.accounts, self.orgs)
        self.periods = PeriodService(db_manager, self.accounts, self.rules, self.contracts)
        self.reports = ReportService(db_manager, self.orgs, self.accounts)
        self.audit = AuditService(db_manager, self.accounts)
        self.init_schema()

    def init_schema(self) -> None:
        """建表 + 后续轮次幂等在线迁移统一入口。"""
        init_schema(self.db)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    # ------------------------- Round 1 -------------------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        return self.orgs.upsert_org(payload)

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.orgs.get_org_tree(org_id, query)

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return self.orgs.update_store_status(store_id, payload)

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        return self.orgs.upsert_rider(payload)

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        return self.rules.publish_rule(payload)

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.rules.get_active_rule(query)

    def create_order(self, payload: dict) -> tuple[int, dict]:
        return self.orders.create_order(payload)

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.orders.complete_order(order_id, payload)

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.orders.cancel_order(order_id, payload)

    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        return self.accounts.release_settlements(payload)

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.accounts.get_account_balance(entity_id, query)

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.orders.explain_order(order_id, query)

    # ------------------------- Round 2 -------------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        return self.campaigns.upsert_campaign(payload)

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.campaigns.get_campaign(campaign_id, query)

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        return self.campaigns.bind_coupon(payload)

    def override_contract(self, payload: dict) -> tuple[int, dict]:
        return self.contracts.override(payload)

    def create_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.refunds.create_refund(order_id, payload)

    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.refunds.list_refunds(order_id, query)

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self.orders.adjust_delivery(order_id, payload)

    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        return self.risk.open_dispute(payload)

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        return self.risk.resolve_dispute(dispute_id, payload)

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.risk.get_dispute(dispute_id, query)

    def value_added_charge(self, payload: dict) -> tuple[int, dict]:
        return self.risk.value_added_charge(payload)

    def debt_clawback(self, payload: dict) -> tuple[int, dict]:
        return self.risk.clawback(payload)

    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        return self.periods.settle_brackets(payload)

    def org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.reports.org_ledger(org_id, query)

    def rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.reports.rider_statement(rider_id, query)

    def merchant_invoice(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        return self.reports.merchant_invoice(merchant_id, query)

    # ------------------------- Round 3 -------------------------
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        return self.fx.upsert(payload)

    def fx_quote(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.fx.quote(query)

    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        return self.transfers.transfer_store(store_id, payload)

    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        return self.treasury.request_withdrawal(payload)

    def bank_statements(self, payload: dict) -> tuple[int, dict]:
        return self.treasury.bank_statements(payload)

    def bank_return(self, payload: dict) -> tuple[int, dict]:
        return self.treasury.bank_return(payload)

    def close_period(self, payload: dict) -> tuple[int, dict]:
        return self.periods.close_period(payload)

    def period_status(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.periods.period_status(query)

    def rebates_recalculate(self, payload: dict) -> tuple[int, dict]:
        return self.periods.rebates_recalculate(payload)

    def audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict]:
        return self.audit.snapshot(query)
