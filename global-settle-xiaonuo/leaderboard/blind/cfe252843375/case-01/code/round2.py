from __future__ import annotations

from contextlib import closing
from decimal import Decimal
import json

from db import check_stage_fault, get_actor_id
from money import MoneyError, ZERO, decimal_value, money, quantize, rate
from common import OrderConflict, error, parse_time


ROUND2_SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
    campaign_id TEXT PRIMARY KEY, country TEXT NOT NULL, currency TEXT NOT NULL,
    budget_cap TEXT NOT NULL, budget_used TEXT NOT NULL, payload_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coupons (
    coupon_id TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, discount_amount TEXT NOT NULL,
    user_id TEXT, expires_at TEXT NOT NULL, status TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coupon_redemptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, coupon_id TEXT NOT NULL, order_id TEXT NOT NULL, campaign_id TEXT,
    budget_amount TEXT NOT NULL, discount_amount TEXT NOT NULL, status TEXT NOT NULL,
    recorded_at TEXT NOT NULL, released_recorded_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_redemptions_campaign ON coupon_redemptions(campaign_id, status, recorded_at);
CREATE TABLE IF NOT EXISTS contracts (
    contract_id TEXT PRIMARY KEY, target_id TEXT NOT NULL, target_type TEXT NOT NULL,
    effective_from TEXT NOT NULL, effective_to TEXT, recorded_at TEXT NOT NULL, payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_contract_target ON contracts(target_id, target_type, effective_from, recorded_at);
CREATE TABLE IF NOT EXISTS refunds (
    refund_id TEXT PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, order_id TEXT NOT NULL,
    reason TEXT NOT NULL, payload_json TEXT NOT NULL, status TEXT NOT NULL,
    items_amount TEXT NOT NULL DEFAULT '0', delivery_amount TEXT NOT NULL DEFAULT '0',
    tax_amount TEXT NOT NULL DEFAULT '0', platform_commission TEXT NOT NULL DEFAULT '0',
    agent_commission TEXT NOT NULL DEFAULT '0', base_amount TEXT NOT NULL DEFAULT '0',
    deltas_json TEXT, line_amounts_json TEXT, tax_breakdown_json TEXT,
    refunded_at TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id, status, refunded_at);
CREATE TABLE IF NOT EXISTS delivery_adjustments (
    adjustment_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, amount TEXT NOT NULL,
    deltas_json TEXT NOT NULL, occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS disputes (
    dispute_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, merchant_id TEXT NOT NULL,
    agent_id TEXT NOT NULL, currency TEXT NOT NULL, decimals INTEGER NOT NULL,
    freeze_amount TEXT NOT NULL, frozen_amount TEXT NOT NULL, penalty_total TEXT NOT NULL DEFAULT '0',
    status TEXT NOT NULL, verdict TEXT, payload_json TEXT NOT NULL, opened_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL, resolved_at TEXT, resolution_recorded_at TEXT
);
CREATE TABLE IF NOT EXISTS value_added_charges (
    charge_id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, agent_id TEXT NOT NULL,
    country TEXT NOT NULL, currency TEXT NOT NULL, decimals INTEGER NOT NULL,
    service_type TEXT NOT NULL, amount_ex_tax TEXT NOT NULL, tax_amount TEXT NOT NULL,
    total_charged TEXT NOT NULL, debt_incurred TEXT NOT NULL, occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vas_invoice ON value_added_charges(merchant_id, occurred_at, recorded_at);
CREATE TABLE IF NOT EXISTS clawbacks (
    clawback_id TEXT PRIMARY KEY, merchant_id TEXT NOT NULL, currency TEXT NOT NULL,
    recovered_amount TEXT NOT NULL, remaining_debt TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bracket_settlements (
    settlement_id TEXT PRIMARY KEY, country TEXT NOT NULL, period TEXT NOT NULL,
    recorded_at TEXT NOT NULL, response_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bracket_results (
    merchant_id TEXT NOT NULL, period TEXT NOT NULL, platform_commission TEXT NOT NULL,
    agent_commission TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(merchant_id, period)
);
CREATE TABLE IF NOT EXISTS journal_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
    reference_id TEXT NOT NULL, order_id TEXT, entry_type TEXT NOT NULL,
    period TEXT NOT NULL, currency TEXT NOT NULL, decimals INTEGER NOT NULL,
    merchant_id TEXT, agent_id TEXT, rider_id TEXT,
    merchant_delta TEXT NOT NULL, platform_delta TEXT NOT NULL, agent_delta TEXT NOT NULL,
    rider_delta TEXT NOT NULL, tax_delta TEXT NOT NULL, customer_cash_delta TEXT NOT NULL,
    occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL, explanation TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_journal_period ON journal_entries(period, currency, recorded_at);
CREATE INDEX IF NOT EXISTS idx_journal_order ON journal_entries(order_id, recorded_at);
CREATE TABLE IF NOT EXISTS account_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
    entity_id TEXT NOT NULL, order_id TEXT, currency TEXT NOT NULL, decimals INTEGER NOT NULL,
    entry_type TEXT NOT NULL, pending_delta TEXT NOT NULL DEFAULT '0',
    settled_delta TEXT NOT NULL DEFAULT '0', frozen_delta TEXT NOT NULL DEFAULT '0',
    debt_delta TEXT NOT NULL DEFAULT '0', withdrawn_delta TEXT NOT NULL DEFAULT '0',
    pending_withdrawal_delta TEXT NOT NULL DEFAULT '0', occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_account_events_balance ON account_events(entity_id, currency, recorded_at);
"""


class Round2Mixin:
    def init_round2_schema(self) -> None:
        with self.db.transaction() as conn:
            conn.executescript(ROUND2_SCHEMA)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(orders)").fetchall()}
            additions = {
                "original_splits_json": "TEXT", "original_tax_json": "TEXT",
                "commission_json": "TEXT", "refund_base_total": "TEXT NOT NULL DEFAULT '0'",
                "refunded_items_total": "TEXT NOT NULL DEFAULT '0'",
                "refunded_delivery_total": "TEXT NOT NULL DEFAULT '0'",
                "refunded_tax_total": "TEXT NOT NULL DEFAULT '0'",
                "refunded_customer_total": "TEXT NOT NULL DEFAULT '0'",
            }
            for name, definition in additions.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE orders ADD COLUMN {name} {definition}")
            conn.execute("UPDATE orders SET original_splits_json=splits_json WHERE original_splits_json IS NULL AND splits_json IS NOT NULL")
            conn.execute("UPDATE orders SET original_tax_json=tax_json WHERE original_tax_json IS NULL AND tax_json IS NOT NULL")
            legacy = conn.execute("SELECT * FROM orders WHERE status='COMPLETED' AND commission_json IS NULL").fetchall()
            for order in legacy:
                splits = json.loads(order["original_splits_json"] or order["splits_json"])
                payload = json.loads(order["payload_json"])
                delivery = Decimal(payload["delivery_pricing"].get("customer_delivery_fee", "0"))
                platform = Decimal(splits["platform_net"]) - delivery + Decimal(splits["rider_net"])
                conn.execute("UPDATE orders SET commission_json=? WHERE order_id=?",
                             (json.dumps({"platform": money(platform, order["decimals"]), "agent": splits["agent_net"]}), order["order_id"]))

    def _currency_decimals(self, conn, currency: str, country: str | None = None) -> int:
        if country:
            row = conn.execute("SELECT payload_json FROM rules WHERE country=? ORDER BY effective_from DESC,published_at DESC LIMIT 1", (country,)).fetchone()
            if row:
                return int(json.loads(row["payload_json"])["currency_decimals"])
        row = conn.execute("SELECT decimals FROM orders WHERE currency=? ORDER BY recorded_at DESC LIMIT 1", (currency,)).fetchone()
        return row["decimals"] if row else (0 if currency == "JPY" else 2)

    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        try:
            ratios = [rate(payload[key]) for key in ("platform_ratio", "agent_ratio", "merchant_ratio")]
            cap = decimal_value(payload["budget_cap"], "budget_cap")
            decimal_value(payload.get("min_order_amount", "0"), "min_order_amount")
            if sum(ratios, ZERO) != 1:
                return error(400, "INVALID_RATIOS")
        except (MoneyError, KeyError):
            return error(400, "INVALID_CAMPAIGN")
        decimals = 0 if payload["currency"] == "JPY" else 2
        with self.db.transaction() as conn:
            old = conn.execute("SELECT budget_used FROM campaigns WHERE campaign_id=?", (payload["campaign_id"],)).fetchone()
            used = Decimal(old["budget_used"]) if old else ZERO
            if cap < used:
                return error(409, "BUDGET_CAP_BELOW_USED")
            conn.execute("INSERT OR REPLACE INTO campaigns VALUES (?,?,?,?,?,?,?)",
                         (payload["campaign_id"], payload["country"], payload["currency"], money(cap, decimals), money(used, decimals),
                          json.dumps(payload, separators=(",", ":")), payload["recorded_at"]))
        return 200, {"ok": True, "campaign_id": payload["campaign_id"], "budget_cap": money(cap, decimals)}

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with closing(self.db.connect()) as conn:
            row = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            if row is None:
                return error(404, "NOT_FOUND")
            as_of = query.get("as_of")
            params = [campaign_id]
            time_clause = ""
            if as_of:
                time_clause = " AND recorded_at<=?"
                params.append(as_of)
            redemptions = conn.execute("SELECT * FROM coupon_redemptions WHERE campaign_id=?" + time_clause, params).fetchall()
            used = ZERO
            count = 0
            for redemption in redemptions:
                if redemption["status"] == "APPLIED" or (as_of and (redemption["released_recorded_at"] is None or redemption["released_recorded_at"] > as_of)):
                    used += Decimal(redemption["budget_amount"])
                    count += 1
            if not as_of:
                used = Decimal(row["budget_used"])
                count = conn.execute("SELECT COUNT(*) AS n FROM coupon_redemptions WHERE campaign_id=? AND status='APPLIED'", (campaign_id,)).fetchone()["n"]
            decimals = 0 if row["currency"] == "JPY" else 2
            cap = Decimal(row["budget_cap"])
            return 200, {"ok": True, "campaign_id": campaign_id, "currency": row["currency"],
                         "budget_cap": money(cap, decimals), "budget_used": money(used, decimals),
                         "budget_remaining": money(cap - used, decimals), "orders_count": count}

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        try:
            amount = decimal_value(payload["discount_amount"], "discount_amount")
        except MoneyError:
            return error(400, "INVALID_AMOUNT")
        with self.db.transaction() as conn:
            campaign = conn.execute("SELECT currency FROM campaigns WHERE campaign_id=?", (payload["campaign_id"],)).fetchone()
            if campaign is None:
                return error(404, "CAMPAIGN_NOT_FOUND")
            decimals = 0 if campaign["currency"] == "JPY" else 2
            existing = conn.execute("SELECT status FROM coupons WHERE coupon_id=?", (payload["coupon_id"],)).fetchone()
            if existing:
                return 200, {"ok": True, "coupon_id": payload["coupon_id"], "campaign_id": payload["campaign_id"], "status": existing["status"]}
            conn.execute("INSERT INTO coupons VALUES (?,?,?,?,?,?,?)",
                         (payload["coupon_id"], payload["campaign_id"], money(amount, decimals), payload.get("user_id"),
                          payload["expires_at"], "ISSUED", payload["recorded_at"]))
        return 200, {"ok": True, "coupon_id": payload["coupon_id"], "campaign_id": payload["campaign_id"], "status": "ISSUED"}

    def override_contract(self, payload: dict) -> tuple[int, dict]:
        if payload.get("target_type") not in {"MERCHANT", "STORE"}:
            return error(400, "INVALID_TARGET")
        with self.db.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO contracts VALUES (?,?,?,?,?,?,?)",
                         (payload["contract_id"], payload["target_id"], payload["target_type"], payload["effective_from"],
                          payload.get("effective_to"), payload["recorded_at"], json.dumps(payload, separators=(",", ":"))))
        return 200, {"ok": True, "contract_id": payload["contract_id"], "target_id": payload["target_id"]}

    def _effective_rule(self, conn, merchant_id: str, store_id: str, at: str, rule: dict) -> dict:
        selected = None
        for target_type, target_id in (("MERCHANT", merchant_id), ("STORE", store_id)):
            row = conn.execute("""SELECT payload_json FROM contracts WHERE target_id=? AND target_type=? AND effective_from<=?
                AND (effective_to IS NULL OR effective_to>?) ORDER BY effective_from DESC,recorded_at DESC LIMIT 1""",
                (target_id, target_type, at, at)).fetchone()
            if row:
                selected = json.loads(row["payload_json"])
        if selected:
            rule = dict(rule)
            rule["commission_tiers"] = selected["commission_tiers"]
            rule["settlement_delay_days"] = selected.get("settlement_delay_days", rule.get("settlement_delay_days", 0))
            rule["contract_id"] = selected["contract_id"]
        return rule

    def _reserve_order_extras(self, conn, payload: dict, rule: dict) -> None:
        coupons = payload.get("coupons") or []
        if not coupons:
            return
        decimals = int(rule["currency_decimals"])
        for line in payload["lines"]:
            line["_merchant_discount"] = "0"
        for coupon_input in coupons:
            if coupon_input.get("coupon_id") and conn.execute("SELECT 1 FROM coupon_redemptions WHERE coupon_id=? AND status='APPLIED'", (coupon_input["coupon_id"],)).fetchone():
                raise OrderConflict("COUPON_NOT_REDEEMABLE")
            bound = conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (coupon_input.get("coupon_id"),)).fetchone()
            if bound:
                if bound["status"] != "ISSUED" or parse_time(bound["expires_at"]) < parse_time(payload["ordered_at"]):
                    raise OrderConflict("COUPON_NOT_REDEEMABLE")
                coupon = dict(coupon_input)
                coupon["campaign_id"] = bound["campaign_id"]
                coupon["discount_amount"] = bound["discount_amount"]
            else:
                coupon = coupon_input
            campaign = None
            if coupon.get("campaign_id"):
                campaign = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (coupon["campaign_id"],)).fetchone()
                if campaign is None:
                    raise OrderConflict("CAMPAIGN_NOT_FOUND")
                campaign_payload = json.loads(campaign["payload_json"])
                if parse_time(campaign_payload["effective_from"]) > parse_time(payload["ordered_at"]) or (campaign_payload.get("effective_to") and parse_time(campaign_payload["effective_to"]) < parse_time(payload["ordered_at"])):
                    raise OrderConflict("CAMPAIGN_INACTIVE")
                discount = decimal_value(coupon.get("discount_amount", "0"), "discount_amount")
                if decimal_value(payload["customer_paid"]) + discount < decimal_value(campaign_payload.get("min_order_amount", "0")):
                    raise OrderConflict("CAMPAIGN_MIN_ORDER_NOT_MET")
            else:
                campaign_payload = {}
                discount = decimal_value(coupon.get("discount_amount", "0"), "discount_amount")
            if bound:
                ratios = {key: rate(campaign_payload[key]) for key in ("platform_ratio", "agent_ratio", "merchant_ratio")}
            else:
                ratios = {key: rate(coupon.get(key, campaign_payload.get(key, "0"))) for key in ("platform_ratio", "agent_ratio", "merchant_ratio")}
                if "agent_ratio" not in coupon and not campaign_payload:
                    ratios["agent_ratio"] = ZERO
                if sum(ratios.values(), ZERO) != 1:
                    raise MoneyError("invalid coupon ratios")
            allowed = coupon.get("allowed_categories", campaign_payload.get("allowed_categories"))
            eligible = [line for line in payload["lines"] if not allowed or line.get("category") in allowed]
            eligible_total = sum((decimal_value(line["unit_price"]) * int(line["qty"]) - decimal_value(line.get("_merchant_discount", "0")) for line in eligible), ZERO)
            if discount > eligible_total or discount <= 0:
                raise OrderConflict("INVALID_COUPON_AMOUNT")
            budget = quantize(discount * (ratios["platform_ratio"] + ratios["agent_ratio"]), decimals)
            if campaign:
                remaining = Decimal(campaign["budget_cap"]) - Decimal(campaign["budget_used"])
                if budget > remaining:
                    raise OrderConflict("CAMPAIGN_BUDGET_EXHAUSTED")
            merchant_discount = quantize(discount * ratios["merchant_ratio"], decimals)
            allocated = ZERO
            for index, line in enumerate(eligible):
                original = decimal_value(line["unit_price"]) * int(line["qty"])
                if index == len(eligible) - 1:
                    share = merchant_discount - allocated
                else:
                    share = quantize(merchant_discount * original / sum((decimal_value(x["unit_price"]) * int(x["qty"]) for x in eligible), ZERO), decimals)
                    allocated += share
                line["_merchant_discount"] = money(decimal_value(line.get("_merchant_discount", "0")) + share, decimals)
            if bound:
                conn.execute("UPDATE coupons SET status='USED' WHERE coupon_id=? AND status='ISSUED'", (coupon_input["coupon_id"],))
                if conn.total_changes < 0:
                    raise OrderConflict("COUPON_NOT_REDEEMABLE")
            if campaign:
                conn.execute("UPDATE campaigns SET budget_used=? WHERE campaign_id=?",
                             (money(Decimal(campaign["budget_used"]) + budget, decimals), coupon["campaign_id"]))
            conn.execute("INSERT INTO coupon_redemptions(coupon_id,order_id,campaign_id,budget_amount,discount_amount,status,recorded_at,released_recorded_at) VALUES (?,?,?,?,?,'APPLIED',?,NULL)",
                         (coupon_input.get("coupon_id") or f"AUTO:{payload['order_id']}:{len(payload.get('_coupon_index', []))}", payload["order_id"],
                          coupon.get("campaign_id"), money(budget, decimals), money(discount, decimals), payload["recorded_at"]))
            payload.setdefault("_coupon_index", []).append(coupon_input.get("coupon_id"))

    def _effective_net_goods(self, order: dict, lines: list, inclusive: bool, calculated: Decimal, rule: dict) -> Decimal:
        if (rule.get("ext_config") or {}).get("commission_base_mode") != "GROSS_EX_TAX":
            return calculated
        decimals = int(rule["currency_decimals"])
        default_rate = rate(rule.get("default_tax_rate", "0"))
        total = ZERO
        for line in order["lines"]:
            gross = decimal_value(line["unit_price"]) * int(line["qty"])
            if inclusive:
                r = rate((rule.get("category_tax_rates") or {}).get(line.get("category"), default_rate))
                gross -= quantize(gross * r / (1 + r), decimals)
            total += gross
        return quantize(total, decimals)

    def _progressive_commission(self, tiers: list, previous: Decimal, current: Decimal):
        platform = ZERO
        agent = ZERO
        end = previous + current
        for tier in sorted(tiers, key=lambda item: decimal_value(item.get("min_gmv", "0"))):
            low = decimal_value(tier.get("min_gmv", "0"))
            high = decimal_value(tier["max_gmv"]) if tier.get("max_gmv") is not None else None
            start = max(previous, low)
            stop = end if high is None else min(end, high)
            if stop > start:
                portion = stop - start
                platform += portion * rate(tier["platform_rate"])
                agent += portion * rate(tier["agent_rate"])
        return platform, agent

    def _commission_amounts(self, conn, order_row, net_goods: Decimal, rule: dict, occurred_at: str):
        month = occurred_at[:7]
        rows = conn.execute("""SELECT net_goods,refund_base_total FROM orders WHERE merchant_id=? AND status='COMPLETED'
            AND substr(occurred_at,1,7)=? AND occurred_at<=? AND order_id<>? ORDER BY occurred_at,order_id""",
            (order_row["merchant_id"], month, occurred_at, order_row["order_id"])).fetchall()
        previous = sum((Decimal(row["net_goods"] or "0") - Decimal(row["refund_base_total"] or "0") for row in rows), ZERO)
        platform, agent = self._progressive_commission(rule.get("commission_tiers", []), previous, net_goods)
        return quantize(platform, order_row["decimals"]), quantize(agent, order_row["decimals"])

    def _account_totals(self, conn, entity_id: str, currency: str):
        names = ("pending", "settled", "frozen", "debt", "withdrawn", "pending_withdrawal")
        totals = {name: ZERO for name in names}
        for table in ("account_entries", "account_events"):
            for row in conn.execute(f"SELECT * FROM {table} WHERE entity_id=? AND currency=?", (entity_id, currency)).fetchall():
                for name in names:
                    totals[name] += Decimal(row[f"{name}_delta"])
        totals["available"] = max(ZERO, totals["settled"] - totals["frozen"] - totals["withdrawn"] - totals["pending_withdrawal"])
        return totals

    def _account_event(self, conn, event_id: str, entity_id: str, order_id: str | None, currency: str,
                       decimals: int, entry_type: str, occurred_at: str, recorded_at: str, **deltas):
        values = {name: money(deltas.get(name, ZERO), decimals) for name in
                  ("pending", "settled", "frozen", "debt", "withdrawn", "pending_withdrawal")}
        conn.execute("""INSERT INTO account_events(event_id,entity_id,order_id,currency,decimals,entry_type,
            pending_delta,settled_delta,frozen_delta,debt_delta,withdrawn_delta,pending_withdrawal_delta,occurred_at,recorded_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (event_id, entity_id, order_id, currency, decimals, entry_type, values["pending"], values["settled"],
             values["frozen"], values["debt"], values["withdrawn"], values["pending_withdrawal"], occurred_at, recorded_at))

    def _apply_released_delta(self, conn, event_id: str, entity_id: str, order_id: str | None, currency: str,
                              decimals: int, amount: Decimal, entry_type: str, occurred_at: str, recorded_at: str) -> Decimal:
        before = self._account_totals(conn, entity_id, currency)
        debt_delta = ZERO
        if amount < 0:
            debt_delta = max(ZERO, -amount - before["available"])
        elif amount > 0 and before["debt"] > 0:
            debt_delta = -min(before["debt"], amount)
        self._account_event(conn, event_id, entity_id, order_id, currency, decimals, entry_type,
                            occurred_at, recorded_at, settled=amount, debt=debt_delta)
        return debt_delta

    def _release_account(self, conn, order_row, entity_id: str, amount: str, payload: dict) -> None:
        super()._release_account(conn, order_row, entity_id, amount, payload)
        value = Decimal(amount)
        if value > 0:
            totals = self._account_totals(conn, entity_id, order_row["currency"])
            repayment = min(totals["debt"], value)
            if repayment > 0:
                self._account_event(conn, f"RELEASE_DEBT:{order_row['release_id']}:{order_row['order_id']}:{entity_id}",
                                    entity_id, order_row["order_id"], order_row["currency"], order_row["decimals"],
                                    "DEBT_REPAYMENT", payload["release_until"], payload["recorded_at"], debt=-repayment)

    def _journal(self, conn, event_id: str, reference_id: str, order_id: str | None, entry_type: str,
                 currency: str, decimals: int, merchant_id: str | None, agent_id: str | None, rider_id: str | None,
                 deltas: dict, occurred_at: str, recorded_at: str, explanation: str):
        keys = ("merchant", "platform", "agent", "rider", "tax", "customer")
        vals = {key: money(deltas.get(key, ZERO), decimals) for key in keys}
        conn.execute("""INSERT INTO journal_entries(event_id,reference_id,order_id,entry_type,period,currency,decimals,
            merchant_id,agent_id,rider_id,merchant_delta,platform_delta,agent_delta,rider_delta,tax_delta,customer_cash_delta,
            occurred_at,recorded_at,explanation) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (event_id, reference_id, order_id, entry_type, occurred_at[:7], currency, decimals, merchant_id, agent_id, rider_id,
             vals["merchant"], vals["platform"], vals["agent"], vals["rider"], vals["tax"], vals["customer"],
             occurred_at, recorded_at, explanation))

    def _update_order_splits(self, conn, order_row, deltas: dict, tax_changes: dict | None = None):
        splits = json.loads(order_row["splits_json"])
        key_map = {"merchant": "merchant_net", "platform": "platform_net", "agent": "agent_net", "rider": "rider_net", "tax": "tax_amount", "customer": "customer_paid"}
        for key, target in key_map.items():
            splits[target] = money(Decimal(splits[target]) + deltas.get(key, ZERO), order_row["decimals"])
        conn.execute("UPDATE orders SET splits_json=? WHERE order_id=?", (json.dumps(splits), order_row["order_id"]))
        if tax_changes:
            taxes = json.loads(order_row["tax_json"] or "{}")
            for category, change in tax_changes.items():
                taxes[category] = money(Decimal(taxes.get(category, "0")) + change, order_row["decimals"])
            conn.execute("UPDATE orders SET tax_json=? WHERE order_id=?", (json.dumps(taxes), order_row["order_id"]))

    def _apply_party_deltas(self, conn, order_row, event_id: str, entry_type: str, deltas: dict,
                            occurred_at: str, recorded_at: str, pending: bool | None = None):
        is_pending = order_row["funds_stage"] == "PENDING" if pending is None else pending
        for key, entity in (("merchant", order_row["merchant_id"]), ("agent", order_row["agent_id"]), ("rider", order_row["rider_id"])):
            amount = deltas.get(key, ZERO)
            if amount == 0:
                continue
            if is_pending:
                self._account_event(conn, f"{event_id}:{key}", entity, order_row["order_id"], order_row["currency"],
                                    order_row["decimals"], entry_type, occurred_at, recorded_at, pending=amount)
            else:
                self._apply_released_delta(conn, f"{event_id}:{key}", entity, order_row["order_id"], order_row["currency"],
                                           order_row["decimals"], amount, entry_type, occurred_at, recorded_at)

    def _after_order_settled(self, conn, order_id: str, status: str) -> None:
        if status == "COMPLETED":
            pending = conn.execute("SELECT * FROM refunds WHERE order_id=? AND status='PENDING_ORDER' ORDER BY refunded_at,rowid", (order_id,)).fetchall()
            for refund in pending:
                self._apply_refund(conn, refund)
        else:
            row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            payload = json.loads(conn.execute("SELECT payload_json FROM order_events WHERE order_id=? AND event_type='CANCEL' ORDER BY rowid DESC LIMIT 1", (order_id,)).fetchone()["payload_json"])
            if payload["stage"] == "BEFORE_ACCEPT" or payload["fault_party"] == "PLATFORM":
                redemptions = conn.execute("SELECT * FROM coupon_redemptions WHERE order_id=? AND status='APPLIED'", (order_id,)).fetchall()
                for redemption in redemptions:
                    conn.execute("UPDATE coupon_redemptions SET status='RELEASED',released_recorded_at=? WHERE coupon_id=? AND status='APPLIED'",
                                 (payload["recorded_at"], redemption["coupon_id"]))
                    if redemption["campaign_id"]:
                        campaign = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (redemption["campaign_id"],)).fetchone()
                        decimals = 0 if campaign["currency"] == "JPY" else 2
                        conn.execute("UPDATE campaigns SET budget_used=? WHERE campaign_id=?",
                                     (money(Decimal(campaign["budget_used"]) - Decimal(redemption["budget_amount"]), decimals), redemption["campaign_id"]))
                    conn.execute("UPDATE coupons SET status='ISSUED' WHERE coupon_id=?", (redemption["coupon_id"],))

    def refund_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        if payload.get("reason") not in {"ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"}:
            return error(400, "INVALID_REASON")
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT status FROM refunds WHERE refund_id=? OR event_id=?", (payload["refund_id"], payload["event_id"])).fetchone()
            if existing:
                return 200, {"ok": True, "refund_id": payload["refund_id"], "order_id": order_id, "duplicate": True, "status": existing["status"]}
            order = conn.execute("SELECT status FROM orders WHERE order_id=?", (order_id,)).fetchone()
            status = "APPLIED" if order and order["status"] == "COMPLETED" else "PENDING_ORDER"
            conn.execute("""INSERT INTO refunds(refund_id,event_id,order_id,reason,payload_json,status,refunded_at,recorded_at)
                            VALUES (?,?,?,?,?,?,?,?)""",
                         (payload["refund_id"], payload["event_id"], order_id, payload["reason"], json.dumps(payload, separators=(",", ":")),
                          "APPLYING" if status == "APPLIED" else status, payload["refunded_at"], payload["recorded_at"]))
            if status == "PENDING_ORDER":
                return 202, {"ok": True, "refund_id": payload["refund_id"], "order_id": order_id, "duplicate": False, "status": status}
            try:
                self._apply_refund(conn, conn.execute("SELECT * FROM refunds WHERE refund_id=?", (payload["refund_id"],)).fetchone())
            except OrderConflict as exc:
                conn.rollback()
                return error(409, str(exc))
            except (MoneyError, KeyError, ValueError):
                conn.rollback()
                return error(400, "INVALID_REFUND")
            check_stage_fault("FAIL_MID_REFUND")
        return 200, {"ok": True, "refund_id": payload["refund_id"], "order_id": order_id, "duplicate": False, "status": "APPLIED"}

    def _apply_refund(self, conn, refund):
        order_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (refund["order_id"],)).fetchone()
        if order_row is None or order_row["status"] != "COMPLETED":
            raise OrderConflict("ORDER_NOT_COMPLETED")
        if refund["status"] == "APPLIED":
            return
        payload = json.loads(refund["payload_json"])
        decimals = order_row["decimals"]
        total = quantize(decimal_value(payload["total_refund_to_customer"]), decimals)
        original = json.loads(order_row["original_splits_json"] or order_row["splits_json"])
        if Decimal(order_row["refunded_customer_total"] or "0") + total > Decimal(original["customer_paid"]):
            raise OrderConflict("REFUND_EXCEEDS_ORDER")
        deltas = {key: ZERO for key in ("merchant", "platform", "agent", "rider", "tax", "customer")}
        deltas["customer"] = -total
        tax_changes = {}
        items_total = ZERO
        delivery = ZERO
        tax_refund = ZERO
        platform_commission = ZERO
        agent_commission = ZERO
        base_amount = ZERO
        line_amounts = {}
        if refund["reason"] == "GOODWILL":
            deltas["platform"] = -total
        else:
            order = json.loads(order_row["payload_json"])
            rule = json.loads(order_row["rule_json"])
            tax_rows, _, inclusive = self._tax_lines(order, rule, decimals, Decimal("1"))
            gross_by_line = {line["line_id"]: row["gross"] for line, row in zip(order["lines"], tax_rows)}
            tax_by_line = {line["line_id"]: row["tax"] for line, row in zip(order["lines"], tax_rows)}
            category_by_line = {line["line_id"]: line.get("category", "DEFAULT") for line in order["lines"]}
            previous_lines = {}
            for old in conn.execute("SELECT line_amounts_json FROM refunds WHERE order_id=? AND status='APPLIED'", (order_row["order_id"],)).fetchall():
                for line_id, value in json.loads(old["line_amounts_json"] or "{}").items():
                    previous_lines[line_id] = previous_lines.get(line_id, ZERO) + Decimal(value)
            requested = payload.get("line_refunds") or []
            if requested:
                for item in requested:
                    line_id = item["line_id"]
                    amount = quantize(decimal_value(item["refund_amount"]), decimals)
                    if line_id not in gross_by_line or amount < 0 or previous_lines.get(line_id, ZERO) + amount > gross_by_line[line_id]:
                        raise OrderConflict("LINE_OVER_REFUND")
                    line_amounts[line_id] = line_amounts.get(line_id, ZERO) + amount
            else:
                requested_total = quantize(decimal_value(payload.get("refund_items_amount") or "0"), decimals)
                remaining = {line_id: gross - previous_lines.get(line_id, ZERO) for line_id, gross in gross_by_line.items()}
                if requested_total > sum(remaining.values(), ZERO):
                    raise OrderConflict("ITEMS_OVER_REFUND")
                allocated = ZERO
                remaining_total = sum(remaining.values(), ZERO)
                ids = list(remaining)
                for index, line_id in enumerate(ids):
                    amount = requested_total - allocated if index == len(ids) - 1 else quantize(requested_total * remaining[line_id] / remaining_total, decimals) if remaining_total else ZERO
                    allocated += amount
                    if amount:
                        line_amounts[line_id] = amount
            items_total = sum(line_amounts.values(), ZERO)
            explicit_tax = payload.get("refund_tax_amount")
            tax_target = quantize(decimal_value(explicit_tax), decimals) if explicit_tax is not None else None
            calculated_tax = ZERO
            for index, (line_id, amount) in enumerate(line_amounts.items()):
                if tax_target is not None and index == len(line_amounts) - 1:
                    line_tax = tax_target - calculated_tax
                else:
                    line_tax = quantize(tax_by_line[line_id] * amount / gross_by_line[line_id], decimals) if gross_by_line[line_id] else ZERO
                calculated_tax += line_tax
                category = category_by_line[line_id]
                tax_changes[category] = tax_changes.get(category, ZERO) - line_tax
            tax_refund = calculated_tax
            total_goods = sum(gross_by_line.values(), ZERO)
            previous_items = Decimal(order_row["refunded_items_total"] or "0")
            cumulative_items = previous_items + items_total
            if cumulative_items == total_goods and total_goods > 0:
                prior_tax = Decimal(order_row["refunded_tax_total"] or "0")
                tax_refund = Decimal(original["tax_amount"]) - prior_tax
                difference = tax_refund - calculated_tax
                if tax_changes:
                    last_category = next(reversed(tax_changes))
                    tax_changes[last_category] -= difference
                calculated_tax = tax_refund
            commission = json.loads(order_row["commission_json"] or '{"platform":"0","agent":"0"}')
            prior_p = sum((Decimal(row["platform_commission"]) for row in conn.execute("SELECT platform_commission FROM refunds WHERE order_id=? AND status='APPLIED'", (order_row["order_id"],)).fetchall()), ZERO)
            prior_a = sum((Decimal(row["agent_commission"]) for row in conn.execute("SELECT agent_commission FROM refunds WHERE order_id=? AND status='APPLIED'", (order_row["order_id"],)).fetchall()), ZERO)
            target_p = quantize(Decimal(commission["platform"]) * cumulative_items / total_goods, decimals) if total_goods else ZERO
            target_a = quantize(Decimal(commission["agent"]) * cumulative_items / total_goods, decimals) if total_goods else ZERO
            platform_commission = target_p - prior_p
            agent_commission = target_a - prior_a
            deltas["tax"] = -tax_refund
            deltas["platform"] = -platform_commission
            deltas["agent"] = -agent_commission
            goods_customer = items_total + (tax_refund if not inclusive else ZERO)
            deltas["merchant"] = -goods_customer - deltas["platform"] - deltas["agent"] - deltas["tax"]
            previous_base = Decimal(order_row["refund_base_total"] or "0")
            target_base = quantize(Decimal(order_row["net_goods"] or "0") * cumulative_items / total_goods, decimals) if total_goods else ZERO
            base_amount = target_base - previous_base
            delivery = quantize(decimal_value(payload.get("refund_delivery_amount") or "0"), decimals)
            previous_delivery = Decimal(order_row["refunded_delivery_total"] or "0")
            if previous_delivery + delivery > Decimal(order["delivery_pricing"].get("customer_delivery_fee", "0")):
                raise OrderConflict("DELIVERY_OVER_REFUND")
            if delivery:
                customer_delivery = Decimal(order["delivery_pricing"].get("customer_delivery_fee", "0"))
                if refund["reason"] == "ORDER_ABORTED":
                    prior_rider_claw = -sum((Decimal(json.loads(row["deltas_json"])["rider"]) for row in conn.execute("SELECT deltas_json FROM refunds WHERE order_id=? AND status='APPLIED' AND reason='ORDER_ABORTED'", (order_row["order_id"],)).fetchall()), ZERO)
                    target_rider = quantize(Decimal(original["rider_net"]) * (previous_delivery + delivery) / customer_delivery, decimals) if customer_delivery else ZERO
                    rider_claw = target_rider - prior_rider_claw
                    deltas["rider"] = -rider_claw
                    deltas["platform"] += -delivery - deltas["rider"]
                else:
                    deltas["merchant"] -= delivery
            expected = items_total + delivery + (tax_refund if not inclusive else ZERO)
            if total != expected:
                raise MoneyError("refund total mismatch")
        event_id = f"REFUND:{refund['refund_id']}"
        self._apply_party_deltas(conn, order_row, event_id, "REFUND", deltas, refund["refunded_at"], refund["recorded_at"])
        self._journal(conn, event_id, refund["refund_id"], order_row["order_id"], "REFUND", order_row["currency"], decimals,
                      order_row["merchant_id"], order_row["agent_id"], order_row["rider_id"], deltas,
                      refund["refunded_at"], refund["recorded_at"], f"{refund['reason']} customer refund")
        self._update_order_splits(conn, order_row, deltas, tax_changes)
        conn.execute("""UPDATE orders SET refunded_items_total=?,refunded_delivery_total=?,refunded_tax_total=?,
            refunded_customer_total=?,refund_base_total=? WHERE order_id=?""",
            (money(Decimal(order_row["refunded_items_total"] or "0") + items_total, decimals),
             money(Decimal(order_row["refunded_delivery_total"] or "0") + delivery, decimals),
             money(Decimal(order_row["refunded_tax_total"] or "0") + tax_refund, decimals),
             money(Decimal(order_row["refunded_customer_total"] or "0") + total, decimals),
             money(Decimal(order_row["refund_base_total"] or "0") + base_amount, decimals), order_row["order_id"]))
        conn.execute("""UPDATE refunds SET status='APPLIED',items_amount=?,delivery_amount=?,tax_amount=?,
            platform_commission=?,agent_commission=?,base_amount=?,deltas_json=?,line_amounts_json=?,tax_breakdown_json=? WHERE refund_id=?""",
            (money(items_total, decimals), money(delivery, decimals), money(tax_refund, decimals), money(platform_commission, decimals),
             money(agent_commission, decimals), money(base_amount, decimals), json.dumps({k: money(v, decimals) for k, v in deltas.items()}),
             json.dumps({k: money(v, decimals) for k, v in line_amounts.items()}),
             json.dumps({k: money(v, decimals) for k, v in tax_changes.items()}), refund["refund_id"]))
        check_stage_fault("FAIL_MID_REFUND")

    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with closing(self.db.connect()) as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                return error(404, "NOT_FOUND")
            if not self._authorized(conn, get_actor_id(), order["store_id"]):
                return error(403, "FORBIDDEN")
            sql = "SELECT * FROM refunds WHERE order_id=?"
            params = [order_id]
            if query.get("as_of"):
                sql += " AND recorded_at<=?"
                params.append(query["as_of"])
            rows = conn.execute(sql + " ORDER BY refunded_at,rowid", params).fetchall()
            refunded_total = sum((-Decimal(json.loads(row["deltas_json"])["customer"]) for row in rows if row["status"] == "APPLIED"), ZERO)
            return 200, {"ok": True, "order_id": order_id, "refund_count": len(rows), "refunded_total": money(refunded_total, order["decimals"]),
                         "refunds": [{"refund_id": row["refund_id"], "reason": row["reason"],
                                      "total_refund_to_customer": money(-Decimal(json.loads(row["deltas_json"])["customer"]), order["decimals"]) if row["status"] == "APPLIED" else json.loads(row["payload_json"])["total_refund_to_customer"],
                                      "status": row["status"], "refunded_at": row["refunded_at"]} for row in rows]}

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM delivery_adjustments WHERE adjustment_id=?", (payload["adjustment_id"],)).fetchone():
                return 200, {"ok": True, "adjustment_id": payload["adjustment_id"], "order_id": order_id}
            order = conn.execute("SELECT * FROM orders WHERE order_id=? AND status='COMPLETED'", (order_id,)).fetchone()
            if order is None:
                return error(409, "ORDER_NOT_COMPLETED")
            amount = quantize(decimal_value(payload["extra_rider_payout"]), order["decimals"])
            platform_share = rate(payload["platform_share_ratio"])
            agent_share = rate(payload["agent_share_ratio"])
            if platform_share + agent_share != 1:
                return error(400, "INVALID_RATIOS")
            deltas = {"rider": amount, "platform": -quantize(amount * platform_share, order["decimals"])}
            deltas["agent"] = -amount - deltas["platform"]
            event_id = f"DELIVERY:{payload['adjustment_id']}"
            self._apply_party_deltas(conn, order, event_id, "DELIVERY_ADJUSTMENT", deltas, payload["occurred_at"], payload["recorded_at"])
            self._journal(conn, event_id, payload["adjustment_id"], order_id, "DELIVERY_ADJUSTMENT", order["currency"], order["decimals"],
                          order["merchant_id"], order["agent_id"], order["rider_id"], deltas, payload["occurred_at"], payload["recorded_at"], payload.get("reason", "Rider delivery adjustment"))
            self._update_order_splits(conn, order, deltas)
            conn.execute("INSERT INTO delivery_adjustments VALUES (?,?,?,?,?,?)",
                         (payload["adjustment_id"], order_id, money(amount, order["decimals"]), json.dumps({k: money(v, order["decimals"]) for k, v in deltas.items()}), payload["occurred_at"], payload["recorded_at"]))
        return 200, {"ok": True, "adjustment_id": payload["adjustment_id"], "order_id": order_id}

    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT status,freeze_amount FROM disputes WHERE dispute_id=?", (payload["dispute_id"],)).fetchone()
            if existing:
                return 200, {"ok": True, "dispute_id": payload["dispute_id"], "status": existing["status"], "frozen_amount": existing["freeze_amount"]}
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (payload["order_id"],)).fetchone()
            if order is None or order["merchant_id"] != payload["merchant_id"]:
                return error(404, "ORDER_NOT_FOUND")
            amount = quantize(decimal_value(payload["freeze_amount"]), order["decimals"])
            conn.execute("""INSERT INTO disputes(dispute_id,order_id,merchant_id,agent_id,currency,decimals,freeze_amount,frozen_amount,status,payload_json,opened_at,recorded_at)
                            VALUES (?,?,?,?,?,?,?,?,'OPEN',?,?,?)""",
                         (payload["dispute_id"], payload["order_id"], payload["merchant_id"], order["agent_id"], payload["currency"], order["decimals"],
                          money(amount, order["decimals"]), money(amount, order["decimals"]), json.dumps(payload), payload["opened_at"], payload["recorded_at"]))
            self._account_event(conn, f"DISPUTE_OPEN:{payload['dispute_id']}", payload["merchant_id"], payload["order_id"], payload["currency"],
                                order["decimals"], "DISPUTE_FREEZE", payload["opened_at"], payload["recorded_at"], frozen=amount)
        return 200, {"ok": True, "dispute_id": payload["dispute_id"], "status": "OPEN", "frozen_amount": money(amount, order["decimals"])}

    def _before_resolve_dispute(self, conn, dispute, payload: dict) -> None:
        return None

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        if payload.get("verdict") not in {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}:
            return error(400, "INVALID_VERDICT")
        with self.db.transaction() as conn:
            dispute = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if dispute is None:
                return error(404, "NOT_FOUND")
            if dispute["status"] == "RESOLVED":
                return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": dispute["verdict"]}
            self._before_resolve_dispute(conn, dispute, payload)
            dispute = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            decimals = dispute["decimals"]
            penalty = quantize(decimal_value(payload.get("penalty_total", "0")), decimals)
            deltas = {"merchant": ZERO, "agent": ZERO, "platform": ZERO}
            if payload["verdict"] == "MERCHANT_PENALTY":
                deltas["merchant"] = -penalty
                deltas["platform"] = penalty
            elif payload["verdict"] == "SPLIT_LIABILITY":
                merchant = quantize(penalty * rate(payload["merchant_penalty_ratio"]), decimals)
                deltas["merchant"] = -merchant
                deltas["agent"] = -(penalty - merchant)
                deltas["platform"] = penalty
            self._account_event(conn, f"DISPUTE_UNFREEZE:{dispute_id}", dispute["merchant_id"], dispute["order_id"], dispute["currency"],
                                decimals, "DISPUTE_UNFREEZE", payload["occurred_at"], payload["recorded_at"], frozen=-Decimal(dispute["frozen_amount"]))
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (dispute["order_id"],)).fetchone()
            for key, entity in (("merchant", dispute["merchant_id"]), ("agent", dispute["agent_id"])):
                if deltas[key]:
                    self._apply_released_delta(conn, f"DISPUTE:{dispute_id}:{key}", entity, dispute["order_id"], dispute["currency"], decimals,
                                               deltas[key], "DISPUTE_PENALTY", payload["occurred_at"], payload["recorded_at"])
            self._journal(conn, f"DISPUTE:{dispute_id}", dispute_id, dispute["order_id"], "DISPUTE_PENALTY", dispute["currency"], decimals,
                          dispute["merchant_id"], dispute["agent_id"], order["rider_id"], deltas, payload["occurred_at"], payload["recorded_at"], f"Dispute verdict {payload['verdict']}")
            conn.execute("UPDATE disputes SET status='RESOLVED',verdict=?,frozen_amount='0',penalty_total=?,resolved_at=?,resolution_recorded_at=? WHERE dispute_id=?",
                         (payload["verdict"], money(penalty, decimals), payload["occurred_at"], payload["recorded_at"], dispute_id))
        return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": payload["verdict"]}

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with closing(self.db.connect()) as conn:
            row = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if row is None:
                return error(404, "NOT_FOUND")
            if not self._authorized(conn, get_actor_id(), row["merchant_id"]):
                return error(403, "FORBIDDEN")
            as_of = query.get("as_of")
            resolved = row["status"] == "RESOLVED" and (not as_of or row["resolution_recorded_at"] <= as_of)
            return 200, {"ok": True, "dispute_id": dispute_id, "order_id": row["order_id"], "merchant_id": row["merchant_id"],
                         "currency": row["currency"], "status": "RESOLVED" if resolved else "OPEN", "verdict": row["verdict"] if resolved else None,
                         "frozen_amount": money(0 if resolved else Decimal(row["freeze_amount"]), row["decimals"]),
                         "penalty_total": money(Decimal(row["penalty_total"]) if resolved else ZERO, row["decimals"])}

    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT total_charged,debt_incurred FROM value_added_charges WHERE charge_id=?", (payload["charge_id"],)).fetchone()
            if existing:
                return 200, {"ok": True, "charge_id": payload["charge_id"], "total_charged": existing["total_charged"], "debt_incurred": existing["debt_incurred"]}
            merchant = conn.execute("SELECT parent_id FROM org_nodes WHERE node_id=? AND node_type='MERCHANT'", (payload["merchant_id"],)).fetchone()
            if merchant is None:
                return error(404, "MERCHANT_NOT_FOUND")
            decimals = self._currency_decimals(conn, payload["currency"], payload["country"])
            amount = quantize(decimal_value(payload["amount_ex_tax"]), decimals)
            tax = quantize(amount * rate(payload["tax_rate"]), decimals)
            total = amount + tax
            debt = self._apply_released_delta(conn, f"VAS:{payload['charge_id']}:merchant", payload["merchant_id"], None, payload["currency"],
                                              decimals, -total, "VALUE_ADDED_CHARGE", payload["occurred_at"], payload["recorded_at"])
            deltas = {"merchant": -total, "platform": amount, "tax": tax}
            self._journal(conn, f"VAS:{payload['charge_id']}", payload["charge_id"], None, "VALUE_ADDED_CHARGE", payload["currency"], decimals,
                          payload["merchant_id"], merchant["parent_id"], None, deltas, payload["occurred_at"], payload["recorded_at"], f"Value added service {payload['service_type']}")
            conn.execute("INSERT INTO value_added_charges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (payload["charge_id"], payload["merchant_id"], merchant["parent_id"], payload["country"], payload["currency"], decimals,
                          payload["service_type"], money(amount, decimals), money(tax, decimals), money(total, decimals), money(debt, decimals),
                          payload["occurred_at"], payload["recorded_at"]))
        return 200, {"ok": True, "charge_id": payload["charge_id"], "total_charged": money(total, decimals), "debt_incurred": money(debt, decimals)}

    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM clawbacks WHERE clawback_id=?", (payload["clawback_id"],)).fetchone()
            if existing:
                return 200, {"ok": True, "clawback_id": payload["clawback_id"], "merchant_id": payload["merchant_id"],
                             "recovered_amount": existing["recovered_amount"], "remaining_debt": existing["remaining_debt"]}
            totals = self._account_totals(conn, payload["merchant_id"], payload["currency"])
            initial_debt = totals["debt"]
            decimals = self._currency_decimals(conn, payload["currency"])
            if initial_debt > 0 and totals["available"] > 0:
                repayment = min(initial_debt, totals["available"])
                self._account_event(conn, f"CLAWBACK:{payload['clawback_id']}:available", payload["merchant_id"], None,
                                    payload["currency"], decimals, "DEBT_REPAYMENT", payload["recorded_at"], payload["recorded_at"], debt=-repayment)
            rows = conn.execute("SELECT * FROM orders WHERE merchant_id=? AND currency=? AND funds_stage='PENDING' ORDER BY occurred_at,order_id",
                                (payload["merchant_id"], payload["currency"])).fetchall()
            for order in rows:
                if parse_time(order["occurred_at"]) .timestamp() + order["settlement_delay_days"] * 86400 > parse_time(payload["recorded_at"]).timestamp():
                    continue
                splits = json.loads(order["splits_json"])
                conn.execute("UPDATE orders SET funds_stage='RELEASED',release_id=?,release_recorded_at=? WHERE order_id=?",
                             (payload["clawback_id"], payload["recorded_at"], order["order_id"]))
                release_payload = {"release_id": payload["clawback_id"], "release_until": payload["recorded_at"], "recorded_at": payload["recorded_at"]}
                for entity, key in ((order["merchant_id"], "merchant_net"), (order["agent_id"], "agent_net"), (order["rider_id"], "rider_net")):
                    self._release_account(conn, dict(order, release_id=payload["clawback_id"]), entity, splits[key], release_payload)
            after = self._account_totals(conn, payload["merchant_id"], payload["currency"])
            remaining = after["debt"]
            recovered = initial_debt - remaining
            conn.execute("INSERT INTO clawbacks VALUES (?,?,?,?,?,?)",
                         (payload["clawback_id"], payload["merchant_id"], payload["currency"], money(recovered, decimals), money(remaining, decimals), payload["recorded_at"]))
        return 200, {"ok": True, "clawback_id": payload["clawback_id"], "merchant_id": payload["merchant_id"],
                     "recovered_amount": money(recovered, decimals), "remaining_debt": money(remaining, decimals)}

    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT response_json FROM bracket_settlements WHERE settlement_id=?", (payload["settlement_id"],)).fetchone()
            if existing:
                return 200, json.loads(existing["response_json"])
            merchants = conn.execute("SELECT DISTINCT merchant_id FROM orders WHERE country=? AND status='COMPLETED' AND substr(occurred_at,1,7)=?",
                                     (payload["country"], payload["period"])).fetchall()
            adjustments = []
            for merchant_row in merchants:
                merchant_id = merchant_row["merchant_id"]
                orders = conn.execute("SELECT * FROM orders WHERE merchant_id=? AND status='COMPLETED' AND substr(occurred_at,1,7)=? ORDER BY occurred_at,order_id",
                                      (merchant_id, payload["period"])).fetchall()
                previous = ZERO
                target_p = ZERO
                target_a = ZERO
                original_p = ZERO
                original_a = ZERO
                refunded_p = ZERO
                refunded_a = ZERO
                currency = orders[0]["currency"]
                decimals = orders[0]["decimals"]
                agent_id = orders[0]["agent_id"]
                for order in orders:
                    effective = Decimal(order["net_goods"] or "0") - Decimal(order["refund_base_total"] or "0")
                    rule = json.loads(order["rule_json"])
                    p, a = self._progressive_commission(rule.get("commission_tiers", []), previous, effective)
                    target_p += p
                    target_a += a
                    previous += effective
                    commission = json.loads(order["commission_json"] or '{"platform":"0","agent":"0"}')
                    original_p += Decimal(commission["platform"])
                    original_a += Decimal(commission["agent"])
                refund_rows = conn.execute("""SELECT r.platform_commission,r.agent_commission FROM refunds r JOIN orders o ON o.order_id=r.order_id
                    WHERE o.merchant_id=? AND substr(o.occurred_at,1,7)=? AND r.status='APPLIED'""", (merchant_id, payload["period"])).fetchall()
                refunded_p = sum((Decimal(row["platform_commission"]) for row in refund_rows), ZERO)
                refunded_a = sum((Decimal(row["agent_commission"]) for row in refund_rows), ZERO)
                prior_result = conn.execute("SELECT * FROM bracket_results WHERE merchant_id=? AND period=?", (merchant_id, payload["period"])).fetchone()
                prior_adjust_p = Decimal(prior_result["platform_commission"]) if prior_result else ZERO
                prior_adjust_a = Decimal(prior_result["agent_commission"]) if prior_result else ZERO
                actual_p = original_p - refunded_p + prior_adjust_p
                actual_a = original_a - refunded_a + prior_adjust_a
                delta_p = quantize(target_p - actual_p, decimals)
                delta_a = quantize(target_a - actual_a, decimals)
                new_adjust_p = prior_adjust_p + delta_p
                new_adjust_a = prior_adjust_a + delta_a
                conn.execute("INSERT OR REPLACE INTO bracket_results VALUES (?,?,?,?,?)",
                             (merchant_id, payload["period"], money(new_adjust_p, decimals), money(new_adjust_a, decimals), payload["recorded_at"]))
                if delta_p or delta_a:
                    deltas = {"merchant": -delta_p - delta_a, "platform": delta_p, "agent": delta_a}
                    event_id = f"BRACKET:{payload['settlement_id']}:{merchant_id}"
                    self._apply_released_delta(conn, event_id + ":merchant", merchant_id, None, currency, decimals, deltas["merchant"],
                                               "BRACKET_ADJUSTMENT", payload["settled_at"], payload["recorded_at"])
                    if delta_a:
                        self._apply_released_delta(conn, event_id + ":agent", agent_id, None, currency, decimals, delta_a,
                                                   "BRACKET_ADJUSTMENT", payload["settled_at"], payload["recorded_at"])
                    self._journal(conn, event_id, payload["settlement_id"], None, "ADJUSTMENT", currency, decimals, merchant_id, agent_id, None,
                                  deltas, payload["settled_at"], payload["recorded_at"], f"Progressive commission settlement {payload['period']}")
                    adjustments.append({"merchant_id": merchant_id, "currency": currency, "delta_merchant_net": money(deltas["merchant"], decimals),
                                        "delta_platform_net": money(delta_p, decimals), "delta_agent_net": money(delta_a, decimals)})
            response = {"ok": True, "settlement_id": payload["settlement_id"], "period": payload["period"],
                        "adjusted_merchants_count": len(adjustments), "adjustments": adjustments}
            conn.execute("INSERT INTO bracket_settlements VALUES (?,?,?,?,?)",
                         (payload["settlement_id"], payload["country"], payload["period"], payload["recorded_at"], json.dumps(response)))
            check_stage_fault("FAIL_MID_BRACKET")
        return 200, response

    def _journal_dict(self, row):
        return {"entry_id": f"LE2_{row['id']:04d}", "order_id": row["order_id"], "entry_type": row["entry_type"], "period": row["period"],
                "currency": row["currency"], "merchant_id": row["merchant_id"], "agent_id": row["agent_id"], "rider_id": row["rider_id"],
                "merchant_delta": row["merchant_delta"], "platform_delta": row["platform_delta"], "agent_delta": row["agent_delta"],
                "rider_delta": row["rider_delta"], "tax_delta": row["tax_delta"], "customer_cash_delta": row["customer_cash_delta"],
                "occurred_at": row["occurred_at"], "recorded_at": row["recorded_at"], "explanation": row["explanation"]}

    def _extra_ledger_entries(self, conn, order_id: str, as_of: str | None) -> list:
        sql = "SELECT * FROM journal_entries WHERE order_id=?"
        params = [order_id]
        if as_of:
            sql += " AND recorded_at<=?"
            params.append(as_of)
        return [self._journal_dict(row) for row in conn.execute(sql + " ORDER BY id", params).fetchall()]

    def org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with closing(self.db.connect()) as conn:
            if conn.execute("SELECT 1 FROM org_nodes WHERE node_id=?", (org_id,)).fetchone() is None:
                return error(404, "NOT_FOUND")
            if not self._authorized(conn, get_actor_id(), org_id):
                return error(403, "FORBIDDEN")
            params = []
            time_clause = ""
            if query.get("as_of"):
                time_clause = " AND recorded_at<=?"
                params.append(query["as_of"])
            entries = []
            for row in conn.execute("SELECT * FROM ledger_entries WHERE 1=1" + time_clause, params).fetchall():
                entries.append({"entry_id": f"LE_{row['id']:04d}", "order_id": row["order_id"], "entry_type": row["entry_type"], "period": row["period"],
                                "currency": row["currency"], "merchant_id": row["merchant_id"], "agent_id": row["agent_id"], "rider_id": row["rider_id"],
                                "merchant_delta": row["merchant_delta"], "platform_delta": row["platform_delta"], "agent_delta": row["agent_delta"],
                                "rider_delta": row["rider_delta"], "tax_delta": row["tax_delta"], "customer_cash_delta": row["customer_cash_delta"],
                                "occurred_at": row["occurred_at"], "recorded_at": row["recorded_at"], "explanation": row["explanation"]})
            for row in conn.execute("SELECT * FROM journal_entries WHERE 1=1" + time_clause, params).fetchall():
                entries.append(self._journal_dict(row))
            mode = query.get("attribution_mode", "OCCURRENCE")
            node = conn.execute("SELECT node_type FROM org_nodes WHERE node_id=?", (org_id,)).fetchone()
            filtered = []
            for entry in entries:
                match = org_id == "HQ"
                if mode == "CURRENT" and entry["order_id"]:
                    order = conn.execute("SELECT store_id FROM orders WHERE order_id=?", (entry["order_id"],)).fetchone()
                    if order:
                        match = match or self._authorized(conn, org_id, order["store_id"])
                if node["node_type"] == "MERCHANT":
                    match = match or entry["merchant_id"] == org_id
                elif node["node_type"] == "AGENT":
                    match = match or entry["agent_id"] == org_id
                elif node["node_type"] == "STORE" and entry["order_id"]:
                    match = match or conn.execute("SELECT 1 FROM orders WHERE order_id=? AND store_id=?", (entry["order_id"], org_id)).fetchone() is not None
                if match and (not query.get("period") or entry["period"] == query["period"]):
                    filtered.append(entry)
            totals = {}
            for entry in filtered:
                currency = entry["currency"]
                bucket = totals.setdefault(currency, {key: ZERO for key in ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta")})
                for key in bucket:
                    bucket[key] += Decimal(entry[key])
            formatted = {}
            for currency, bucket in totals.items():
                decimals = self._currency_decimals(conn, currency)
                formatted[currency] = {key: money(value, decimals) for key, value in bucket.items()}
            filtered.sort(key=lambda item: (item["recorded_at"], item["entry_id"]))
            return 200, {"ok": True, "org_id": org_id, "attribution_mode": mode, "entry_count": len(filtered),
                         "totals_by_currency": formatted, "entries": filtered}

    def rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with closing(self.db.connect()) as conn:
            if not self._authorized(conn, get_actor_id(), rider_id):
                return error(403, "FORBIDDEN")
            currency = query.get("currency")
            rows = conn.execute("SELECT * FROM orders WHERE rider_id=?" + (" AND currency=?" if currency else "") + (" AND occurred_at<=?" if query.get("as_of") else ""),
                                (rider_id, currency, query["as_of"]) if currency and query.get("as_of") else ((rider_id, currency) if currency else (rider_id,))).fetchall()
            if query.get("period"):
                rows = [row for row in rows if row["occurred_at"] and row["occurred_at"][:7] == query["period"]]
            earned = sum((Decimal(json.loads(row["splits_json"] or "{}").get("rider_net", "0")) for row in rows), ZERO)
            decimals = self._currency_decimals(conn, currency) if currency else (rows[0]["decimals"] if rows else 2)
            balance = self._account_totals(conn, rider_id, currency) if currency else {"pending": ZERO, "settled": ZERO}
            completed = sum(1 for row in rows if row["status"] == "COMPLETED")
            cancelled = sum(1 for row in rows if row["status"] == "CANCELLED" and Decimal(json.loads(row["splits_json"])["rider_net"]) != 0)
            return 200, {"ok": True, "rider_id": rider_id, "currency": currency, "pending_balance": money(balance["pending"], decimals),
                         "settled_balance": money(balance["settled"], decimals), "total_earned": money(earned, decimals),
                         "completed_orders_count": completed, "cancelled_comp_count": cancelled}

    def invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with closing(self.db.connect()) as conn:
            if not self._authorized(conn, get_actor_id(), merchant_id):
                return error(403, "FORBIDDEN")
            period = query["period"]
            currency = query["currency"]
            params = [merchant_id, period, currency]
            time_clause = ""
            if query.get("as_of"):
                time_clause = " AND recorded_at<=?"
                params.append(query["as_of"])
            orders = conn.execute("SELECT * FROM orders WHERE merchant_id=? AND substr(occurred_at,1,7)=? AND currency=?" + time_clause, params).fetchall()
            gross = sum((Decimal(json.loads(row["original_splits_json"] or row["splits_json"] or "{}").get("customer_paid", "0")) for row in orders), ZERO)
            tax_by_category = {}
            for order in orders:
                for category, value in json.loads(order["tax_json"] or "{}").items():
                    tax_by_category[category] = tax_by_category.get(category, ZERO) + Decimal(value)
            vas_params = [merchant_id, period, currency]
            vas_time = ""
            if query.get("as_of"):
                vas_time = " AND recorded_at<=?"
                vas_params.append(query["as_of"])
            vas = conn.execute("SELECT * FROM value_added_charges WHERE merchant_id=? AND substr(occurred_at,1,7)=? AND currency=?" + vas_time, vas_params).fetchall()
            fees = sum((Decimal(row["amount_ex_tax"]) for row in vas), ZERO)
            vas_tax = sum((Decimal(row["tax_amount"]) for row in vas), ZERO)
            net = ZERO
            for table in ("ledger_entries", "journal_entries"):
                sql = f"SELECT merchant_delta FROM {table} WHERE merchant_id=? AND period=? AND currency=?"
                p = [merchant_id, period, currency]
                if query.get("as_of"):
                    sql += " AND recorded_at<=?"
                    p.append(query["as_of"])
                net += sum((Decimal(row["merchant_delta"]) for row in conn.execute(sql, p).fetchall()), ZERO)
            decimals = self._currency_decimals(conn, currency)
            return 200, {"ok": True, "merchant_id": merchant_id, "period": period, "currency": currency,
                         "gross_customer_paid": money(gross, decimals), "total_tax": money(sum(tax_by_category.values(), ZERO), decimals),
                         "tax_by_category": {key: money(value, decimals) for key, value in tax_by_category.items()},
                         "value_added_fees_ex_tax": money(fees, decimals), "value_added_tax": money(vas_tax, decimals),
                         "net_merchant_revenue": money(net, decimals)}
