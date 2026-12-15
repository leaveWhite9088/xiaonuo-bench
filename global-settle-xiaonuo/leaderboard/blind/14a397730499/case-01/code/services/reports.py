# -*- coding: utf-8 -*-
"""多视角审计报表（#26–#28）：组织视角账本、骑手收入对账单、商家月度税务与发票预览。

三张报表都严格按 X-Actor-Id 做上下级隔离（HQ 全可见；其余只能看自己及下级），
并支持 as_of 按“知晓时间”还原：只统计 recorded_at <= as_of 的分录 / 结算 / 退款。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core.errors import bad_request, forbidden, not_found
from domain.org import TYPE_AGENT, TYPE_MERCHANT, TYPE_STORE
from domain.pricing import KIND_CANCEL, KIND_COMPLETE
from domain.refunds import STATUS_APPLIED
from services import access
from services.accounts import AccountService
from services.ledger import (
    ENTRY_ADJUSTMENT, ENTRY_DISPUTE_PENALTY, ENTRY_VALUE_ADDED_FEE,
)
from services.ledger_view import entry_json
from services.orgs import OrgService
from services.order_repo import load_order
from services.refunds import RefundService
from services.riders import RiderService
from services.rules import RuleService

ATTRIBUTION_MODES = ("OCCURRENCE", "CURRENT")
SUM_KEYS = ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta")
_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _period_clause(period: str | None, column: str = "period") -> tuple[list[str], list[str]]:
    """返回 (SQL 条件列表, 参数列表)；period 为空时不加条件。"""
    if period is None:
        return [], []
    if not _PERIOD_RE.match(period):
        raise bad_request("INVALID_REQUEST", "period 必须是 YYYY-MM")
    return [f"{column}=?"], [period]


def _as_of_clause(as_of: dt.datetime | None, column: str = "recorded_at") -> tuple[list[str], list[str]]:
    if as_of is None:
        return [], []
    return [f"{column}<=?"], [tu.key(as_of)]


def _where(conditions: list[str]) -> str:
    return (" WHERE " + " AND ".join(conditions)) if conditions else ""


class ReportService:
    def __init__(
        self, orgs: OrgService, riders: RiderService, rules: RuleService, accounts: AccountService, refunds: RefundService,
    ) -> None:
        self.orgs = orgs
        self.riders = riders
        self.rules = rules
        self.accounts = accounts
        self.refunds = refunds

    # -------------------- #26 组织视角账本汇总 --------------------
    def org_ledger(
        self, conn: sqlite3.Connection, org_id: str, actor_id: str, period: str | None = None,
        as_of: dt.datetime | None = None, attribution_mode: str = "OCCURRENCE",
    ) -> dict:
        if attribution_mode not in ATTRIBUTION_MODES:
            raise bad_request("INVALID_REQUEST", f"attribution_mode 必须是 {ATTRIBUTION_MODES} 之一")
        node = self.orgs.current(conn, org_id)
        if node is None:
            raise not_found("ORG_NOT_FOUND", f"组织节点 {org_id} 不存在")      # 不存在 404 先于越权 403
        access.ensure_node_visible(conn, self.orgs, actor_id, org_id)

        period_sql, args = _period_clause(period)
        as_of_sql, as_of_args = _as_of_clause(as_of)
        clauses = [*period_sql, *as_of_sql]
        args += as_of_args
        if not access.is_hq(conn, self.orgs, org_id):          # HQ 看全量
            if attribution_mode == "OCCURRENCE":
                # 按分录记下时的归属：门店看本店、商家看本商家、代理看本代理
                column = {TYPE_STORE: "store_id", TYPE_MERCHANT: "merchant_id", TYPE_AGENT: "agent_id"}[node.node_type]
                clauses.append(f"{column}=?")
                args.append(org_id)
            else:
                # 按当前归属：挂订单的分录跟着门店现归属走；不挂订单的分录（增值费、清算调整）按其商家 / 代理归属
                stores = self._subtree_stores(conn, org_id)
                scope = []
                if stores:
                    scope.append(f"store_id IN ({','.join('?' * len(stores))})")
                    args.extend(stores)
                if node.node_type == TYPE_MERCHANT:
                    scope.append("(store_id IS NULL AND merchant_id=?)")
                    args.append(org_id)
                if node.node_type == TYPE_AGENT:
                    scope.append("(store_id IS NULL AND agent_id=?)")
                    args.append(org_id)
                clauses.append("(" + " OR ".join(scope) + ")" if scope else "0=1")
        rows = conn.execute(
            "SELECT * FROM ledger_entries" + _where(clauses) + " ORDER BY seq", args
        ).fetchall()

        totals: dict[str, dict[str, Decimal]] = {}
        for row in rows:
            bucket = totals.setdefault(row["currency"], dict.fromkeys(SUM_KEYS, Decimal(0)))
            for key in SUM_KEYS:
                bucket[key] += Decimal(row[key])
        as_of_key = None if as_of is None else tu.key(as_of)
        return {
            "ok": True, "org_id": org_id, "node_type": node.node_type, "attribution_mode": attribution_mode,
            "period": period, "as_of": None if as_of is None else tu.fmt(as_of), "entry_count": len(rows),
            "totals_by_currency": {
                currency: {key: str(bucket[key]) for key in SUM_KEYS} for currency, bucket in totals.items()
            },
            "entries": [entry_json(row, as_of_key) for row in rows],
        }

    def _subtree_stores(self, conn: sqlite3.Connection, org_id: str) -> list[str]:
        tree = self.orgs.subtree(conn, org_id)
        stores = [org_id] if tree["node_type"] == TYPE_STORE else []
        stack = list(tree["children"])
        while stack:
            child = stack.pop()
            if child["node_type"] == TYPE_STORE:
                stores.append(child["node_id"])
            stack.extend(child["children"])
        return sorted(stores)

    # -------------------- #27 骑手收入对账单 --------------------
    def rider_statement(
        self, conn: sqlite3.Connection, rider_id: str, actor_id: str, currency: str | None = None,
        period: str | None = None, as_of: dt.datetime | None = None,
    ) -> dict:
        registered = self.riders.current(conn, rider_id) is not None
        has_entries = conn.execute(
            "SELECT 1 FROM ledger_entries WHERE rider_id=? LIMIT 1", (rider_id,)
        ).fetchone() is not None
        if not registered and not has_entries:
            raise not_found("RIDER_NOT_FOUND", f"骑手 {rider_id} 不存在")
        if not access.is_hq(conn, self.orgs, actor_id) and actor_id != rider_id:
            if not registered:
                raise forbidden(f"{actor_id} 无权查看 {rider_id}")
            access.ensure_entity_visible(conn, self.orgs, self.riders, actor_id, rider_id)

        currency = (currency or "").strip().upper() or None
        if currency is None:
            options = self.accounts.currencies_of(conn, rider_id)
            if len(options) != 1:
                raise bad_request("INVALID_REQUEST", "该骑手没有唯一的收入币种，必须显式指定 currency")
            currency = options[0]
        decimals = self.rules.decimals_for(conn, currency)

        entry_period_sql, entry_period_args = _period_clause(period)
        as_of_sql, as_of_args = _as_of_clause(as_of)
        total_earned = Decimal(0)
        for row in conn.execute(
            "SELECT rider_delta FROM ledger_entries"
            + _where(["rider_id=?", "currency=?", *entry_period_sql, *as_of_sql]) + " ORDER BY seq",
            [rider_id, currency, *entry_period_args, *as_of_args],
        ):
            total_earned += Decimal(row["rider_delta"])

        period_sql, period_args = _period_clause(period, "s.period")
        settlement_as_of_sql, _ = _as_of_clause(as_of, "s.recorded_at")
        counts = {}
        for kind in (KIND_COMPLETE, KIND_CANCEL):
            compensated = ["CAST(l.rider_delta AS REAL) > 0"] if kind == KIND_CANCEL else []
            counts[kind] = conn.execute(
                "SELECT COUNT(*) FROM settlements s JOIN ledger_entries l ON l.entry_id = s.entry_id"
                + _where(["s.rider_id=?", "s.currency=?", "s.kind=?", *period_sql, *settlement_as_of_sql, *compensated]),
                [rider_id, currency, kind, *period_args, *as_of_args],
            ).fetchone()[0]
        balances = (
            self.accounts.as_of(conn, rider_id, currency, as_of) if as_of is not None
            else self.accounts.current(conn, rider_id, currency)
        )
        return {
            "ok": True, "rider_id": rider_id, "currency": currency, "period": period,
            "as_of": None if as_of is None else tu.fmt(as_of),
            "pending_balance": m.fmt_money(balances.pending, decimals),
            "settled_balance": m.fmt_money(balances.settled, decimals),
            "total_earned": m.fmt_money(total_earned, decimals),
            "completed_orders_count": counts[KIND_COMPLETE],
            "cancelled_comp_count": counts[KIND_CANCEL],
        }

    # -------------------- #28 商家月度税务与发票预览单 --------------------
    def invoice_preview(
        self, conn: sqlite3.Connection, merchant_id: str, actor_id: str, period: str | None, currency: str | None = None,
        as_of: dt.datetime | None = None,
    ) -> dict:
        node = self.orgs.current(conn, merchant_id)
        if node is None or node.node_type != TYPE_MERCHANT:
            raise not_found("MERCHANT_NOT_FOUND", f"商家 {merchant_id} 不存在")
        access.ensure_node_visible(conn, self.orgs, actor_id, merchant_id)
        if period is None:
            raise bad_request("INVALID_REQUEST", "period 必填")
        if not currency:
            raise bad_request("INVALID_REQUEST", "currency 必填")
        decimals = self.rules.decimals_for(conn, currency)
        as_of_sql, as_of_args = _as_of_clause(as_of)

        gross = total_tax = Decimal(0)
        tax_by_category: dict[str, Decimal] = {}
        net_revenue = Decimal(0)
        order_ids: list[str] = []
        for settlement in conn.execute(
            "SELECT * FROM settlements"
            + _where(["kind=?", "merchant_id=?", "period=?", "currency=?", *as_of_sql]),
            [KIND_COMPLETE, merchant_id, period, currency, *as_of_args],
        ):
            detail = json.loads(settlement["detail"])
            order_ids.append(settlement["order_id"])
            paid = Decimal(detail["splits"]["customer_paid"])
            for refund in conn.execute(
                "SELECT detail FROM refunds" + _where(["order_id=?", "status=?", *as_of_sql]),
                [settlement["order_id"], STATUS_APPLIED, *as_of_args],
            ):
                if refund["detail"]:
                    paid -= Decimal(json.loads(refund["detail"]).get("total", "0"))
            by_category = self.refunds.remaining_tax_by_category(
                conn, load_order(conn, settlement["order_id"]), settlement, as_of_args[0] if as_of_args else None
            )
            for key, value in by_category.items():
                tax_by_category[key] = tax_by_category.get(key, Decimal(0)) + value
            gross += paid
            total_tax += sum(by_category.values(), Decimal(0))
        if order_ids:
            # 商家净收入 = 当月已完成订单的全部订单类分录（结算、退款、骑手补贴调整）+ 当月阶梯清算调整；
            # 增值服务费与争议罚没不属于商品销售收入，不并入（前者在预览单上单列）。
            placeholders = ",".join("?" * len(order_ids))
            net_sql = (
                "SELECT merchant_delta FROM ledger_entries"
                + _where([
                    "currency=?", *as_of_sql,
                    f"((order_id IN ({placeholders}) AND entry_type NOT IN (?, ?))"
                    " OR (entry_type=? AND order_id IS NULL AND merchant_id=? AND period=?))",
                ])
            )
            for row in conn.execute(net_sql, [
                currency, *as_of_args, *order_ids, ENTRY_VALUE_ADDED_FEE, ENTRY_DISPUTE_PENALTY,
                ENTRY_ADJUSTMENT, merchant_id, period,
            ]):
                net_revenue += Decimal(row["merchant_delta"])
        fees_ex_tax = fees_tax = Decimal(0)
        for row in conn.execute(
            "SELECT amount_ex_tax, tax_amount FROM value_added_charges"
            + _where(["merchant_id=?", "currency=?", "substr(occurred_at, 1, 7)=?", *as_of_sql]),
            [merchant_id, currency, period, *as_of_args],
        ):
            fees_ex_tax += Decimal(row["amount_ex_tax"])
            fees_tax += Decimal(row["tax_amount"])
        return {
            "ok": True, "merchant_id": merchant_id, "period": period, "currency": currency,
            "as_of": None if as_of is None else tu.fmt(as_of),
            "gross_customer_paid": m.fmt_money(gross, decimals),
            "total_tax": m.fmt_money(total_tax, decimals),
            "tax_by_category": {key: m.fmt_money(value, decimals) for key, value in tax_by_category.items()},
            "value_added_fees_ex_tax": m.fmt_money(fees_ex_tax, decimals),
            "value_added_tax": m.fmt_money(fees_tax, decimals),
            "net_merchant_revenue": m.fmt_money(net_revenue, decimals),
        }
