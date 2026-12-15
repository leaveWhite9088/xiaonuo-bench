"""Round 2 extensions: campaigns, contracts, refunds, disputes and audit reports."""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from db import check_stage_fault, get_actor_id
from errors import APIError, forbidden, not_found
from money import ONE, ZERO, add_days, allocate, dec, iso_key, money, pct, qmoney
from round3 import Round3Mixin


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


class Round2Mixin(Round3Mixin):
    # -------------------------- campaigns and coupons --------------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        for key in ("campaign_id", "country", "currency", "budget_cap", "platform_ratio", "agent_ratio",
                    "merchant_ratio", "effective_from", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        cap = dec(payload["budget_cap"], field="budget_cap")
        ratios = [dec(payload[k], field=k) for k in ("platform_ratio", "agent_ratio", "merchant_ratio")]
        if cap < ZERO or any(r < ZERO for r in ratios) or sum(ratios, ZERO) != ONE:
            raise APIError(400, "INVALID_CAMPAIGN")
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (payload["campaign_id"],)).fetchone()
            if prior:
                if cap < dec(prior["budget_used"]):
                    raise APIError(400, "BUDGET_CAP_BELOW_USED")
                conn.execute("UPDATE campaigns SET country=?,currency=?,budget_cap=?,platform_ratio=?,agent_ratio=?,merchant_ratio=?,"
                             "min_order_amount=?,allowed_categories_json=?,effective_from=?,effective_to=?,recorded_at=? WHERE campaign_id=?",
                             (payload["country"], payload["currency"], money(cap, 2), *(format(r, "f") for r in ratios),
                              payload.get("min_order_amount", "0"), _json(payload.get("allowed_categories") or []),
                              payload["effective_from"], payload.get("effective_to"), payload["recorded_at"], payload["campaign_id"]))
                return 200, {"ok": True, "campaign_id": payload["campaign_id"], "budget_cap": money(cap, 2), "duplicate": True}
            conn.execute(
                "INSERT INTO campaigns(campaign_id,country,currency,budget_cap,platform_ratio,agent_ratio,merchant_ratio,"
                "min_order_amount,allowed_categories_json,effective_from,effective_to,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (payload["campaign_id"], payload["country"], payload["currency"], money(cap, 2), *(format(r, "f") for r in ratios),
                 payload.get("min_order_amount", "0"), _json(payload.get("allowed_categories") or []),
                 payload["effective_from"], payload.get("effective_to"), payload["recorded_at"]),
            )
            check_stage_fault("FAIL_MID_CAMPAIGN")
        return 200, {"ok": True, "campaign_id": payload["campaign_id"], "budget_cap": money(cap, 2)}

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            row = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            if row is None:
                not_found("campaign")
            used = dec(row["budget_used"])
            cap = dec(row["budget_cap"])
        return 200, {"ok": True, "campaign_id": campaign_id, "currency": row["currency"], "budget_cap": row["budget_cap"],
                     "budget_used": money(used, 2), "budget_remaining": money(cap - used, 2), "orders_count": row["orders_count"]}

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        for key in ("coupon_id", "campaign_id", "discount_amount", "expires_at", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        amount = dec(payload["discount_amount"], field="discount_amount")
        if amount <= ZERO:
            raise APIError(400, "INVALID_AMOUNT")
        with self.db.transaction() as conn:
            campaign = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (payload["campaign_id"],)).fetchone()
            if campaign is None:
                not_found("campaign")
            prior = conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (payload["coupon_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "coupon_id": payload["coupon_id"], "campaign_id": prior["campaign_id"],
                             "status": prior["status"], "duplicate": True}
            conn.execute(
                "INSERT INTO coupons(coupon_id,campaign_id,discount_amount,user_id,expires_at,status,recorded_at) VALUES(?,?,?,?,?,?,?)",
                (payload["coupon_id"], payload["campaign_id"], format(amount, "f"), payload.get("user_id", ""),
                 payload["expires_at"], "ISSUED", payload["recorded_at"]),
            )
            check_stage_fault("FAIL_MID_COUPON")
        return 200, {"ok": True, "coupon_id": payload["coupon_id"], "campaign_id": payload["campaign_id"], "status": "ISSUED"}

    def _reserve_coupons(self, conn, payload: dict, rule: dict) -> None:
        coupons = payload.get("coupons") or []
        if not coupons:
            return
        lines = payload.get("lines") or []
        decimals = int(rule.get("currency_decimals", 2))
        total_discount = ZERO
        allocations: list[dict] = []
        campaign_totals: dict[str, Decimal] = {}
        campaign_counts: dict[str, int] = {}
        for raw in coupons:
            coupon_id = raw.get("coupon_id")
            bound = conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)).fetchone() if coupon_id else None
            if bound:
                if bound["status"] != "ISSUED":
                    raise APIError(409, "COUPON_NOT_AVAILABLE")
                if iso_key(bound["expires_at"]) < iso_key(payload["ordered_at"]):
                    raise APIError(409, "COUPON_EXPIRED")
                campaign = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (bound["campaign_id"],)).fetchone()
                amount = dec(bound["discount_amount"])
                ratios = [dec(campaign[k]) for k in ("platform_ratio", "agent_ratio", "merchant_ratio")]
                allowed = json.loads(campaign["allowed_categories_json"])
                campaign_id = campaign["campaign_id"]
            else:
                campaign_id = raw.get("campaign_id")
                campaign = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone() if campaign_id else None
                amount = dec(raw.get("discount_amount", "0"), field="discount_amount")
                if amount <= ZERO:
                    raise APIError(400, "INVALID_AMOUNT")
                if campaign:
                    if iso_key(payload["ordered_at"]) < iso_key(campaign["effective_from"]) or (
                        campaign["effective_to"] and iso_key(payload["ordered_at"]) > iso_key(campaign["effective_to"])
                    ):
                        raise APIError(409, "CAMPAIGN_INACTIVE")
                    ratios = [dec(campaign[k]) for k in ("platform_ratio", "agent_ratio", "merchant_ratio")]
                    allowed = json.loads(campaign["allowed_categories_json"])
                else:
                    ratios = [dec(raw.get("platform_ratio", "0")), dec(raw.get("agent_ratio", "0")), dec(raw.get("merchant_ratio", "0"))]
                    allowed = raw.get("allowed_categories") or []
            if any(r < ZERO for r in ratios) or sum(ratios, ZERO) != ONE:
                raise APIError(400, "INVALID_COUPON_RATIO")
            gross_by_line = {line["line_id"]: dec(line["unit_price"]) * Decimal(int(line["qty"])) for line in lines}
            eligible = {lid: gross for lid, gross in gross_by_line.items() if gross > ZERO and (not allowed or next(
                line.get("category") for line in lines if line["line_id"] == lid) in allowed)}
            if not eligible:
                raise APIError(400, "NO_ELIGIBLE_LINES")
            if campaign and sum(gross_by_line.values(), ZERO) < dec(campaign["min_order_amount"]):
                raise APIError(409, "BELOW_CAMPAIGN_MINIMUM")
            line_ids = list(eligible)
            shares = allocate(amount, [eligible[lid] for lid in line_ids], decimals)
            for lid, share in zip(line_ids, shares):
                platform_part = qmoney(share * ratios[0], decimals)
                agent_part = qmoney(share * ratios[1], decimals)
                merchant_part = share - platform_part - agent_part
                allocations.append({"line_id": lid, "discount": format(share, "f"),
                                    "merchant_discount": format(merchant_part, "f"),
                                    "platform_discount": format(platform_part, "f"), "agent_discount": format(agent_part, "f")})
            total_discount += amount
            if campaign:
                funded = qmoney(amount * (ratios[0] + ratios[1]), decimals)
                campaign_totals[campaign_id] = campaign_totals.get(campaign_id, ZERO) + funded
                campaign_counts[campaign_id] = campaign_counts.get(campaign_id, 0) + 1
        for campaign_id, funded in campaign_totals.items():
            campaign = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            if dec(campaign["budget_cap"]) - dec(campaign["budget_used"]) < funded:
                raise APIError(409, "CAMPAIGN_BUDGET_EXCEEDED")
        for raw in coupons:
            coupon_id = raw.get("coupon_id")
            bound = conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)).fetchone() if coupon_id else None
            if bound:
                conn.execute("UPDATE coupons SET status='USED',order_id=? WHERE coupon_id=?", (payload["order_id"], coupon_id))
        for campaign_id, funded in campaign_totals.items():
            conn.execute("UPDATE campaigns SET budget_used=?,orders_count=orders_count+? WHERE campaign_id=?",
                         (format(dec(conn.execute("SELECT budget_used FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()[0]) + funded, "f"),
                          campaign_counts[campaign_id], campaign_id))
        payload["coupon_allocations"] = allocations
        payload["coupon_discount_total"] = format(total_discount, "f")

    def _refund_coupon_budget(self, conn, order_id: str) -> None:
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        payload = json.loads(order["payload_json"])
        allocations = payload.get("coupon_allocations") or []
        if not allocations:
            return
        totals: dict[str, Decimal] = {}
        counts: dict[str, int] = {}
        for coupon_id in [c.get("coupon_id") for c in payload.get("coupons", []) if c.get("coupon_id")]:
            coupon = conn.execute("SELECT * FROM coupons WHERE coupon_id=? AND order_id=?", (coupon_id, order_id)).fetchone()
            if not coupon:
                continue
            campaign = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (coupon["campaign_id"],)).fetchone()
            amount = dec(coupon["discount_amount"])
            funded = qmoney(amount * (dec(campaign["platform_ratio"]) + dec(campaign["agent_ratio"])), int(
                json.loads(conn.execute("SELECT rule_json FROM rules WHERE rule_id=?", (order["rule_id"],)).fetchone()[0]).get("currency_decimals", 2)))
            totals[coupon["campaign_id"]] = totals.get(coupon["campaign_id"], ZERO) + funded
            counts[coupon["campaign_id"]] = counts.get(coupon["campaign_id"], 0) + 1
            conn.execute("UPDATE coupons SET status='ISSUED',order_id=NULL WHERE coupon_id=?", (coupon_id,))
        for campaign_id, funded in totals.items():
            used = dec(conn.execute("SELECT budget_used FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()[0])
            conn.execute("UPDATE campaigns SET budget_used=?,orders_count=MAX(0,orders_count-?) WHERE campaign_id=?",
                         (format(max(ZERO, used - funded), "f"), counts[campaign_id], campaign_id))

    # -------------------------- contracts and progressive tiers --------------------------
    def upsert_contract(self, payload: dict) -> tuple[int, dict]:
        for key in ("contract_id", "target_id", "target_type", "commission_tiers", "effective_from", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        if payload["target_type"] not in {"MERCHANT", "STORE"}:
            raise APIError(400, "INVALID_TARGET_TYPE")
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT * FROM contracts WHERE contract_id=?", (payload["contract_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "contract_id": payload["contract_id"], "target_id": prior["target_id"], "duplicate": True}
            conn.execute(
                "INSERT INTO contracts(contract_id,target_id,target_type,commission_tiers_json,settlement_delay_days,effective_from,effective_to,recorded_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (payload["contract_id"], payload["target_id"], payload["target_type"], _json(payload["commission_tiers"]),
                 int(payload.get("settlement_delay_days", 0)), payload["effective_from"], payload.get("effective_to"), payload["recorded_at"]),
            )
            check_stage_fault("FAIL_MID_CONTRACT")
        return 200, {"ok": True, "contract_id": payload["contract_id"], "target_id": payload["target_id"]}

    def _contract_at(self, conn, target_id: str, target_type: str, at: str):
        return conn.execute(
            "SELECT * FROM contracts WHERE target_id=? AND target_type=? AND effective_from<=? AND (effective_to IS NULL OR effective_to>?) "
            "ORDER BY effective_from DESC,recorded_at DESC LIMIT 1", (target_id, target_type, iso_key(at), iso_key(at))
        ).fetchone()

    def _rule_for_order(self, conn, order) -> dict:
        row = conn.execute("SELECT * FROM rules WHERE rule_id=?", (order["rule_id"],)).fetchone()
        rule = json.loads(row["rule_json"])
        contract = self._contract_at(conn, order["store_id"], "STORE", order["ordered_at"])
        if contract is None:
            contract = self._contract_at(conn, order["merchant_id"], "MERCHANT", order["ordered_at"])
        if contract:
            rule["commission_tiers"] = json.loads(contract["commission_tiers_json"])
            rule["settlement_delay_days"] = contract["settlement_delay_days"]
        return rule

    def _progressive_commission(self, prior: Decimal, current: Decimal, rule: dict) -> tuple[Decimal, Decimal]:
        platform = agent = ZERO
        cursor = prior
        end = prior + current
        for tier in rule.get("commission_tiers", []):
            lo = max(cursor, dec(tier.get("min_gmv", "0")))
            hi = dec(tier["max_gmv"]) if tier.get("max_gmv") is not None else end
            segment = max(ZERO, min(end, hi) - lo)
            platform += segment * dec(tier.get("platform_rate", "0"))
            agent += segment * dec(tier.get("agent_rate", "0"))
        # Currency rounding is applied once by the caller through the effective rule decimals.
        return platform, agent

    def _settlement_delay(self, conn, order) -> int:
        return int(self._rule_for_order(conn, order).get("settlement_delay_days", 0))

    def _after_terminal(self, conn, order_id: str) -> None:
        self._merge_pending_refunds(conn, order_id)

    def _monthly_gmv(self, conn, merchant_id: str, occurred_at: str, before_order: str | None = None) -> Decimal:
        month = occurred_at[:7]
        sql = "SELECT order_id,splits_json FROM orders WHERE merchant_id=? AND status='COMPLETED' AND substr(settlement_at,1,7)=?"
        args: list[Any] = [merchant_id, month]
        if before_order:
            sql += " AND order_id<>?"
            args.append(before_order)
        total = ZERO
        for row in conn.execute(sql, args).fetchall():
            splits = json.loads(row["splits_json"])
            total += dec(splits.get("effective_gmv", splits.get("product_net", "0")))
            exact = ZERO
            for refund in conn.execute("SELECT result_json FROM refunds WHERE order_id=? AND status='APPLIED'", (row["order_id"],)).fetchall():
                exact += dec(json.loads(refund[0]).get("gmv_reduction", "0"))
            total -= exact
        return total

    # -------------------------- refunds and delivery adjustments --------------------------
    def refund_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        for key in ("event_id", "refund_id", "reason", "total_refund_to_customer", "refunded_at", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        if payload["reason"] not in {"ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"}:
            raise APIError(400, "INVALID_REASON")
        total = dec(payload["total_refund_to_customer"], field="total_refund_to_customer")
        if total < ZERO:
            raise APIError(400, "INVALID_AMOUNT")
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT * FROM refunds WHERE refund_id=? OR event_id=?", (payload["refund_id"], payload["event_id"])).fetchone()
            if prior:
                return 200, {"ok": True, "refund_id": prior["refund_id"], "order_id": prior["order_id"],
                             "duplicate": True, "status": prior["status"]}
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None or order["status"] != "COMPLETED":
                old = conn.execute("SELECT * FROM pending_refunds WHERE refund_id=? OR event_id=?", (payload["refund_id"], payload["event_id"])).fetchone()
                if old:
                    return 202, {"ok": True, "refund_id": payload["refund_id"], "order_id": order_id,
                                 "duplicate": True, "status": "PENDING_ORDER"}
                conn.execute("INSERT INTO pending_refunds(refund_id,event_id,order_id,payload_json,refunded_at,recorded_at) VALUES(?,?,?,?,?,?)",
                             (payload["refund_id"], payload["event_id"], order_id, _json(payload), payload["refunded_at"], payload["recorded_at"]))
                conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                             (payload["event_id"], "REFUND_PENDING", order_id, _json(payload), payload["recorded_at"]))
                check_stage_fault("FAIL_MID_PENDING_REFUND")
                return 202, {"ok": True, "refund_id": payload["refund_id"], "order_id": order_id,
                             "duplicate": False, "status": "PENDING_ORDER"}
            result = self._apply_refund(conn, order, payload)
            return 200, {"ok": True, "refund_id": payload["refund_id"], "order_id": order_id,
                         "duplicate": False, "status": "APPLIED", **result}

    def _line_data_for_order(self, conn, order) -> list[dict]:
        stored = json.loads(order["line_settlements_json"] or "[]")
        if stored:
            return stored
        payload = json.loads(order["payload_json"])
        rule = self._rule_for_order(conn, order)
        decimals = int(rule.get("currency_decimals", 2))
        fx = dec(payload.get("fx_rate") or order["fx_rate"] or "1")
        rates = {k: dec(v) for k, v in rule.get("category_tax_rates", {}).items()}
        default = dec(rule.get("default_tax_rate", "0"))
        result = []
        for line in payload.get("lines", []):
            gross = qmoney(dec(line["unit_price"]) * Decimal(int(line["qty"])) * fx, decimals)
            rate = rates.get(line.get("category"), default)
            tax = qmoney(gross * rate / (ONE + rate) if rule.get("tax_mode") == "INCLUSIVE" else gross * rate, decimals)
            result.append({"line_id": line["line_id"], "category": line.get("category") or "DEFAULT", "gross": money(gross, decimals),
                           "refund_gross": money(gross, decimals), "tax": money(tax, decimals), "net": money(gross - tax, decimals),
                           "commission_base": money(gross - tax, decimals)})
        return result

    def _apply_refund(self, conn, order, payload: dict) -> dict:
        decimals = int(order["currency_decimals"])
        reason = payload["reason"]
        payload = dict(payload)
        fx = dec(payload.get("fx_rate") or order["fx_rate"] or "1")
        total = dec(payload["total_refund_to_customer"], field="total_refund_to_customer") * fx
        payload["total_refund_to_customer"] = format(total, "f")
        if payload.get("line_refunds"):
            payload["line_refunds"] = [{**item, "refund_amount": format(dec(item["refund_amount"]) * fx, "f")} for item in payload["line_refunds"]]
        if payload.get("refund_items_amount") is not None:
            payload["refund_items_amount"] = format(dec(payload["refund_items_amount"]) * fx, "f")
        if payload.get("refund_delivery_amount") is not None:
            payload["refund_delivery_amount"] = format(dec(payload["refund_delivery_amount"]) * fx, "f")
        if payload.get("refund_tax_amount") is not None:
            payload["refund_tax_amount"] = format(dec(payload["refund_tax_amount"]) * fx, "f")
        line_data = self._line_data_for_order(conn, order)
        by_id = {line["line_id"]: line for line in line_data}
        prior = conn.execute("SELECT result_json FROM refunds WHERE order_id=? AND status='APPLIED' ORDER BY recorded_at", (order["order_id"],)).fetchall()
        refunded_by_line: dict[str, Decimal] = {}
        delivery_refunded = ZERO
        for row in prior:
            result = json.loads(row[0])
            for lid, amount in result.get("line_refunds", {}).items():
                refunded_by_line[lid] = refunded_by_line.get(lid, ZERO) + dec(amount)
            delivery_refunded += dec(result.get("delivery_refund", "0"))
        requested_lines: dict[str, Decimal] = {}
        if payload.get("line_refunds"):
            for item in payload["line_refunds"]:
                lid = item.get("line_id")
                if lid not in by_id:
                    raise APIError(400, "INVALID_LINE")
                amount = dec(item.get("refund_amount"), field="refund_amount")
                if amount < ZERO:
                    raise APIError(400, "INVALID_AMOUNT")
                requested_lines[lid] = requested_lines.get(lid, ZERO) + amount
        else:
            amount = dec(payload.get("refund_items_amount") or "0", field="refund_items_amount")
            remaining = {lid: dec(line.get("refund_gross", line["gross"])) - refunded_by_line.get(lid, ZERO) for lid, line in by_id.items()}
            shares = allocate(amount, list(remaining.values()), decimals)
            requested_lines = dict(zip(remaining, shares))
        for lid, amount in requested_lines.items():
            if refunded_by_line.get(lid, ZERO) + amount > dec(by_id[lid].get("refund_gross", by_id[lid]["gross"])):
                raise APIError(409, "REFUND_EXCEEDS_ORDER")
        delivery_refund = dec(payload.get("refund_delivery_amount") or "0", field="refund_delivery_amount")
        original_splits = json.loads(order["splits_json"])
        original_payload = json.loads(order["payload_json"])
        original_delivery = dec(original_splits["delivery_retained"]) if "delivery_retained" in original_splits else dec(
            original_payload.get("delivery_pricing", {}).get("customer_delivery_fee", "0")) * dec(order["fx_rate"] or "1")
        if delivery_refunded + delivery_refund > original_delivery:
            raise APIError(409, "REFUND_EXCEEDS_ORDER")
        item_refund = sum(requested_lines.values(), ZERO)
        computed_total = item_refund + delivery_refund
        if computed_total <= ZERO and total == ZERO:
            raise APIError(400, "INVALID_REFUND")
        # The customer amount is authoritative; component rounding is closed into the largest line.
        if total != computed_total:
            if requested_lines:
                largest = max(requested_lines, key=lambda lid: requested_lines[lid])
                requested_lines[largest] += total - computed_total
                if requested_lines[largest] < ZERO:
                    raise APIError(400, "INVALID_REFUND")
            elif delivery_refund:
                delivery_refund += total - computed_total
        for lid, amount in requested_lines.items():
            if amount < ZERO or refunded_by_line.get(lid, ZERO) + amount > dec(by_id[lid].get("refund_gross", by_id[lid]["gross"])):
                raise APIError(409, "REFUND_EXCEEDS_ORDER")
        if delivery_refund < ZERO or delivery_refunded + delivery_refund > original_delivery:
            raise APIError(409, "REFUND_EXCEEDS_ORDER")
        item_refund = sum(requested_lines.values(), ZERO)
        full = all(refunded_by_line.get(lid, ZERO) + requested_lines.get(lid, ZERO) >= dec(line.get("refund_gross", line["gross"])) for lid, line in by_id.items()) and \
               delivery_refunded + delivery_refund >= original_delivery
        tax_refund = ZERO
        net_refund = ZERO
        base_refund = ZERO
        for lid, amount in requested_lines.items():
            line = by_id[lid]
            refund_gross = dec(line.get("refund_gross", line["gross"]))
            ratio = amount / refund_gross if refund_gross else ZERO
            tax_refund += qmoney(dec(line["tax"]) * ratio, decimals)
            net_refund += qmoney(dec(line["net"]) * ratio, decimals)
            base_refund += qmoney(dec(line["commission_base"]) * ratio, decimals)
        if payload.get("refund_tax_amount") is not None:
            tax_refund = dec(payload["refund_tax_amount"])
        original = json.loads(order["splits_json"])
        original_gmv = dec(original.get("effective_gmv", original.get("product_net", "0")))
        original_comm_platform = dec(original.get("platform_commission", "0")) if "platform_commission" in original else pct(original_gmv, dec(original.get("platform_rate", "0")), decimals)
        original_comm_agent = dec(original.get("agent_commission", "0")) if "agent_commission" in original else pct(original_gmv, dec(original.get("agent_rate", "0")), decimals)
        commission_ratio = base_refund / original_gmv if original_gmv else ZERO
        platform_commission_refund = qmoney(original_comm_platform * commission_ratio, decimals)
        agent_commission_refund = qmoney(original_comm_agent * commission_ratio, decimals)
        original_platform_subsidy = dec(original.get("platform_subsidy", "0"))
        original_agent_subsidy = dec(original.get("agent_subsidy", "0"))
        total_subsidy = original_platform_subsidy + original_agent_subsidy
        subsidy_refund = max(ZERO, net_refund + tax_refund - item_refund)
        platform_subsidy_refund = qmoney(subsidy_refund * original_platform_subsidy / total_subsidy, decimals) if total_subsidy else ZERO
        agent_subsidy_refund = subsidy_refund - platform_subsidy_refund if total_subsidy else ZERO
        if full:
            merchant_delta = -dec(original["merchant_net"])
            platform_delta = -dec(original["platform_net"])
            agent_delta = -dec(original["agent_net"])
            rider_delta = -dec(original["rider_net"])
            tax_delta = -dec(original["tax_amount"])
            customer_delta = -dec(original["customer_paid"])
        elif reason == "GOODWILL":
            merchant_delta = agent_delta = rider_delta = tax_delta = ZERO
            platform_delta = -total
            customer_delta = -total
        elif reason == "ORDER_ABORTED":
            rider_ratio = delivery_refund / original_delivery if original_delivery else ZERO
            rider_delta = -qmoney(dec(original["rider_net"]) * rider_ratio, decimals)
            merchant_delta = -(net_refund - platform_commission_refund - agent_commission_refund + delivery_refund)
            platform_delta = -(platform_commission_refund + delivery_refund) + rider_delta + platform_subsidy_refund
            agent_delta = -agent_commission_refund + agent_subsidy_refund
            tax_delta = -tax_refund
            customer_delta = -total
        else:
            rider_delta = ZERO
            merchant_delta = -(net_refund - platform_commission_refund - agent_commission_refund + delivery_refund)
            platform_delta = -platform_commission_refund + platform_subsidy_refund
            agent_delta = -agent_commission_refund + agent_subsidy_refund
            tax_delta = -tax_refund
            customer_delta = -total
        # Correct any component rounding on the party designated by the reason.
        residual = customer_delta - (merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta)
        if reason == "GOODWILL":
            platform_delta += residual
        elif reason == "ORDER_ABORTED":
            merchant_delta += residual
        else:
            merchant_delta += residual
        stage = "RELEASED" if order["released_at"] else "PENDING"
        responsible_merchant, responsible_agent = self._responsible_party(conn, order, payload["refunded_at"])
        period = self._resolve_period(conn, order["country"], payload["refunded_at"][:7], payload["recorded_at"])
        result = {"line_refunds": {k: money(v, decimals) for k, v in requested_lines.items()},
                  "delivery_refund": money(delivery_refund, decimals), "gmv_reduction": money(base_refund, decimals),
                  "tax_refund": money(tax_refund, decimals), "full": full,
                  "platform_commission_refund": money(platform_commission_refund, decimals),
                  "agent_commission_refund": money(agent_commission_refund, decimals)}
        conn.execute(
            "INSERT INTO ledger_entries(order_id,entry_type,period,currency,merchant_id,agent_id,rider_id,merchant_delta,platform_delta,"
            "agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation,funds_stage,metadata_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (order["order_id"], "REFUND", period, order["settlement_currency"], responsible_merchant, responsible_agent,
             order["rider_id"], money(merchant_delta, decimals), money(platform_delta, decimals), money(agent_delta, decimals),
             money(rider_delta, decimals), money(tax_delta, decimals), money(customer_delta, decimals), payload["refunded_at"],
             payload["recorded_at"], f"Refund: {reason}", stage, _json({"refund_id": payload["refund_id"],
                 "platform_commission": money(-platform_commission_refund, decimals), "agent_commission": money(-agent_commission_refund, decimals)})),
        )
        occurrence = json.loads(order["attribution_json"] or "{}")
        old_merchant = occurrence.get("merchant_id_at_occurrence", order["merchant_id"])
        old_agent = occurrence.get("agent_id_at_occurrence", order["agent_id"])
        if (responsible_merchant, responsible_agent) != (old_merchant, old_agent):
            for transfer_merchant, transfer_agent, sign in ((old_merchant, old_agent, ONE), (responsible_merchant, responsible_agent, -ONE)):
                conn.execute(
                    "INSERT INTO ledger_entries(order_id,entry_type,period,currency,merchant_id,agent_id,rider_id,merchant_delta,platform_delta,"
                    "agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation,funds_stage,metadata_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (order["order_id"], "LIABILITY_TRANSFER", period, order["settlement_currency"], transfer_merchant, transfer_agent, None,
                     money(merchant_delta * sign, decimals), money(ZERO, decimals), money(agent_delta * sign, decimals), money(ZERO, decimals),
                     money(ZERO, decimals), money(ZERO, decimals), payload["refunded_at"], payload["recorded_at"],
                     "Assumed historical refund liability transfer", stage, _json({"country": order["country"], "refund_id": payload["refund_id"]})),
                )
        conn.execute("INSERT INTO refunds(refund_id,event_id,order_id,reason,total_refund_to_customer,currency,status,refunded_at,recorded_at,payload_json,result_json) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (payload["refund_id"], payload["event_id"], order["order_id"], reason, money(total, decimals), order["settlement_currency"],
                      "APPLIED", payload["refunded_at"], payload["recorded_at"], _json(payload), _json(result)))
        conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                     (payload["event_id"], "REFUND", order["order_id"], _json(payload), payload["recorded_at"]))
        check_stage_fault("FAIL_MID_REFUND")
        return {"total_refund_to_customer": money(total, decimals)}

    def _merge_pending_refunds(self, conn, order_id: str) -> None:
        rows = conn.execute("SELECT * FROM pending_refunds WHERE order_id=? ORDER BY refunded_at,recorded_at", (order_id,)).fetchall()
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None or order["status"] != "COMPLETED":
            return
        for row in rows:
            payload = json.loads(row["payload_json"])
            self._apply_refund(conn, order, payload)
            conn.execute("DELETE FROM pending_refunds WHERE refund_id=?", (row["refund_id"],))

    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                not_found("order")
            self._can_access_order(conn, order)
            rows = conn.execute("SELECT * FROM refunds WHERE order_id=? ORDER BY recorded_at", (order_id,)).fetchall()
            if as_of:
                rows = [row for row in rows if iso_key(row["recorded_at"]) <= iso_key(as_of)]
            total = sum((dec(row["total_refund_to_customer"]) for row in rows), ZERO)
            decimals = int(order["currency_decimals"])
            refunds = [{"refund_id": row["refund_id"], "reason": row["reason"], "total_refund_to_customer": row["total_refund_to_customer"],
                        "status": row["status"], "refunded_at": row["refunded_at"]} for row in rows]
        return 200, {"ok": True, "order_id": order_id, "refund_count": len(refunds), "refunded_total": money(total, decimals), "refunds": refunds}

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        for key in ("adjustment_id", "extra_rider_payout", "platform_share_ratio", "agent_share_ratio", "occurred_at", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        extra = dec(payload["extra_rider_payout"], field="extra_rider_payout")
        platform_ratio = dec(payload["platform_share_ratio"])
        agent_ratio = dec(payload["agent_share_ratio"])
        if extra < ZERO or platform_ratio < ZERO or agent_ratio < ZERO or platform_ratio + agent_ratio != ONE:
            raise APIError(400, "INVALID_ADJUSTMENT")
        with self.db.transaction() as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None or order["status"] != "COMPLETED":
                raise APIError(409, "ORDER_NOT_COMPLETED")
            prior = conn.execute("SELECT * FROM delivery_adjustments WHERE adjustment_id=?", (payload["adjustment_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "adjustment_id": payload["adjustment_id"], "order_id": order_id, "duplicate": True}
            decimals = int(order["currency_decimals"])
            platform_delta = -qmoney(extra * platform_ratio, decimals)
            agent_delta = -qmoney(extra * agent_ratio, decimals)
            platform_delta += -extra - platform_delta - agent_delta
            stage = "RELEASED" if order["released_at"] else "PENDING"
            responsible_merchant, responsible_agent = self._responsible_party(conn, order, payload["occurred_at"])
            period = self._resolve_period(conn, order["country"], payload["occurred_at"][:7], payload["recorded_at"])
            conn.execute(
                "INSERT INTO ledger_entries(order_id,entry_type,period,currency,merchant_id,agent_id,rider_id,merchant_delta,platform_delta,"
                "agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation,funds_stage,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, "DELIVERY_ADJUSTMENT", period, order["settlement_currency"], responsible_merchant, responsible_agent,
                 order["rider_id"], money(ZERO, decimals), money(platform_delta, decimals), money(agent_delta, decimals), money(extra, decimals),
                 money(ZERO, decimals), money(ZERO, decimals), payload["occurred_at"], payload["recorded_at"], payload.get("reason", "Delivery subsidy"),
                 stage, _json({"adjustment_id": payload["adjustment_id"]})),
            )
            conn.execute("INSERT INTO delivery_adjustments(adjustment_id,order_id,extra_rider_payout,platform_delta,agent_delta,payload_json,occurred_at,recorded_at) "
                         "VALUES(?,?,?,?,?,?,?,?)",
                         (payload["adjustment_id"], order_id, money(extra, decimals), money(platform_delta, decimals), money(agent_delta, decimals),
                          _json(payload), payload["occurred_at"], payload["recorded_at"]))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["adjustment_id"], "DELIVERY_ADJUSTMENT", order_id, _json(payload), payload["recorded_at"]))
            check_stage_fault("FAIL_MID_DELIVERY_ADJUSTMENT")
        return 200, {"ok": True, "adjustment_id": payload["adjustment_id"], "order_id": order_id}

    # -------------------------- disputes, fees and debt --------------------------
    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        for key in ("dispute_id", "order_id", "merchant_id", "freeze_amount", "currency", "opened_at", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        amount = dec(payload["freeze_amount"], field="freeze_amount")
        if amount < ZERO:
            raise APIError(400, "INVALID_AMOUNT")
        with self.db.transaction() as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (payload["order_id"],)).fetchone()
            if order is None:
                not_found("order")
            if order["merchant_id"] != payload["merchant_id"]:
                raise APIError(400, "MERCHANT_MISMATCH")
            prior = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (payload["dispute_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "dispute_id": payload["dispute_id"], "status": prior["status"],
                             "frozen_amount": prior["freeze_amount"] if prior["status"] == "OPEN" else money(ZERO, 2), "duplicate": True}
            conn.execute(
                "INSERT INTO disputes(dispute_id,order_id,merchant_id,currency,freeze_amount,status,reason,opened_at,recorded_at,payload_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (payload["dispute_id"], payload["order_id"], payload["merchant_id"], payload["currency"], money(amount, 2), "OPEN",
                 payload.get("reason", ""), payload["opened_at"], payload["recorded_at"], _json(payload)),
            )
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["dispute_id"], "DISPUTE_OPEN", payload["order_id"], _json(payload), payload["recorded_at"]))
            check_stage_fault("FAIL_MID_DISPUTE_OPEN")
        return 200, {"ok": True, "dispute_id": payload["dispute_id"], "status": "OPEN", "frozen_amount": money(amount, 2)}

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        if not payload.get("event_id") or payload.get("verdict") not in {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}:
            raise APIError(400, "INVALID_REQUEST")
        with self.db.transaction() as conn:
            dispute = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if dispute is None:
                not_found("dispute")
            prior = conn.execute("SELECT 1 FROM events WHERE event_id=?", (payload["event_id"],)).fetchone()
            if prior or dispute["status"] == "RESOLVED":
                return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": dispute["verdict"], "duplicate": True}
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (dispute["order_id"],)).fetchone()
            decimals = int(order["currency_decimals"])
            penalty = dec(payload.get("penalty_total") or "0", field="penalty_total")
            if penalty < ZERO:
                raise APIError(400, "INVALID_AMOUNT")
            merchant_delta = platform_delta = agent_delta = ZERO
            if payload["verdict"] == "MERCHANT_PENALTY":
                merchant_delta, platform_delta = -penalty, penalty
            elif payload["verdict"] == "SPLIT_LIABILITY":
                ratio = dec(payload.get("merchant_penalty_ratio", "1"))
                if ratio < ZERO or ratio > ONE:
                    raise APIError(400, "INVALID_RATIO")
                merchant_delta = -qmoney(penalty * ratio, decimals)
                agent_delta = -qmoney(penalty * (ONE - ratio), decimals)
                platform_delta = penalty
            if penalty or payload["verdict"] != "DISMISS":
                responsible_merchant, responsible_agent = self._responsible_party(conn, order, payload["occurred_at"])
                period = self._resolve_period(conn, order["country"], payload["occurred_at"][:7], payload["recorded_at"])
                conn.execute(
                    "INSERT INTO ledger_entries(order_id,entry_type,period,currency,merchant_id,agent_id,rider_id,merchant_delta,platform_delta,"
                    "agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation,funds_stage,metadata_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (dispute["order_id"], "DISPUTE_PENALTY", period, dispute["currency"], responsible_merchant, responsible_agent,
                     order["rider_id"], money(merchant_delta, decimals), money(platform_delta, decimals), money(agent_delta, decimals),
                     money(ZERO, decimals), money(ZERO, decimals), money(ZERO, decimals), payload["occurred_at"], payload["recorded_at"],
                     f"Dispute verdict: {payload['verdict']}", "RELEASED", _json({"dispute_id": dispute_id})),
                )
            conn.execute("UPDATE disputes SET status='RESOLVED',verdict=?,penalty_total=?,resolved_at=?,payload_json=? WHERE dispute_id=?",
                         (payload["verdict"], money(penalty, decimals), payload["occurred_at"], _json(payload), dispute_id))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["event_id"], "DISPUTE_RESOLVE", dispute["order_id"], _json(payload), payload["recorded_at"]))
            check_stage_fault("FAIL_MID_DISPUTE_RESOLVE")
        return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": payload["verdict"]}

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            row = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if row is None:
                not_found("dispute")
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (row["order_id"],)).fetchone()
            self._can_access_order(conn, order)
            if as_of and iso_key(row["recorded_at"]) > iso_key(as_of):
                not_found("dispute")
            status = row["status"]
            verdict = row["verdict"]
            if as_of and row["resolved_at"] and iso_key(row["resolved_at"]) > iso_key(as_of):
                status, verdict = "OPEN", None
            frozen = row["freeze_amount"] if status == "OPEN" else money(ZERO, int(order["currency_decimals"]))
        return 200, {"ok": True, "dispute_id": dispute_id, "order_id": row["order_id"], "merchant_id": row["merchant_id"],
                     "currency": row["currency"], "status": status, "verdict": verdict, "frozen_amount": frozen,
                     "penalty_total": row["penalty_total"]}

    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        for key in ("charge_id", "merchant_id", "country", "currency", "service_type", "amount_ex_tax", "tax_rate", "occurred_at", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        ex_tax = dec(payload["amount_ex_tax"], field="amount_ex_tax")
        rate = dec(payload["tax_rate"], field="tax_rate")
        if ex_tax < ZERO or rate < ZERO:
            raise APIError(400, "INVALID_AMOUNT")
        with self.db.transaction() as conn:
            merchant = conn.execute("SELECT * FROM orgs WHERE node_id=?", (payload["merchant_id"],)).fetchone()
            if merchant is None or merchant["node_type"] != "MERCHANT":
                raise APIError(400, "INVALID_MERCHANT")
            prior = conn.execute("SELECT * FROM value_added_charges WHERE charge_id=?", (payload["charge_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "charge_id": payload["charge_id"], "total_charged": prior["total_charged"],
                             "debt_incurred": prior["debt_incurred"], "duplicate": True}
            rule = self._active_rule_row(conn, payload["country"], payload["occurred_at"], payload["recorded_at"])
            decimals = int(json.loads(rule["rule_json"]).get("currency_decimals", 2)) if rule else 2
            tax = pct(ex_tax, rate, decimals)
            total = ex_tax + tax
            before = self._merchant_totals(conn, payload["merchant_id"], payload["currency"])["settled"]
            after = before - total
            debt_incurred = max(ZERO, -after) - max(ZERO, -before)
            period = self._resolve_period(conn, payload["country"], payload["occurred_at"][:7], payload["recorded_at"])
            conn.execute(
                "INSERT INTO ledger_entries(order_id,entry_type,period,currency,merchant_id,agent_id,rider_id,merchant_delta,platform_delta,"
                "agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation,funds_stage,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("", "VALUE_ADDED", period, payload["currency"], payload["merchant_id"], "", None,
                 money(-total, decimals), money(ex_tax, decimals), money(ZERO, decimals), money(ZERO, decimals), money(tax, decimals),
                 money(ZERO, decimals), payload["occurred_at"], payload["recorded_at"], f"Value-added service: {payload['service_type']}",
                 "RELEASED", _json({"charge_id": payload["charge_id"], "country": payload["country"]})),
            )
            conn.execute("INSERT INTO value_added_charges(charge_id,merchant_id,country,currency,service_type,amount_ex_tax,tax_rate,tax_amount,total_charged,debt_incurred,occurred_at,recorded_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (payload["charge_id"], payload["merchant_id"], payload["country"], payload["currency"], payload["service_type"],
                          money(ex_tax, decimals), format(rate, "f"), money(tax, decimals), money(total, decimals), money(debt_incurred, decimals),
                          payload["occurred_at"], payload["recorded_at"]))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["charge_id"], "VALUE_ADDED", None, _json(payload), payload["recorded_at"]))
            check_stage_fault("FAIL_MID_VALUE_ADDED")
        return 200, {"ok": True, "charge_id": payload["charge_id"], "total_charged": money(total, decimals), "debt_incurred": money(debt_incurred, decimals)}

    def _merchant_totals(self, conn, merchant_id: str, currency: str) -> dict[str, Decimal]:
        pending = settled = ZERO
        for row in conn.execute("SELECT merchant_delta,funds_stage FROM ledger_entries WHERE merchant_id=? AND currency=?", (merchant_id, currency)).fetchall():
            if row["funds_stage"] == "RELEASED":
                settled += dec(row["merchant_delta"])
            else:
                pending += dec(row["merchant_delta"])
        return {"pending": pending, "settled": settled, "debt": max(-settled, ZERO)}

    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        for key in ("clawback_id", "merchant_id", "currency", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT * FROM clawbacks WHERE clawback_id=?", (payload["clawback_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "clawback_id": payload["clawback_id"], "merchant_id": prior["merchant_id"],
                             "recovered_amount": prior["recovered_amount"], "remaining_debt": prior["remaining_debt"], "duplicate": True}
            before = self._merchant_totals(conn, payload["merchant_id"], payload["currency"])["debt"]
            rows = conn.execute("SELECT * FROM orders WHERE merchant_id=? AND status IN ('COMPLETED','CANCELLED') AND released_at IS NULL", (payload["merchant_id"],)).fetchall()
            for order in rows:
                due = add_days(order["settlement_at"], self._settlement_delay(conn, order))
                if iso_key(due) <= iso_key(payload["recorded_at"]):
                    conn.execute("UPDATE orders SET released_at=?,release_id=? WHERE order_id=?", (payload["recorded_at"], payload["clawback_id"], order["order_id"]))
                    conn.execute("UPDATE ledger_entries SET funds_stage='RELEASED' WHERE order_id=? AND funds_stage='PENDING'", (order["order_id"],))
            after = self._merchant_totals(conn, payload["merchant_id"], payload["currency"])["debt"]
            recovered = before - after
            country_row = conn.execute("SELECT country FROM orgs WHERE node_id=?", (payload["merchant_id"],)).fetchone()
            rule = self._active_rule_row(conn, country_row[0], payload["recorded_at"])
            decimals = int(json.loads(rule["rule_json"]).get("currency_decimals", 2)) if rule else 2
            conn.execute("INSERT INTO clawbacks(clawback_id,merchant_id,currency,recovered_amount,remaining_debt,recorded_at) VALUES(?,?,?,?,?,?)",
                         (payload["clawback_id"], payload["merchant_id"], payload["currency"], money(recovered, decimals), money(after, decimals), payload["recorded_at"]))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["clawback_id"], "DEBT_CLAWBACK", None, _json(payload), payload["recorded_at"]))
            check_stage_fault("FAIL_MID_CLAWBACK")
        return 200, {"ok": True, "clawback_id": payload["clawback_id"], "merchant_id": payload["merchant_id"],
                     "recovered_amount": money(recovered, decimals), "remaining_debt": money(after, decimals)}

    # -------------------------- monthly bracket settlement --------------------------
    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        for key in ("settlement_id", "country", "period", "settled_at", "recorded_at"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT result_json FROM bracket_settlements WHERE settlement_id=?", (payload["settlement_id"],)).fetchone()
            if prior:
                result = json.loads(prior[0])
                return 200, {**result, "duplicate": True}
            merchants = conn.execute("SELECT DISTINCT merchant_id FROM orders WHERE country=? AND status='COMPLETED' AND substr(settlement_at,1,7)=?",
                                     (payload["country"], payload["period"])).fetchall()
            adjustments = []
            for merchant_row in merchants:
                merchant_id = merchant_row[0]
                final_gmv = self._monthly_gmv(conn, merchant_id, payload["settled_at"])
                order = conn.execute("SELECT * FROM orders WHERE merchant_id=? AND status='COMPLETED' AND substr(settlement_at,1,7)=? ORDER BY settlement_at LIMIT 1",
                                     (merchant_id, payload["period"])).fetchone()
                rule = self._rule_for_order(conn, order)
                decimals = int(rule.get("currency_decimals", 2))
                new_platform = qmoney(self._progressive_commission(ZERO, final_gmv, rule)[0], decimals)
                new_agent = qmoney(self._progressive_commission(ZERO, final_gmv, rule)[1], decimals)
                old_platform = old_agent = ZERO
                for ledger in conn.execute("SELECT l.metadata_json,l.entry_type,o.splits_json FROM ledger_entries l LEFT JOIN orders o ON o.order_id=l.order_id "
                                           "WHERE l.merchant_id=? AND l.period=? AND l.entry_type IN ('SETTLEMENT','REFUND','ADJUSTMENT')", (merchant_id, payload["period"])).fetchall():
                    metadata = json.loads(ledger["metadata_json"] or "{}")
                    if "platform_commission" in metadata:
                        old_platform += dec(metadata["platform_commission"])
                        old_agent += dec(metadata.get("agent_commission", "0"))
                    elif ledger["entry_type"] == "SETTLEMENT" and ledger["splits_json"]:
                        splits = json.loads(ledger["splits_json"])
                        if "platform_commission" in splits:
                            old_platform += dec(splits["platform_commission"])
                            old_agent += dec(splits.get("agent_commission", "0"))
                        else:
                            gmv = dec(splits.get("effective_gmv", splits.get("product_net", "0")))
                            old_platform += pct(gmv, dec(splits.get("platform_rate", "0")), decimals)
                            old_agent += pct(gmv, dec(splits.get("agent_rate", "0")), decimals)
                delta_platform = new_platform - old_platform
                delta_agent = new_agent - old_agent
                delta_merchant = -delta_platform - delta_agent
                if delta_merchant == ZERO and delta_platform == ZERO and delta_agent == ZERO:
                    continue
                period = self._resolve_period(conn, payload["country"], payload["period"], payload["recorded_at"])
                conn.execute(
                    "INSERT INTO ledger_entries(order_id,entry_type,period,currency,merchant_id,agent_id,rider_id,merchant_delta,platform_delta,"
                    "agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation,funds_stage,metadata_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("", "ADJUSTMENT", period, order["settlement_currency"], merchant_id, order["agent_id"], None,
                     money(delta_merchant, decimals), money(delta_platform, decimals), money(delta_agent, decimals), money(ZERO, decimals),
                     money(ZERO, decimals), money(ZERO, decimals), payload["settled_at"], payload["recorded_at"],
                     "Monthly progressive bracket true-up", "RELEASED", _json({"platform_commission": money(delta_platform, decimals),
                     "agent_commission": money(delta_agent, decimals), "settlement_id": payload["settlement_id"], "country": payload["country"]})),
                )
                adjustments.append({"merchant_id": merchant_id, "currency": order["settlement_currency"],
                                    "delta_merchant_net": money(delta_merchant, decimals), "delta_platform_net": money(delta_platform, decimals),
                                    "delta_agent_net": money(delta_agent, decimals)})
                check_stage_fault("FAIL_MID_BRACKET")
            result = {"ok": True, "settlement_id": payload["settlement_id"], "period": payload["period"],
                      "adjusted_merchants_count": len(adjustments), "adjustments": adjustments}
            conn.execute("INSERT INTO bracket_settlements(settlement_id,country,period,settled_at,recorded_at,result_json) VALUES(?,?,?,?,?,?)",
                         (payload["settlement_id"], payload["country"], payload["period"], payload["settled_at"], payload["recorded_at"], _json(result)))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["settlement_id"], "BRACKET_SETTLEMENT", None, _json(payload), payload["recorded_at"]))
        return 200, result

    # -------------------------- audit reports --------------------------
    def _public_ledger_entry(self, entry) -> dict:
        return {"entry_id": f"LE_{entry['entry_id']:04d}", "order_id": entry["order_id"], "entry_type": entry["entry_type"],
                "period": entry["period"], "currency": entry["currency"], "merchant_id": entry["merchant_id"], "agent_id": entry["agent_id"],
                "rider_id": entry["rider_id"], "merchant_delta": entry["merchant_delta"], "platform_delta": entry["platform_delta"],
                "agent_delta": entry["agent_delta"], "rider_delta": entry["rider_delta"], "tax_delta": entry["tax_delta"],
                "customer_cash_delta": entry["customer_cash_delta"], "occurred_at": entry["occurred_at"], "recorded_at": entry["recorded_at"],
                "explanation": entry["explanation"]}

    def org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        period = query.get("period")
        mode = query.get("attribution_mode", "OCCURRENCE")
        if mode not in {"OCCURRENCE", "CURRENT"}:
            raise APIError(400, "INVALID_ATTRIBUTION_MODE")
        with self.db.transaction(immediate=False) as conn:
            root = self._org_row(conn, org_id, as_of)
            if root is None:
                not_found("org")
            self._require_org_access(conn, org_id, as_of)
            nodes = conn.execute("SELECT * FROM orgs").fetchall()
            allowed = {org_id}
            changed = True
            while changed:
                changed = False
                for node in nodes:
                    if node["parent_id"] in allowed and node["node_id"] not in allowed:
                        allowed.add(node["node_id"])
                        changed = True
            sql = "SELECT l.*,o.store_id FROM ledger_entries l LEFT JOIN orders o ON o.order_id=l.order_id WHERE 1=1"
            args: list[Any] = []
            if period:
                sql += " AND l.period=?"
                args.append(period)
            if get_actor_id() != "HQ" and org_id != "HQ" and mode == "OCCURRENCE":
                placeholders = ",".join("?" for _ in allowed)
                sql += f" AND (l.merchant_id IN ({placeholders}) OR l.agent_id IN ({placeholders}) OR o.store_id IN ({placeholders}))"
                args.extend([*allowed, *allowed, *allowed])
            rows = conn.execute(sql, args).fetchall()
            if as_of:
                rows = [row for row in rows if iso_key(row["recorded_at"]) <= iso_key(as_of)]
            if get_actor_id() != "HQ" and org_id != "HQ" and mode == "CURRENT":
                current_org = {node["node_id"]: node for node in nodes}
                filtered = []
                for row in rows:
                    store_id = row["store_id"]
                    merchant_id = row["merchant_id"]
                    agent_id = row["agent_id"]
                    if store_id and store_id in current_org:
                        merchant_id = current_org[store_id]["parent_id"]
                        merchant = current_org.get(merchant_id)
                        agent_id = merchant["parent_id"] if merchant else agent_id
                    if merchant_id in allowed or agent_id in allowed or store_id in allowed:
                        filtered.append(row)
                rows = filtered
            totals: dict[str, dict[str, Decimal]] = {}
            entries = []
            for row in rows:
                bucket = totals.setdefault(row["currency"], {k: ZERO for k in (
                    "merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta")})
                for key in bucket:
                    bucket[key] += dec(row[key])
                entries.append(self._public_ledger_entry(row))
            formatted = {currency: {key: money(value, 2) for key, value in bucket.items()} for currency, bucket in totals.items()}
        return 200, {"ok": True, "org_id": org_id, "attribution_mode": mode, "entry_count": len(entries),
                     "totals_by_currency": formatted, "entries": entries}

    def rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of, period, currency = query.get("as_of"), query.get("period"), query.get("currency")
        with self.db.transaction(immediate=False) as conn:
            rider = conn.execute("SELECT * FROM riders WHERE rider_id=?", (rider_id,)).fetchone()
            if rider is None:
                not_found("rider")
            actor = get_actor_id()
            if actor not in {rider_id, rider["agent_id"], "HQ"} and actor not in self._ancestor_ids(conn, rider["agent_id"]):
                forbidden()
            sql = "SELECT * FROM ledger_entries WHERE rider_id=?"
            args: list[Any] = [rider_id]
            if currency:
                sql += " AND currency=?"
                args.append(currency)
            if period:
                sql += " AND period=?"
                args.append(period)
            rows = conn.execute(sql, args).fetchall()
            if as_of:
                rows = [row for row in rows if iso_key(row["recorded_at"]) <= iso_key(as_of)]
            pending = settled = total = ZERO
            for row in rows:
                amount = dec(row["rider_delta"])
                total += amount
                if row["funds_stage"] == "RELEASED":
                    settled += amount
                else:
                    pending += amount
            order_rows = conn.execute("SELECT status,COUNT(*) AS count FROM orders WHERE rider_id=? GROUP BY status", (rider_id,)).fetchall()
            counts = {row["status"]: row["count"] for row in order_rows}
            cancelled_comp = conn.execute(
                "SELECT COUNT(DISTINCT order_id) FROM ledger_entries WHERE rider_id=? AND entry_type='SETTLEMENT' AND rider_delta!= '0.00' "
                "AND order_id IN (SELECT order_id FROM orders WHERE status='CANCELLED')", (rider_id,)
            ).fetchone()[0]
        decimals = 2
        return 200, {"ok": True, "rider_id": rider_id, "currency": currency, "pending_balance": money(pending, decimals),
                     "settled_balance": money(settled, decimals), "total_earned": money(total, decimals),
                     "completed_orders_count": counts.get("COMPLETED", 0), "cancelled_comp_count": cancelled_comp}

    def invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        period, currency, as_of = query.get("period"), query.get("currency"), query.get("as_of")
        if not period or not currency:
            raise APIError(400, "INVALID_REQUEST")
        with self.db.transaction(immediate=False) as conn:
            merchant = conn.execute("SELECT * FROM orgs WHERE node_id=?", (merchant_id,)).fetchone()
            if merchant is None or merchant["node_type"] != "MERCHANT":
                not_found("merchant")
            self._require_org_access(conn, merchant_id, as_of)
            orders = conn.execute("SELECT * FROM orders WHERE merchant_id=? AND substr(settlement_at,1,7)=?", (merchant_id, period)).fetchall()
            if as_of:
                orders = [order for order in orders if iso_key(order["recorded_at"]) <= iso_key(as_of)]
            gross = tax = revenue = ZERO
            by_category: dict[str, Decimal] = {}
            for order in orders:
                splits = json.loads(order["splits_json"] or "{}")
                gross += dec(splits.get("customer_paid", "0"))
                tax += dec(splits.get("tax_amount", "0"))
                for category, amount in json.loads(order["tax_breakdown_json"] or "{}").items():
                    by_category[category] = by_category.get(category, ZERO) + dec(amount)
            ledger = conn.execute("SELECT * FROM ledger_entries WHERE merchant_id=? AND currency=? AND period=?", (merchant_id, currency, period)).fetchall()
            if as_of:
                ledger = [entry for entry in ledger if iso_key(entry["recorded_at"]) <= iso_key(as_of)]
            revenue = sum((dec(entry["merchant_delta"]) for entry in ledger), ZERO)
            fees_ex_tax = fees_tax = ZERO
            for charge in conn.execute("SELECT * FROM value_added_charges WHERE merchant_id=? AND currency=? AND substr(occurred_at,1,7)=?",
                                       (merchant_id, currency, period)).fetchall():
                if as_of and iso_key(charge["recorded_at"]) > iso_key(as_of):
                    continue
                fees_ex_tax += dec(charge["amount_ex_tax"])
                fees_tax += dec(charge["tax_amount"])
        return 200, {"ok": True, "merchant_id": merchant_id, "period": period, "currency": currency,
                     "gross_customer_paid": money(gross, 2), "total_tax": money(tax, 2),
                     "tax_by_category": {key: money(value, 2) for key, value in by_category.items()},
                     "value_added_fees_ex_tax": money(fees_ex_tax, 2), "value_added_tax": money(fees_tax, 2),
                     "net_merchant_revenue": money(revenue, 2)}
