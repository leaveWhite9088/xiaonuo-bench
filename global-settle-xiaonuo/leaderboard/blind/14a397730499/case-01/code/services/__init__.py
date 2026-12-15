# -*- coding: utf-8 -*-
"""应用服务编排根：无状态服务集合，所有方法以 conn 作为显式事务上下文逐层下传。"""
from __future__ import annotations

from services.accounts import AccountService
from services.audit import AuditService
from services.brackets import BracketService
from services.campaigns import CampaignService
from services.charges import ChargeService
from services.contracts import ContractService
from services.debt import DebtService
from services.disputes import DisputeService
from services.fx import FxService
from services.ledger import LedgerService
from services.orgs import OrgService
from services.orders import OrderService
from services.periods import PeriodService
from services.pricing import PricingService
from services.queries import QueryService
from services.rebates import RebateService
from services.refunds import RefundService
from services.releases import ReleaseService
from services.reports import ReportService
from services.riders import RiderService
from services.rules import RuleService
from services.settlements import SettlementService
from services.transfers import TransferService
from services.withdrawals import ReconciliationService, WithdrawalService


class Services:
    def __init__(self) -> None:
        self.orgs = OrgService()
        self.riders = RiderService()
        self.rules = RuleService()
        self.accounts = AccountService()
        self.periods = PeriodService()
        self.fx = FxService()
        self.ledger = LedgerService(self.accounts, self.periods)
        self.contracts = ContractService(self.orgs)
        self.pricing = PricingService(self.rules, self.contracts)
        self.campaigns = CampaignService(self.rules)
        self.transfers = TransferService(self.orgs, self.accounts)
        self.reconciliation = ReconciliationService(self.accounts, self.ledger, self.orgs, self.riders, self.rules)
        self.withdrawals = WithdrawalService(
            self.accounts, self.ledger, self.fx, self.rules, self.orgs, self.riders, self.reconciliation,
        )
        self.settlements = SettlementService(self.pricing, self.riders, self.ledger, self.transfers)
        self.refunds = RefundService(self.pricing, self.ledger, self.transfers)
        self.orders = OrderService(
            self.rules, self.orgs, self.settlements, self.campaigns, self.contracts, self.refunds, self.fx,
        )
        self.releases = ReleaseService(self.ledger)
        self.charges = ChargeService(self.ledger, self.rules, self.orgs)
        self.disputes = DisputeService(self.ledger, self.accounts, self.orgs, self.riders, self.rules, self.transfers)
        self.debt = DebtService(self.ledger, self.accounts, self.rules)
        self.brackets = BracketService(self.rules, self.contracts, self.ledger, self.transfers)
        self.rebates = RebateService(self.rules, self.contracts, self.ledger, self.periods, self.orgs, self.transfers)
        self.reports = ReportService(self.orgs, self.riders, self.rules, self.accounts, self.refunds)
        self.queries = QueryService(self.orgs, self.riders, self.rules, self.accounts, self.refunds)
        self.audit = AuditService(self.orgs, self.riders, self.rules, self.accounts, self.campaigns)

    def reset_caches(self) -> None:
        """/admin/reset 清库后调用：已发布的规则 / 协议是不可变版本，其解析缓存随之失效。"""
        self.rules.invalidate()
        self.contracts.invalidate()
