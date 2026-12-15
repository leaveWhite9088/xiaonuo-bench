# -*- coding: utf-8 -*-
"""自测夹具：契约示例里的「四层组织 + 金牌骑手 + 国家规则」世界，以及独立于被测代码的分账参照实现（oracle）。"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import urlencode

from selftests.harness import Sandbox

T0 = "2026-01-01T00:00:00Z"
ORDERED = "2026-01-05T12:00:00Z"
ORDERED_REC = "2026-01-05T12:00:02Z"
COMPLETED = "2026-01-05T12:35:00Z"
COMPLETED_REC = "2026-01-05T12:35:02Z"
CANCELLED = "2026-01-05T12:15:00Z"

CONTRACT_LINES = [
    {"line_id": "L1", "sku": "BURGER", "category": "FOOD", "unit_price": "53.50", "qty": 2},
    {"line_id": "L2", "sku": "COLA", "category": "BEVERAGE", "unit_price": "11.90", "qty": 1},
    {"line_id": "L3", "sku": "BOX", "category": "PACKAGING", "unit_price": "2.00", "qty": 1},
]
CONTRACT_SPLITS = {
    "customer_paid": "125.90", "merchant_net": "87.36", "platform_net": "18.66",
    "agent_net": "4.48", "rider_net": "6.50", "tax_amount": "8.90",
}
CANCEL_PREPARING_SPLITS = {
    "customer_paid": "36.27", "merchant_net": "26.21", "platform_net": "6.05",
    "agent_net": "1.34", "rider_net": "0.00", "tax_amount": "2.67",
}
SPLIT_KEYS = ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")
ZERO_SPLITS = {key: "0.00" for key in SPLIT_KEYS}

_DEFAULT = object()


def D(value) -> Decimal:
    return Decimal(str(value))


def _next_month_first(period: str) -> str:
    """关账时间缺省为该期间次月 1 日零点。"""
    year, month = int(period[:4]), int(period[5:7])
    return f"{year + 1:04d}-01-01T00:00:00Z" if month == 12 else f"{year:04d}-{month + 1:02d}-01T00:00:00Z"


def q(value: Decimal, decimals: int = 2) -> Decimal:
    """参照实现自己的四舍五入（HALF_UP）。"""
    return Decimal(value).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)


def money(values: dict, decimals: int = 2) -> dict:
    return {key: str(q(values[key], decimals)) for key in values}


def food(price, qty=1, line_id="L1") -> dict:
    return {"line_id": line_id, "sku": "FOOD", "category": "FOOD", "unit_price": str(price), "qty": qty}


class World:
    """德国四层组织 HQ → AGENT → MERCH → STORE + 一名骑手 + 一条国家规则。"""

    def __init__(
        self, c: Sandbox, *, suffix: str = "_DE", country: str | None = None, currency: str = "EUR", decimals: int = 2,
        tax_mode: str = "INCLUSIVE", default_tax_rate: str = "0.19", category_tax_rates: dict | None = None,
        delay_days: int = 3, tiers: list | None = None, platform_rate: str = "0.18", agent_rate: str = "0.04",
        rider_tier: str | None = "GOLD", ext_config: dict | None = None, rule_id: str | None = None,
        effective_from: str = T0, published_at: str | None = None, annual_rebate_tiers: list | None = None,
    ) -> None:
        self.c = c
        self.suffix = suffix
        country = country or suffix.lstrip("_")
        self.country, self.currency, self.decimals, self.tax_mode = country, currency, decimals, tax_mode
        self.agent, self.merchant, self.store, self.rider = (
            f"AGENT{suffix}", f"MERCH{suffix}", f"STORE{suffix}", f"RIDER{suffix}",
        )
        base_rates = {"FOOD": "0.07", "BEVERAGE": "0.19", "PACKAGING": "0.00"} if category_tax_rates is None else category_tax_rates
        self.rates = {key: D(value) for key, value in base_rates.items()}
        self.default_tax_rate = D(default_tax_rate)
        self.platform_rate, self.agent_rate = D(platform_rate), D(agent_rate)

        for node_id, node_type, parent in (
            ("HQ", "HQ", None), (self.agent, "AGENT", "HQ"), (self.merchant, "MERCHANT", self.agent),
            (self.store, "STORE", self.merchant),
        ):
            status, body = c.post("/api/v1/orgs/upsert", {
                "change_id": f"C{suffix}_{node_id}", "node_id": node_id, "node_type": node_type, "parent_id": parent,
                "country": country, "effective_from": effective_from, "recorded_at": T0, "metadata": {"name": node_id},
            })
            assert status == 200, f"orgs/upsert {node_id} 失败: {status} {body}"
        if rider_tier is not None:
            status, body = c.post("/api/v1/riders/upsert", {
                "rider_id": self.rider, "agent_id": self.agent, "country": country, "tier": rider_tier,
                "effective_from": effective_from, "recorded_at": T0,
            })
            assert status == 200, f"riders/upsert 失败: {status} {body}"
        self.rule_id = rule_id or f"RULE{suffix}_V1"
        self.rule = {
            "rule_id": self.rule_id, "country": country, "settlement_currency": currency, "currency_decimals": decimals,
            "effective_from": effective_from, "effective_to": None, "published_at": published_at or effective_from,
            "tax_mode": tax_mode, "default_tax_rate": default_tax_rate,
            "category_tax_rates": {key: str(value) for key, value in self.rates.items()},
            "settlement_delay_days": delay_days,
            "commission_tiers": tiers or [{"min_gmv": "0.00", "max_gmv": None, "platform_rate": platform_rate, "agent_rate": agent_rate}],
            "annual_rebate_tiers": annual_rebate_tiers or [], "ext_config": ext_config or {},
        }
        status, body = c.post("/api/v1/rules/publish", self.rule)
        assert status == 200, f"rules/publish 失败: {status} {body}"

    # -------------------- 参照计算 --------------------
    def rate_for(self, category: str | None) -> Decimal:
        return self.rates.get(category, self.default_tax_rate)

    def line_gross(self, line: dict) -> Decimal:
        return q(D(line["unit_price"]) * int(line["qty"]), self.decimals)

    def line_net_tax(self, line: dict) -> tuple[Decimal, Decimal]:
        gross = self.line_gross(line)
        rate = self.rate_for(line.get("category"))
        if self.tax_mode == "INCLUSIVE":
            net = q(gross / (D(1) + rate), self.decimals)
            return net, gross - net
        return gross, q(gross * rate, self.decimals)

    def expected_paid(self, lines: list, fee: str, tax_charged=None) -> Decimal:
        gross = sum((self.line_gross(line) for line in lines), D(0))
        if self.tax_mode == "INCLUSIVE":
            return gross + q(D(fee), self.decimals)
        tax = q(D(tax_charged), self.decimals) if tax_charged is not None else sum(
            (self.line_net_tax(line)[1] for line in lines), D(0)
        )
        return gross + tax + q(D(fee), self.decimals)

    def expected_completion(
        self, lines: list, *, tier: str = "GOLD", fee: str = "5.00", base: str = "5.00", distance: str = "1.00",
        weather: str = "0.00", night: str = "0.00", tax_charged=None, platform_rate=None, agent_rate=None,
        bonus_rate: str = "0.10", fx: str = "1",
    ) -> dict[str, Decimal]:
        d = self.decimals

        def conv(value: Decimal) -> Decimal:
            return q(value * D(fx), d)

        net = tax = D(0)
        gross = D(0)
        for line in lines:
            line_net, line_tax = self.line_net_tax(line)
            net += conv(line_net)
            tax += conv(line_tax)
            gross += conv(self.line_gross(line))
        if self.tax_mode == "EXCLUSIVE" and tax_charged is not None:
            tax = conv(D(tax_charged))
        fee_c, base_c = conv(D(fee)), conv(D(base))
        rider = base_c + conv(D(distance)) + conv(D(weather)) + conv(D(night))
        if tier == "GOLD":
            rider += q(base_c * D(bonus_rate), d)
        platform_rate = D(platform_rate) if platform_rate is not None else self.platform_rate
        agent_rate = D(agent_rate) if agent_rate is not None else self.agent_rate
        platform_commission = q(net * platform_rate, d)
        agent_commission = q(net * agent_rate, d)
        return {
            "customer_paid": gross + tax + fee_c if self.tax_mode == "EXCLUSIVE" else gross + fee_c,
            "merchant_net": net - platform_commission - agent_commission,
            "platform_net": platform_commission + fee_c - rider,
            "agent_net": agent_commission,
            "rider_net": rider,
            "tax_amount": tax,
        }

    # -------------------- 便捷动作 --------------------
    @staticmethod
    def _faults(kwargs: dict) -> dict:
        """把 fault_after / fault_stage 从业务参数里取出，作为故障注入请求头透传。"""
        return {key: kwargs.pop(key) for key in ("fault_after", "fault_stage") if key in kwargs}

    def order_payload(
        self, order_id: str, lines: list | None = None, *, fee: str = "5.00", base: str = "5.00", distance: str = "1.00",
        weather: str = "0.00", night: str = "0.00", tax_charged=None, rider=_DEFAULT, ordered_at: str = ORDERED,
        recorded_at: str | None = None, event_id: str | None = None, store: str | None = None, **extra,
    ) -> dict:
        lines = CONTRACT_LINES if lines is None else lines
        coupons = extra.pop("coupons", [])
        discount = D(extra.pop("discount", "0"))
        payload = {
            "event_id": event_id or f"EVT_ORD_{order_id}", "channel": "APP", "order_id": order_id,
            "country": self.country, "store_id": store or self.store,
            "rider_id": (self.rider if rider is _DEFAULT else rider) or None,
            "order_currency": self.currency, "lines": lines, "tax_charged": tax_charged, "coupons": coupons,
            "delivery_pricing": {
                "customer_delivery_fee": fee, "rider_base_fee": base, "distance_surcharge": distance,
                "weather_surcharge": weather, "night_surcharge": night,
            },
            "customer_paid": str(extra.pop("customer_paid", None) if "customer_paid" in extra
                                else self.expected_paid(lines, fee, tax_charged) - discount),
            "fx_rate": None,
            "ordered_at": ordered_at, "recorded_at": recorded_at or ORDERED_REC,
        }
        payload.update(extra)
        return payload

    def create(self, order_id: str, **kwargs) -> tuple[int, dict]:
        faults = self._faults(kwargs)
        return self.c.post("/api/v1/orders/create", self.order_payload(order_id, **kwargs), **faults)

    def complete(self, order_id: str, event_id: str | None = None, rider=_DEFAULT, at: str = COMPLETED, **extra) -> tuple[int, dict]:
        faults = self._faults(extra)
        body = {
            "event_id": event_id or f"EVT_CMP_{order_id}", "rider_id": (self.rider if rider is _DEFAULT else rider) or None,
            "completed_at": at, "recorded_at": extra.pop("recorded_at", COMPLETED_REC),
        }
        body.update(extra)
        return self.c.post(f"/api/v1/orders/{order_id}/complete", body, **faults)

    def cancel(
        self, order_id: str, stage: str, fault_party: str, event_id: str | None = None, at: str = CANCELLED, **extra,
    ) -> tuple[int, dict]:
        faults = self._faults(extra)
        body = {
            "event_id": event_id or f"EVT_CAN_{order_id}", "stage": stage, "fault_party": fault_party,
            "cancelled_at": at, "recorded_at": extra.pop("recorded_at", "2026-01-05T12:15:02Z"),
        }
        body.update(extra)
        return self.c.post(f"/api/v1/orders/{order_id}/cancel", body, **faults)

    def release(self, release_id: str, until: str, country: str | None = "auto", recorded_at: str = "2026-01-10T00:00:05Z", **extra) -> tuple[int, dict]:
        faults = self._faults(extra)
        body = {"release_id": release_id, "release_until": until, "recorded_at": recorded_at}
        if country == "auto":
            body["country"] = self.country
        elif country:
            body["country"] = country
        return self.c.post("/api/v1/settlements/release", body, **faults)

    # -------------------- 第 2 轮动作 --------------------
    def contract(self, target_id: str, target_type: str, tiers: list, *, delay_days: int = 1,
                 effective_from: str = T0, contract_id: str | None = None, recorded_at: str | None = None) -> tuple[int, dict]:
        body = {
            "contract_id": contract_id or f"CTR_{target_type}_{target_id}_{recorded_at or T0}", "target_id": target_id,
            "target_type": target_type, "commission_tiers": tiers, "settlement_delay_days": delay_days,
            "effective_from": effective_from, "effective_to": None, "recorded_at": recorded_at or T0,
        }
        return self.c.post("/api/v1/contracts/override", body)

    def campaign(self, campaign_id: str = "CAMP_1", *, budget_cap: str = "1000.00", platform: str = "0.50",
                 agent: str = "0.10", merchant: str = "0.40", min_order: str = "0.00", allowed=None,
                 effective_from: str = T0, effective_to=None, recorded_at: str | None = None,
                 currency: str | None = None) -> tuple[int, dict]:
        body = {
            "campaign_id": campaign_id, "country": self.country, "currency": currency or self.currency, "budget_cap": budget_cap,
            "platform_ratio": platform, "agent_ratio": agent, "merchant_ratio": merchant, "min_order_amount": min_order,
            "allowed_categories": allowed, "effective_from": effective_from, "effective_to": effective_to,
            "recorded_at": recorded_at or T0,
        }
        return self.c.post("/api/v1/campaigns/upsert", body)

    def bind(self, coupon_id: str, discount: str, campaign_id: str | None = "CAMP_1", *, expires_at=None,
             recorded_at: str = "2026-01-02T00:00:00Z") -> tuple[int, dict]:
        body = {"coupon_id": coupon_id, "campaign_id": campaign_id, "discount_amount": discount, "user_id": "U1",
                "expires_at": expires_at, "recorded_at": recorded_at}
        return self.c.post("/api/v1/coupons/bind", body)

    def refund(self, order_id: str, refund_id: str, reason: str, *, items=None, line_refunds=None, delivery="0.00",
               tax=None, at: str = "2026-01-12T10:00:00Z", recorded_at: str = "2026-01-12T10:00:02Z", event_id=None,
               **extra) -> tuple[int, dict]:
        """items：按比例分摊的商品退额；line_refunds：[(line_id, amount), ...]。二者至少给一个。"""
        total = D(delivery) + (D(items) if items is not None else sum((D(amount) for _, amount in (line_refunds or [])), D(0)))
        if tax is not None and extra.pop("tax_on_top", False):
            total += D(tax)
        body = {
            "event_id": event_id or f"EVT_REF_{refund_id}", "refund_id": refund_id, "reason": reason,
            "line_refunds": [{"line_id": line_id, "refund_amount": str(amount)} for line_id, amount in (line_refunds or [])],
            "refund_items_amount": items, "refund_delivery_amount": delivery, "refund_tax_amount": tax,
            "total_refund_to_customer": str(extra.pop("total", total)), "fx_rate": None,
            "refunded_at": at, "recorded_at": recorded_at,
        }
        faults = self._faults(extra)                  # 先取出故障注入参数，不能混进请求体（会影响内容指纹）
        body.update(extra)
        return self.c.post(f"/api/v1/orders/{order_id}/refunds", body, **faults)

    def adjust_delivery(self, order_id: str, payout: str, *, platform: str = "0.75", agent: str = "0.25",
                        adjustment_id: str | None = None, at: str = "2026-01-06T12:00:00Z",
                        recorded_at: str = "2026-01-06T12:00:02Z") -> tuple[int, dict]:
        return self.c.post(f"/api/v1/orders/{order_id}/adjust-delivery", {
            "adjustment_id": adjustment_id or f"ADJ_{order_id}", "extra_rider_payout": payout,
            "platform_share_ratio": platform, "agent_share_ratio": agent, "reason": "blizzard",
            "occurred_at": at, "recorded_at": recorded_at,
        })

    def dispute_open(self, dispute_id: str, order_id: str, amount: str, *, merchant: str | None = None,
                     at: str = "2026-01-13T09:00:00Z", recorded_at: str = "2026-01-13T09:00:02Z") -> tuple[int, dict]:
        return self.c.post("/api/v1/disputes/open", {
            "dispute_id": dispute_id, "order_id": order_id, "merchant_id": merchant or self.merchant,
            "freeze_amount": amount, "currency": self.currency, "reason": "claim", "opened_at": at,
            "recorded_at": recorded_at,
        })

    def dispute_resolve(self, dispute_id: str, verdict: str, penalty: str = "0.00", ratio: str = "1.00", *,
                        event_id: str | None = None, at: str = "2026-01-15T10:00:00Z",
                        recorded_at: str = "2026-01-15T10:00:02Z") -> tuple[int, dict]:
        return self.c.post(f"/api/v1/disputes/{dispute_id}/resolve", {
            "event_id": event_id or f"EVT_DRES_{dispute_id}", "verdict": verdict, "penalty_total": penalty,
            "merchant_penalty_ratio": ratio, "occurred_at": at, "recorded_at": recorded_at,
        })

    def vas(self, charge_id: str, amount: str = "100.00", tax_rate: str = "0.19", *, merchant: str | None = None,
            at: str = "2026-01-18T00:00:00Z", recorded_at: str = "2026-01-18T00:00:02Z") -> tuple[int, dict]:
        return self.c.post("/api/v1/value-added/charge", {
            "charge_id": charge_id, "merchant_id": merchant or self.merchant, "country": self.country,
            "currency": self.currency, "service_type": "AD_BOOST", "amount_ex_tax": amount, "tax_rate": tax_rate,
            "occurred_at": at, "recorded_at": recorded_at,
        })

    def clawback(self, clawback_id: str, *, merchant: str | None = None,
                 recorded_at: str = "2026-01-22T00:00:00Z") -> tuple[int, dict]:
        return self.c.post("/api/v1/debt/clawback", {
            "clawback_id": clawback_id, "merchant_id": merchant or self.merchant, "currency": self.currency,
            "recorded_at": recorded_at,
        })

    def settle_brackets(self, settlement_id: str, period: str = "2026-01", *, country: str | None = None,
                        at: str = "2026-01-31T23:59:00Z", recorded_at: str = "2026-01-31T23:59:05Z") -> tuple[int, dict]:
        return self.c.post("/api/v1/periods/settle-brackets", {
            "settlement_id": settlement_id, "country": country or self.country, "period": period,
            "settled_at": at, "recorded_at": recorded_at,
        })

    def statement(self, rider_id: str | None = None, *, actor: str | None = None, **query) -> tuple[int, dict]:
        params = {key: value for key, value in {"currency": self.currency, **query}.items() if value is not None}
        return self.c.get(f"/api/v1/riders/{rider_id or self.rider}/statement?" + urlencode(params), actor=actor)

    def invoice(self, period: str = "2026-01", *, actor: str | None = None, **query) -> tuple[int, dict]:
        params = {"period": period, "currency": self.currency, **query}
        return self.c.get(f"/api/v1/merchants/{self.merchant}/invoices/preview?" + urlencode(params), actor=actor)

    def org_ledger(self, org_id: str | None = None, *, actor: str | None = None, **query) -> tuple[int, dict]:
        params = {key: value for key, value in query.items() if value is not None}
        path = f"/api/v1/orgs/{org_id or self.merchant}/ledger" + (f"?{urlencode(params)}" if params else "")
        return self.c.get(path, actor=actor)

    # -------------------- 第 3 轮动作 --------------------
    def fx(self, base: str = "EUR", quote: str = "USD", rate: str = "1.1000", spread: int = 50,
           effective_date: str = "2026-01-01", recorded_at: str | None = None) -> tuple[int, dict]:
        body = {"base_currency": base, "quote_currency": quote, "rate": rate, "spread_bps": spread,
                "effective_date": effective_date, "recorded_at": recorded_at or f"{effective_date}T00:00:00Z"}
        return self.c.post("/api/v1/fx-rates/upsert", body)

    def fx_quote(self, base: str, quote: str, date: str, **query) -> tuple[int, dict]:
        params = {"base": base, "quote": quote, "date": date, **query}
        return self.c.get("/api/v1/fx-rates/quote?" + urlencode(params))

    def transfer(self, store_id: str, new_merchant_id: str, mode: str, effective_from: str, *,
                 transfer_id: str | None = None, recorded_at: str | None = None) -> tuple[int, dict]:
        body = {"transfer_id": transfer_id or f"TRF_{store_id}_{effective_from[:10]}", "new_merchant_id": new_merchant_id,
                "transfer_mode": mode, "effective_from": effective_from, "recorded_at": recorded_at or effective_from}
        return self.c.post(f"/api/v1/stores/{store_id}/transfer", body)

    def withdraw(self, withdrawal_id: str, amount: str, *, entity: str | None = None, payout: str | None = None,
                 at: str = "2026-01-20T10:00:00Z", recorded_at: str = "2026-01-20T10:00:02Z", **extra) -> tuple[int, dict]:
        faults = self._faults(extra)                  # 故障注入参数走请求头，不进请求体
        body = {"withdrawal_id": withdrawal_id, "entity_id": entity or self.merchant, "amount": amount,
                "currency": self.currency, "payout_currency": payout, "requested_at": at, "recorded_at": recorded_at}
        body.update(extra)
        return self.c.post("/api/v1/withdrawals/request", body, **faults)

    def bank_statements(self, statements: list, *, batch_id: str = "BAT_1", atomic: bool = True,
                       recorded_at: str = "2026-01-21T18:00:00Z", **extra) -> tuple[int, dict]:
        body = {"batch_id": batch_id, "atomic": atomic, "recorded_at": recorded_at, "statements": statements}
        body.update(extra)
        return self.c.post("/api/v1/reconciliation/bank-statements", body)

    @staticmethod
    def bank_line(bank_txn_id: str, paid: str, fee: str = "0.00", *, entity: str | None = None, currency: str = "EUR",
                  withdrawal_ids=None, **extra) -> dict:
        body = {"bank_txn_id": bank_txn_id, "entity_id": entity, "currency": currency, "paid_amount": paid,
                "bank_fee": fee, "paid_at": "2026-01-21T17:00:00Z", "withdrawal_ids": withdrawal_ids}
        body.update(extra)
        return body

    def bank_return(self, return_id: str, withdrawal_id: str, fee: str = "5.00", *,
                    at: str = "2026-01-25T10:00:00Z", recorded_at: str = "2026-01-25T10:00:02Z", **extra) -> tuple[int, dict]:
        body = {"return_id": return_id, "withdrawal_id": withdrawal_id, "return_fee": fee, "reason": "IBAN_CLOSED",
                "returned_at": at, "recorded_at": recorded_at}
        body.update(extra)
        return self.c.post("/api/v1/reconciliation/bank-return", body)

    def close_period(self, period: str, *, country: str | None = None,
                     closed_at: str | None = None) -> tuple[int, dict]:
        return self.c.post("/api/v1/periods/close", {
            "country": country or self.country, "period": period, "closed_at": closed_at or _next_month_first(period),
        })

    def period_status(self, **query) -> tuple[int, dict]:
        params = {"country": self.country, **query}
        return self.c.get("/api/v1/periods/status?" + urlencode({k: v for k, v in params.items() if v is not None}))

    def recalculate(self, recalc_id: str, year: int = 2026, *, country: str | None = None,
                    at: str = "2027-01-05T00:00:00Z", **extra) -> tuple[int, dict]:
        body = {"recalc_id": recalc_id, "country": country or self.country, "year": year, "recalculated_at": at}
        body.update(extra)
        return self.c.post("/api/v1/rebates/recalculate", body)

    def audit(self, *, actor: str | None = None, **query) -> tuple[int, dict]:
        params = {k: v for k, v in query.items() if v is not None}
        return self.c.get("/api/v1/audit/snapshot" + (f"?{urlencode(params)}" if params else ""), actor=actor)
