# -*- coding: utf-8 -*-
"""Round 2 增量业务：联合营销、专属协议、售后退款、补贴调整、争议仲裁、
增值扣费、穿仓追偿、月度阶梯清算与三类审计报表（#13–#28）。

以 Mixin（R2Features）形式挂接到 SettlementApplication，复用同一事务纪律：
每个写接口一个 BEGIN IMMEDIATE 原子事务，多步写入中途异常整体 ROLLBACK。
"""
from __future__ import annotations

from decimal import Decimal

from db import check_stage_fault, get_fault_stage
from money import MoneyError, allocate_proportional, parse_iso, parse_money, period_of, q, qd
from service import ApiError, json_dumps, json_loads, now_iso, PLATFORM_ENTITY
from service_r3 import iso_z3
from settlement import marginal_commission

REFUND_REASONS = ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL")
MERCHANT_FAULT_REASONS = ("FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY")
VERDICTS = ("DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY")


class R2Features:
    """Round 2 接口实现（依赖 self.db / self.repo / R1 内部辅助）。"""

    # =====================================================================
    # #13 创建或更新联合营销活动池
    # =====================================================================
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        campaign_id = payload.get("campaign_id")
        if not campaign_id:
            raise ApiError(400, "INVALID_REQUEST", detail="campaign_id 必填")
        try:
            p = parse_money(payload.get("platform_ratio", "0"))
            a = parse_money(payload.get("agent_ratio", "0"))
            m = parse_money(payload.get("merchant_ratio", "0"))
            if p + a + m != Decimal("1"):
                raise ApiError(400, "INVALID_REQUEST", detail="三方出资比例之和必须为 1")
            budget_cap = qd(parse_money(payload.get("budget_cap", "0"), "budget_cap"), 2)
            parse_money(payload.get("min_order_amount") or "0")
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        row = {
            "campaign_id": campaign_id,
            "country": payload.get("country"),
            "currency": payload.get("currency") or "",
            "budget_cap": str(budget_cap),
            "platform_ratio": str(p),
            "agent_ratio": str(a),
            "merchant_ratio": str(m),
            "min_order_amount": payload.get("min_order_amount"),
            "allowed_categories": payload.get("allowed_categories") or [],
            "effective_from": payload.get("effective_from"),
            "effective_to": payload.get("effective_to"),
            "recorded_at": payload.get("recorded_at") or now_iso(),
        }
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, f"campaign_upsert:{campaign_id}")
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            self.repo.upsert_campaign(conn, row)
            resp = {"ok": True, "campaign_id": campaign_id, "budget_cap": str(budget_cap)}
            self.repo.record_event(conn, f"campaign_upsert:{campaign_id}", "campaign_upsert",
                                   resp, now_iso())
        return 200, resp

    # =====================================================================
    # #14 查询营销活动预算状态
    # =====================================================================
    def get_campaign_status(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            row = self.repo.get_campaign(conn, campaign_id)
        if row is None:
            raise ApiError(404, "NOT_FOUND", detail=f"活动不存在: {campaign_id}")
        cap = parse_money(row["budget_cap"])
        used = parse_money(row["budget_used"] or "0")
        return 200, {
            "ok": True,
            "campaign_id": campaign_id,
            "currency": row["currency"],
            "budget_cap": q(cap, 2),
            "budget_used": q(used, 2),
            "budget_remaining": q(cap - used, 2),
            "orders_count": int(row["orders_count"] or 0),
        }

    # =====================================================================
    # #15 发放绑定单次优惠券
    # =====================================================================
    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        coupon_id = payload.get("coupon_id")
        if not coupon_id:
            raise ApiError(400, "INVALID_REQUEST", detail="coupon_id 必填")
        discount = parse_money(payload.get("discount_amount", "0"), "discount_amount")
        if discount < 0:
            raise ApiError(400, "INVALID_REQUEST", detail="券面折扣金额不可为负")
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, f"coupon_bind:{coupon_id}")
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            self.repo.upsert_coupon(conn, {
                "coupon_id": coupon_id,
                "campaign_id": payload.get("campaign_id"),
                "discount_amount": q(discount, 2),
                "user_id": payload.get("user_id"),
                "expires_at": payload.get("expires_at"),
                "status": "ISSUED",
                "bound_at": payload.get("recorded_at") or now_iso(),
            })
            resp = {"ok": True, "coupon_id": coupon_id,
                    "campaign_id": payload.get("campaign_id"), "status": "ISSUED"}
            self.repo.record_event(conn, f"coupon_bind:{coupon_id}", "coupon_bind", resp, now_iso())
        return 200, resp

    # =====================================================================
    # #16 商家/门店专属协议覆盖
    # =====================================================================
    def override_contract(self, payload: dict) -> tuple[int, dict]:
        contract_id = payload.get("contract_id")
        target_id = payload.get("target_id")
        target_type = payload.get("target_type")
        if not contract_id or not target_id or target_type not in ("MERCHANT", "STORE"):
            raise ApiError(400, "INVALID_REQUEST", detail="contract_id/target_id/target_type 非法")
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, f"contract:{contract_id}")
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            self.repo.upsert_contract(conn, {
                "contract_id": contract_id,
                "target_id": target_id,
                "target_type": target_type,
                "commission_tiers": payload.get("commission_tiers") or [],
                "settlement_delay_days": payload.get("settlement_delay_days"),
                "effective_from": payload.get("effective_from"),
                "effective_to": payload.get("effective_to"),
                "recorded_at": payload.get("recorded_at") or now_iso(),
            })
            resp = {"ok": True, "contract_id": contract_id, "target_id": target_id}
            self.repo.record_event(conn, f"contract:{contract_id}", "contract_override", resp, now_iso())
        return 200, resp

    # =====================================================================
    # #17 订单售后部分/全额退款（含乱序暂存 PENDING_ORDER）
    # =====================================================================
    def refund_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        refund_id = payload.get("refund_id")
        event_id = payload.get("event_id")
        reason = payload.get("reason")
        if not refund_id or not event_id:
            raise ApiError(400, "INVALID_REQUEST", detail="refund_id/event_id 必填")
        if reason not in REFUND_REASONS:
            raise ApiError(400, "INVALID_REQUEST", detail=f"非法退款原因 {reason!r}")
        try:
            refunded_at = parse_iso(payload.get("refunded_at"))
            recorded_at = parse_iso(payload.get("recorded_at")) or refunded_at
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        if refunded_at is None:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 refunded_at")

        event_key = f"order_refund:{event_id}"
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, event_key)
            if prev is not None:
                body = json_loads(prev["response_json"])
                body["duplicate"] = True
                return 200, body
            dup = self.repo.get_refund(conn, refund_id)
            if dup is not None:
                resp = {"ok": True, "refund_id": refund_id, "order_id": dup["order_id"],
                        "duplicate": True, "status": dup["status"]}
                self.repo.record_event(conn, event_key, "order_refund", resp, now_iso())
                return 200, resp

            order = self.repo.get_order(conn, order_id)
            if order is None or order["status"] != "COMPLETED":
                # 乱序早于完单/建单到达：暂存，完单落账后自动依序回冲
                self.repo.stage_order_event(conn, order_id, "REFUND", event_id,
                                            payload, iso_z_refund(refunded_at))
                resp = {"ok": True, "refund_id": refund_id, "order_id": order_id,
                        "duplicate": False, "status": "PENDING_ORDER"}
                self.repo.record_event(conn, event_key, "order_refund", resp, now_iso())
                return 202, resp

            resp = self._apply_refund(conn, order, payload)
            self.repo.record_event(conn, event_key, "order_refund", resp, now_iso())
            return 200, resp

    # =====================================================================
    # #18 查询订单历史退款列表
    # =====================================================================
    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            order = self.repo.get_order(conn, order_id)
            if order is None:
                raise ApiError(404, "NOT_FOUND", detail=f"订单不存在: {order_id}")
            snapshot = self.repo.get_org_snapshot(conn)
            if not self._can_view_order(conn, snapshot, self._actor(), order):
                raise ApiError(403, "FORBIDDEN")
            rows = self.repo.refunds_for_order(conn, order_id)
        as_of = parse_iso(query.get("as_of"))
        if as_of is not None:
            as_iso = iso_z_refund(as_of)
            rows = [r for r in rows if (r["refunded_at"] or "") <= as_iso]
        total = Decimal("0")
        items = []
        for r in rows:
            total += parse_money(r["total_amount"])
            items.append({
                "refund_id": r["refund_id"],
                "reason": r["reason"],
                "total_refund_to_customer": r["total_amount"],
                "status": r["status"],
                "refunded_at": r["refunded_at"],
            })
        return 200, {
            "ok": True,
            "order_id": order_id,
            "refund_count": len(items),
            "refunded_total": q(total, 2),
            "refunds": items,
        }

    # =====================================================================
    # 退款核心：责任归属分账 + 资金冲减 + 佣金回冲（含零尾差铁律）
    # =====================================================================
    def _apply_refund(self, conn, order, payload: dict) -> dict:
        create_payload = json_loads(order["payload_json"])
        refund_id = payload["refund_id"]
        reason = payload["reason"]
        refunded_at = iso_z_refund(parse_iso(payload.get("refunded_at")))
        recorded_at = iso_z_refund(parse_iso(payload.get("recorded_at"))
                                   or parse_iso(payload.get("refunded_at")))

        rule_row = self.repo.active_rule(conn, order["country"], order["settle_at"] or refunded_at)
        if rule_row is None:
            raise ApiError(404, "RULE_NOT_FOUND", detail="订单结算规则缺失")
        rule = self.repo.rule_from_row(rule_row)
        d = rule["currency_decimals"]
        currency = order["settle_currency"] or order["order_currency"]

        entries = self.repo.ledger_for_order(conn, order["order_id"])
        settle_entry = next((e for e in entries if e["entry_type"] == "SETTLEMENT"), None)
        if settle_entry is None:
            raise ApiError(409, "ORDER_NOT_SETTLED", detail="订单无完单结算分录，不可退款")
        original = json_loads(order["splits_json"] or "{}")

        goods_charged = parse_money(order["goods_charged"] or "0")
        coupon_total = sum(
            (parse_money(c.get("discount_amount", "0") if isinstance(c, dict) else "0")
             for c in create_payload.get("_normalized_coupons") or []), Decimal("0"))
        tax_amount = parse_money(original.get("tax_amount", "0"))
        customer_paid = parse_money(original.get("customer_paid", "0"))
        delivery_paid = parse_money(order["delivery_fee"] or "0")
        rider_orig = parse_money(original.get("rider_net", "0"))
        # 责任归属：ASSUME_LIABILITIES 过户生效后的新事件由承债新商家（及其代理）承担
        merchant_id, agent_id = self._merchant_for_new_event(conn, order, refunded_at)
        if merchant_id is None:
            merchant_id = order["merchant_id"]
        if agent_id is None:
            agent_id = order["agent_id"]
        rider_id = order["rider_id"]

        # 累计已退（超退防护）
        prev_rows = self.repo.refunds_for_order(conn, order["order_id"])
        sum_items = sum((parse_money(r["items_amount"]) for r in prev_rows), Decimal("0"))
        sum_deliv = sum((parse_money(r["delivery_amount"]) for r in prev_rows), Decimal("0"))
        sum_tax = sum((parse_money(r["tax_amount"]) for r in prev_rows), Decimal("0"))
        sum_total = sum((parse_money(r["total_amount"]) for r in prev_rows), Decimal("0"))

        zero = Decimal("0")
        items_ref = zero
        delivery_ref = zero
        tax_ref = zero

        if reason == "GOODWILL":
            total_ref = qd(parse_money(payload.get("total_refund_to_customer", "0"),
                                       "total_refund_to_customer"), d)
            if sum_total + total_ref > customer_paid:
                raise ApiError(409, "REFUND_EXCEEDS_LIMIT", detail="关怀赔付累计超出顾客实付")
        else:
            line_refs = payload.get("line_refunds") or []
            items_raw = payload.get("refund_items_amount")
            lines = create_payload.get("lines") or []
            customer_goods_payable = qd(goods_charged - coupon_total, d)  # 顾客商品实付上限

            if line_refs:
                per_line: list[tuple[str, Decimal]] = []
                for lr in line_refs:
                    amt = qd(parse_money(lr.get("refund_amount", "0"), "line_refund"), d)
                    if amt < 0:
                        raise ApiError(400, "INVALID_AMOUNT", detail="行退款金额不可为负")
                    per_line.append((lr.get("line_id"), amt))
                items_ref = sum((a for _, a in per_line), Decimal("0"))
                tax_base_rows = []
                for lid, amt in per_line:
                    ln = next((x for x in lines if x.get("line_id") == lid), None)
                    tax_base_rows.append((amt, _line_rate(ln, rule)))
            elif items_raw is not None:
                items_ref = qd(parse_money(items_raw, "refund_items_amount"), d)
                remaining = qd(customer_goods_payable - sum_items, d)
                if items_ref > remaining:
                    raise ApiError(409, "REFUND_EXCEEDS_LIMIT", detail="商品退款超出剩余可退")
                weights = [max(parse_money(x.get("unit_price", "0"))
                               * parse_money(x.get("qty", 0)), Decimal("0")) for x in lines]
                parts = allocate_proportional(items_ref, weights, d) if weights else []
                tax_base_rows = [(p, _line_rate(ln, rule)) for p, ln in zip(parts, lines)]
            else:
                raise ApiError(400, "INVALID_REQUEST", detail="必须提供 line_refunds 或 refund_items_amount")

            if items_ref < 0:
                raise ApiError(400, "INVALID_AMOUNT", detail="商品退款金额不可为负")
            if sum_items + items_ref > customer_goods_payable:
                raise ApiError(409, "REFUND_EXCEEDS_LIMIT", detail="商品退款累计超出顾客实付商品额")

            delivery_ref = qd(parse_money(payload.get("refund_delivery_amount", "0"),
                                          "refund_delivery_amount"), d)
            if delivery_ref < 0 or sum_deliv + delivery_ref > delivery_paid:
                raise ApiError(409, "REFUND_EXCEEDS_LIMIT", detail="配送费退款超出顾客实付配送费")

            tax_raw = payload.get("refund_tax_amount")
            if tax_raw is not None:
                tax_ref = qd(parse_money(tax_raw, "refund_tax_amount"), d)
            else:
                # 按行退额与其品类税率计算可退税
                tax_ref = qd(sum(
                    (amt * rate / (Decimal("1") + rate) if rule["tax_mode"] == "INCLUSIVE" else amt * rate)
                    for amt, rate in tax_base_rows), d)
            if tax_ref < 0 or sum_tax + tax_ref > tax_amount:
                raise ApiError(409, "REFUND_EXCEEDS_LIMIT", detail="税款退款超出原单税额")

            total_raw = payload.get("total_refund_to_customer")
            if total_raw is not None:
                total_ref = qd(parse_money(total_raw, "total_refund_to_customer"), d)
            else:
                # INCLUSIVE 商品退款额本身已含税；EXCLUSIVE 税另计
                total_ref = qd(items_ref + delivery_ref, d) if rule["tax_mode"] == "INCLUSIVE" \
                    else qd(items_ref + delivery_ref + tax_ref, d)
            if sum_total + total_ref > customer_paid:
                raise ApiError(409, "REFUND_EXCEEDS_LIMIT", detail="退款累计超出顾客实付")

        # 中途故障注入点
        stage_fault = get_fault_stage()
        if stage_fault:
            check_stage_fault(stage_fault)

        # ---------------- 责任归属五方分账（和恒为 -total_ref） ----------------
        deltas = {
            "merchant_net": Decimal("0"), "platform_net": Decimal("0"),
            "agent_net": Decimal("0"), "rider_net": Decimal("0"),
            "tax_amount": Decimal("0"),
        }
        if reason == "GOODWILL":
            deltas["platform_net"] = -total_ref  # 平台关怀全额承担，商家/税不变
        elif reason == "ORDER_ABORTED":
            tax_mode = rule["tax_mode"]
            net_ref = qd(items_ref - tax_ref, d) if tax_mode == "INCLUSIVE" else items_ref
            goods_net_orig = parse_money(order["goods_net"] or "0")
            lam = net_ref / goods_net_orig if goods_net_orig > 0 else Decimal("0")
            pc_orig = parse_money(_pure_commission_of(conn, order["order_id"], merchant_id or "",
                                                      order["period"] or "", "pc"))
            ac_orig = parse_money(_pure_commission_of(conn, order["order_id"], merchant_id or "",
                                                      order["period"] or "", "ac"))
            pc_ref = qd(pc_orig * lam, d)
            ac_ref = qd(ac_orig * lam, d)
            rider_ded = qd(rider_orig * delivery_ref / delivery_paid, d) if delivery_paid > 0 else zero
            deltas["merchant_net"] = qd(-(net_ref - pc_ref - ac_ref), d)
            deltas["platform_net"] = qd(-(pc_ref + (delivery_ref - rider_ded)), d)
            deltas["agent_net"] = -ac_ref
            deltas["rider_net"] = -rider_ded
            deltas["tax_amount"] = -tax_ref
            # 记佣金回冲负项（供月度阶梯重算）
            if pc_ref != 0 or ac_ref != 0:
                self.repo.insert_commission_record(conn, {
                    "order_id": order["order_id"], "merchant_id": merchant_id,
                    "period": order["period"], "currency": currency,
                    "platform_commission": str(-pc_ref), "agent_commission": str(-ac_ref),
                    "kind": "REFUND_REV", "occurred_at": refunded_at, "recorded_at": recorded_at,
                })
        else:  # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY：骑手分文不扣
            tax_mode = rule["tax_mode"]
            net_ref = qd(items_ref - tax_ref, d) if tax_mode == "INCLUSIVE" else items_ref
            deltas["merchant_net"] = qd(-(net_ref + delivery_ref), d)  # 商品净退+配送窟窿均由商家担
            deltas["tax_amount"] = -tax_ref

        cash_delta = -total_ref
        drift = cash_delta - sum(deltas.values())
        if drift != 0:
            deltas["platform_net"] += drift  # 零尾差铁律：残差由平台吸收，杜绝 ±1 分死账

        refund_period = self._route_period(conn, order["country"],
                                           order["period"] or period_of(parse_iso(refunded_at)),
                                           refunded_at, recorded_at)
        self.repo.insert_ledger_entry(conn, {
            "order_id": order["order_id"],
            "entry_type": "REFUND",
            "period": refund_period,
            "currency": currency,
            "country": order["country"],
            "merchant_id": merchant_id,
            "agent_id": agent_id,
            "rider_id": rider_id,
            "merchant_delta": q(deltas["merchant_net"], d),
            "platform_delta": q(deltas["platform_net"], d),
            "agent_delta": q(deltas["agent_net"], d),
            "rider_delta": q(deltas["rider_net"], d),
            "tax_delta": q(deltas["tax_amount"], d),
            "customer_cash_delta": q(cash_delta, d),
            "occurred_at": refunded_at,
            "recorded_at": recorded_at,
            "explanation": f"Refund {reason} ({refund_id})",
        })
        # 资金冲减：负 delta 依次扣 pending → 可用 settled → 穿仓入 debt
        for entity, field in (
            (merchant_id, "merchant_net"),
            (agent_id, "agent_net"),
            (rider_id, "rider_net"),
            (PLATFORM_ENTITY, "platform_net"),
        ):
            val = deltas[field]
            if entity and val < 0:
                if field == "merchant_net" and entity == merchant_id:
                    self.repo.debit_merchant_with_pool(conn, entity, currency, str(-val))
                else:
                    self.repo.debit_entity_balance(conn, entity, currency, str(-val))
            elif entity and val > 0:
                self.repo.credit_pending(conn, entity, currency, str(val))
        if merchant_id:
            self._auto_offset_debt(conn, merchant_id, currency)

        self.repo.insert_refund(conn, {
            "refund_id": refund_id,
            "order_id": order["order_id"],
            "event_id": payload.get("event_id"),
            "reason": reason,
            "items_amount": q(items_ref, d),
            "delivery_amount": q(delivery_ref, d),
            "tax_amount": q(tax_ref, d),
            "total_amount": q(total_ref, d),
            "status": "APPLIED",
            "refunded_at": refunded_at,
            "recorded_at": recorded_at,
        })
        return {"ok": True, "refund_id": refund_id, "order_id": order["order_id"],
                "duplicate": False, "status": "APPLIED"}

    # =====================================================================
    # #19 已完单追加骑手补贴（平台与代理按比例共担，五方变动和为 0）
    # =====================================================================
    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        adjustment_id = payload.get("adjustment_id")
        event_id = payload.get("event_id")
        if not adjustment_id:
            raise ApiError(400, "INVALID_REQUEST", detail="adjustment_id 必填")
        try:
            extra = qd(parse_money(payload.get("extra_rider_payout", "0"), "extra_rider_payout"), 2)
            ps = parse_money(payload.get("platform_share_ratio", "0"))
            as_ = parse_money(payload.get("agent_share_ratio", "0"))
            occurred_at = parse_iso(payload.get("occurred_at"))
            recorded_at = parse_iso(payload.get("recorded_at")) or occurred_at
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        if ps + as_ != Decimal("1"):
            raise ApiError(400, "INVALID_REQUEST", detail="platform_share_ratio + agent_share_ratio 必须为 1")
        if extra < 0:
            raise ApiError(400, "INVALID_REQUEST", detail="补贴金额不可为负")

        event_key = f"adjust_delivery:{event_id or adjustment_id}"
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, event_key)
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            if self.repo.get_delivery_adjustment(conn, adjustment_id) is not None:
                resp = {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id,
                        "duplicate": True}
                self.repo.record_event(conn, event_key, "adjust_delivery", resp, now_iso())
                return 200, resp
            order = self.repo.get_order(conn, order_id)
            if order is None:
                raise ApiError(404, "NOT_FOUND", detail=f"订单不存在: {order_id}")
            if order["status"] != "COMPLETED":
                raise ApiError(409, "ORDER_NOT_COMPLETED", detail="仅已完单订单可追加骑手补贴")

            currency = order["settle_currency"] or order["order_currency"]
            d = 2
            plat_share = qd(extra * ps, d)
            agent_share = qd(extra - plat_share, d)
            rider_id = order["rider_id"]
            merchant_id = order["merchant_id"]
            agent_id = order["agent_id"]

            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)

            self.repo.insert_ledger_entry(conn, {
                "order_id": order_id,
                "entry_type": "ADJUST_DELIVERY",
                "period": self._route_period(conn, order["country"],
                                             order["period"] or period_of(parse_iso(payload.get("occurred_at") or now_iso())),
                                             payload.get("occurred_at") or now_iso(), recorded_at),
                "currency": currency,
                "country": order["country"],
                "merchant_id": merchant_id,
                "agent_id": agent_id,
                "rider_id": rider_id,
                "merchant_delta": "0",
                "platform_delta": str(-plat_share),
                "agent_delta": str(-agent_share),
                "rider_delta": str(extra),
                "tax_delta": "0",
                "customer_cash_delta": "0",
                "occurred_at": iso_z_refund(occurred_at),
                "recorded_at": iso_z_refund(recorded_at),
                "explanation": f"Rider delivery adjustment: {payload.get('reason', '')}",
            })
            if rider_id and extra > 0:
                self.repo.credit_pending(conn, rider_id, currency, str(extra))
            if plat_share > 0:
                self.repo.debit_entity_balance(conn, PLATFORM_ENTITY, currency, str(plat_share))
            if agent_share > 0 and agent_id:
                self.repo.debit_entity_balance(conn, agent_id, currency, str(agent_share))

            self.repo.insert_delivery_adjustment(conn, {
                "adjustment_id": adjustment_id,
                "order_id": order_id,
                "event_id": event_id,
                "extra_rider_payout": str(extra),
                "platform_share": str(plat_share),
                "agent_share": str(agent_share),
                "reason": payload.get("reason"),
                "occurred_at": iso_z_refund(occurred_at),
                "recorded_at": iso_z_refund(recorded_at),
            })
            resp = {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id,
                    "duplicate": False}
            self.repo.record_event(conn, event_key, "adjust_delivery", resp, now_iso())
            return 200, resp

    # =====================================================================
    # #20 立案冻结 / #21 仲裁结案 / #22 争议详情
    # =====================================================================
    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        dispute_id = payload.get("dispute_id")
        merchant_id = payload.get("merchant_id")
        if not dispute_id or not merchant_id:
            raise ApiError(400, "INVALID_REQUEST", detail="dispute_id/merchant_id 必填")
        try:
            freeze = qd(parse_money(payload.get("freeze_amount", "0"), "freeze_amount"), 2)
            currency = payload.get("currency") or ""
            opened_at = parse_iso(payload.get("opened_at"))
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        if freeze < 0:
            raise ApiError(400, "INVALID_REQUEST", detail="冻结金额不可为负")
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, f"dispute_open:{dispute_id}")
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            if self.repo.get_dispute(conn, dispute_id) is not None:
                resp = {"ok": True, "dispute_id": dispute_id, "status": "OPEN",
                        "frozen_amount": q(freeze, 2), "duplicate": True}
                self.repo.record_event(conn, f"dispute_open:{dispute_id}", "dispute_open",
                                       resp, now_iso())
                return 200, resp
            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)
            self.repo.insert_dispute(conn, {
                "dispute_id": dispute_id,
                "order_id": payload.get("order_id"),
                "merchant_id": merchant_id,
                "currency": currency,
                "freeze_amount": str(freeze),
                "status": "OPEN",
                "opened_at": iso_z_refund(opened_at),
            })
            if freeze > 0:
                # 可超额挂冻风控额度：frozen 独立记账，available 随公式减少但不可为负
                self.repo.adjust_frozen(conn, merchant_id, currency, str(freeze))
            resp = {"ok": True, "dispute_id": dispute_id, "status": "OPEN",
                    "frozen_amount": q(freeze, 2), "duplicate": False}
            self.repo.record_event(conn, f"dispute_open:{dispute_id}", "dispute_open",
                                   resp, now_iso())
            return 200, resp

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        event_id = payload.get("event_id")
        verdict = payload.get("verdict")
        if not event_id:
            raise ApiError(400, "INVALID_REQUEST", detail="event_id 必填")
        if verdict not in VERDICTS:
            raise ApiError(400, "INVALID_REQUEST", detail=f"非法仲裁结论 {verdict!r}")
        try:
            penalty = qd(parse_money(payload.get("penalty_total", "0"), "penalty_total"), 2)
            ratio = parse_money(payload.get("merchant_penalty_ratio", "1"))
            occurred_at = parse_iso(payload.get("occurred_at"))
            recorded_at = parse_iso(payload.get("recorded_at")) or occurred_at
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        if penalty < 0:
            raise ApiError(400, "INVALID_REQUEST", detail="罚没金额不可为负")

        event_key = f"dispute_resolve:{event_id}"
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, event_key)
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            dispute = self.repo.get_dispute(conn, dispute_id)
            if dispute is None:
                raise ApiError(404, "NOT_FOUND", detail=f"争议不存在: {dispute_id}")
            if dispute["status"] == "RESOLVED":
                resp = {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED",
                        "verdict": dispute["verdict"], "duplicate": True}
                self.repo.record_event(conn, event_key, "dispute_resolve", resp, now_iso())
                return 200, resp

            currency = dispute["currency"]
            dispute_country = None
            if dispute["order_id"]:
                _odr0 = self.repo.get_order(conn, dispute["order_id"])
                if _odr0 is not None:
                    dispute_country = _odr0["country"]
            merchant_id = dispute["merchant_id"]
            freeze = parse_money(dispute["freeze_amount"] or "0")
            # 争议扣罚责任归属：ASSUME 过户生效后的新事件由承债新商家承担
            if dispute["order_id"]:
                _odr = self.repo.get_order(conn, dispute["order_id"])
                if _odr is not None:
                    _m, _a = self._merchant_for_new_event(conn, _odr, iso_z3(occurred_at))
                    if _m is not None:
                        merchant_id = _m
            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)

            deltas = {"merchant_net": Decimal("0"), "platform_net": Decimal("0"),
                      "agent_net": Decimal("0"), "rider_net": Decimal("0"),
                      "tax_amount": Decimal("0")}
            if verdict == "MERCHANT_PENALTY":
                deltas["merchant_net"] = -penalty
                deltas["platform_net"] = penalty
            elif verdict == "SPLIT_LIABILITY":
                m_part = qd(penalty * ratio, 2)
                a_part = qd(penalty - m_part, 2)
                deltas["merchant_net"] = -m_part
                deltas["agent_net"] = -a_part
                deltas["platform_net"] = penalty  # 商代共担连带罚没合计转入平台风控科目

            drift = -sum(deltas.values())
            if drift != 0:
                deltas["platform_net"] += drift

            self.repo.insert_ledger_entry(conn, {
                "order_id": dispute["order_id"],
                "entry_type": "DISPUTE_PENALTY",
                "period": self._route_period(conn, dispute_country,
                                             period_of(parse_iso(occurred_at)) if occurred_at else now_iso()[:7],
                                             iso_z3(occurred_at), iso_z3(recorded_at)),
                "currency": currency,
                "country": dispute_country,
                "merchant_id": merchant_id,
                "agent_id": None,
                "rider_id": None,
                "merchant_delta": q(deltas["merchant_net"], 2),
                "platform_delta": q(deltas["platform_net"], 2),
                "agent_delta": q(deltas["agent_net"], 2),
                "rider_delta": "0",
                "tax_delta": q(deltas["tax_amount"], 2),
                "customer_cash_delta": "0",
                "occurred_at": iso_z_refund(occurred_at),
                "recorded_at": iso_z_refund(recorded_at),
                "explanation": f"Dispute {dispute_id} resolved: {verdict}",
            })
            if deltas["merchant_net"] < 0 and merchant_id:
                self.repo.debit_merchant_with_pool(conn, merchant_id, currency,
                                                   str(-deltas["merchant_net"]))
            if deltas["agent_net"] < 0 and dispute["order_id"]:
                agent = self._dispute_agent(conn, dispute["order_id"])
                if agent:
                    self.repo.debit_entity_balance(conn, agent, currency, str(-deltas["agent_net"]))
            if deltas["platform_net"] > 0:
                self.repo.credit_pending(conn, PLATFORM_ENTITY, currency,
                                         str(deltas["platform_net"]))
            if freeze > 0:
                self.repo.adjust_frozen(conn, merchant_id, currency, str(-freeze))

            self.repo.update_dispute(conn, dispute_id, {
                "status": "RESOLVED",
                "verdict": verdict,
                "penalty_total": q(penalty, 2),
                "resolved_at": iso_z_refund(recorded_at),
            })
            resp = {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED",
                    "verdict": verdict, "duplicate": False}
            self.repo.record_event(conn, event_key, "dispute_resolve", resp, now_iso())
            return 200, resp

    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            dispute = self.repo.get_dispute(conn, dispute_id)
            if dispute is None:
                raise ApiError(404, "NOT_FOUND", detail=f"争议不存在: {dispute_id}")
            snapshot = self.repo.get_org_snapshot(conn)
            if not self._can_view_entity(conn, snapshot, self._actor(), dispute["merchant_id"]):
                raise ApiError(403, "FORBIDDEN")
        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "order_id": dispute["order_id"],
            "merchant_id": dispute["merchant_id"],
            "currency": dispute["currency"],
            "status": dispute["status"],
            "verdict": dispute["verdict"],
            "frozen_amount": dispute["freeze_amount"] if dispute["status"] == "OPEN" else q(Decimal("0"), 2),
            "penalty_total": dispute["penalty_total"] or q(Decimal("0"), 2),
        }

    def _dispute_agent(self, conn, order_id: str) -> str | None:
        order = self.repo.get_order(conn, order_id)
        return order["agent_id"] if order is not None else None

    # =====================================================================
    # #23 扣收商家增值服务费
    # =====================================================================
    def value_added_charge(self, payload: dict) -> tuple[int, dict]:
        charge_id = payload.get("charge_id")
        merchant_id = payload.get("merchant_id")
        if not charge_id or not merchant_id:
            raise ApiError(400, "INVALID_REQUEST", detail="charge_id/merchant_id 必填")
        try:
            ex_tax = qd(parse_money(payload.get("amount_ex_tax", "0"), "amount_ex_tax"), 2)
            rate = parse_money(payload.get("tax_rate", "0"))
            tax = qd(ex_tax * rate, 2)
            occurred_at = parse_iso(payload.get("occurred_at"))
            recorded_at = parse_iso(payload.get("recorded_at")) or occurred_at
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        currency = payload.get("currency") or ""

        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, f"vas:{charge_id}")
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            if self.repo.get_vas_charge(conn, charge_id) is not None:
                resp = {"ok": True, "charge_id": charge_id,
                        "total_charged": q(ex_tax + tax, 2), "debt_incurred": "0.00",
                        "duplicate": True}
                self.repo.record_event(conn, f"vas:{charge_id}", "vas_charge", resp, now_iso())
                return 200, resp

            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)

            total = qd(ex_tax + tax, 2)
            debt_new = Decimal("0")
            if total > 0:
                debt_new = qd(parse_money(self.repo.debit_merchant_with_pool(
                    conn, merchant_id, currency, str(total))), 2)
            if ex_tax > 0:
                self.repo.credit_pending(conn, PLATFORM_ENTITY, currency, str(ex_tax))

            self.repo.insert_ledger_entry(conn, {
                "order_id": None,
                "entry_type": "VAS_CHARGE",
                "period": self._route_period(conn, payload.get("country"),
                                             period_of(parse_iso(occurred_at)) if occurred_at else now_iso()[:7],
                                             iso_z3(occurred_at), iso_z3(recorded_at)),
                "currency": currency,
                "country": payload.get("country"),
                "merchant_id": merchant_id,
                "agent_id": None,
                "rider_id": None,
                "merchant_delta": str(-total),
                "platform_delta": str(ex_tax),
                "agent_delta": "0",
                "rider_delta": "0",
                "tax_delta": str(tax),
                "customer_cash_delta": "0",
                "occurred_at": iso_z_refund(occurred_at),
                "recorded_at": iso_z_refund(recorded_at),
                "explanation": f"Value-added charge {payload.get('service_type', '')} ({charge_id})",
            })
            self.repo.insert_vas_charge(conn, {
                "charge_id": charge_id,
                "merchant_id": merchant_id,
                "country": payload.get("country"),
                "currency": currency,
                "service_type": payload.get("service_type"),
                "amount_ex_tax": str(ex_tax),
                "tax_amount": str(tax),
                "debt_incurred": str(debt_new),
                "occurred_at": iso_z_refund(occurred_at),
                "recorded_at": iso_z_refund(recorded_at),
            })
            resp = {"ok": True, "charge_id": charge_id, "total_charged": q(total, 2),
                    "debt_incurred": q(debt_new, 2), "duplicate": False}
            self.repo.record_event(conn, f"vas:{charge_id}", "vas_charge", resp, now_iso())
            return 200, resp

    # =====================================================================
    # #24 穿仓欠款主动追偿
    # =====================================================================
    def debt_clawback(self, payload: dict) -> tuple[int, dict]:
        clawback_id = payload.get("clawback_id")
        merchant_id = payload.get("merchant_id")
        currency = payload.get("currency")
        if not clawback_id or not merchant_id or not currency:
            raise ApiError(400, "INVALID_REQUEST", detail="clawback_id/merchant_id/currency 必填")
        try:
            recorded_at = parse_iso(payload.get("recorded_at"))
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        rec_iso = iso_z_refund(recorded_at) if recorded_at else now_iso()

        with self.db.transaction() as conn:
            prev = self.repo.get_clawback(conn, clawback_id)
            if prev is not None:
                return 200, {"ok": True, "clawback_id": clawback_id,
                             "merchant_id": merchant_id,
                             "recovered_amount": prev["recovered_amount"],
                             "remaining_debt": prev["remaining_debt"], "duplicate": True}

            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)

            # 1) 提前结转该商家名下已满担保期的待结算款
            for order in self.repo.pending_for_merchant(conn, merchant_id, currency):
                if order["release_due"] is None or order["release_due"] > rec_iso:
                    continue
                entries = self.repo.ledger_for_order(conn, order["order_id"])
                if not entries:
                    continue
                e = entries[-1]
                for field, entity in (
                    ("merchant_delta", e["merchant_id"]),
                    ("agent_delta", e["agent_id"]),
                    ("rider_delta", e["rider_id"]),
                    ("platform_delta", PLATFORM_ENTITY),
                ):
                    val = parse_money(e[field] or "0")
                    if entity and val > 0:
                        self.repo.move_pending_to_settled(conn, entity, currency, str(val))
                self.repo.update_order_settlement(conn, order["order_id"], {
                    "funds_stage": "RELEASED", "released": 1,
                })

            # 2) 可用已结算资金（扣冻结与提现在途）冲抵穿仓欠款
            row = self.repo.get_account(conn, merchant_id, currency)
            debt = parse_money(row["debt_balance"] or "0") if row else Decimal("0")
            settled = parse_money(row["settled_balance"] or "0") if row else Decimal("0")
            frozen = parse_money(row["frozen_balance"] or "0") if row else Decimal("0")
            pw = parse_money(row["pending_withdrawal"] or "0") if row else Decimal("0")
            available = max(Decimal("0"), settled - frozen - pw)
            recover = min(debt, available)
            if recover > 0:
                self.repo.clawback_settle(conn, merchant_id, currency, str(recover))

            remaining = debt - recover
            self.repo.insert_clawback(conn, {
                "clawback_id": clawback_id,
                "merchant_id": merchant_id,
                "currency": currency,
                "recovered_amount": q(recover, 2),
                "remaining_debt": q(remaining, 2),
                "recorded_at": rec_iso,
            })
            return 200, {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                         "recovered_amount": q(recover, 2), "remaining_debt": q(remaining, 2),
                         "duplicate": False}

    # =====================================================================
    # #25 月度超额累进阶梯清算回补（多退少补，三方差额和恒为 0）
    # =====================================================================
    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        settlement_id = payload.get("settlement_id")
        country = payload.get("country")
        period = payload.get("period")
        if not settlement_id or not country or not period:
            raise ApiError(400, "INVALID_REQUEST", detail="settlement_id/country/period 必填")
        try:
            settled_at = parse_iso(payload.get("settled_at"))
            recorded_at = parse_iso(payload.get("recorded_at")) or settled_at
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        settle_iso = iso_z_refund(settled_at) if settled_at else now_iso()

        with self.db.transaction() as conn:
            prev = self.repo.get_period_adjustment(conn, settlement_id)
            if prev is not None:
                return 200, {"ok": True, "settlement_id": settlement_id, "period": period,
                             "adjusted_merchants_count": len(json_loads(prev["adjustments_json"])),
                             "adjustments": json_loads(prev["adjustments_json"]), "duplicate": True}

            stage_fault = get_fault_stage()
            if stage_fault:
                check_stage_fault(stage_fault)

            rule_row = self.repo.active_rule(conn, country, settle_iso)
            rule = self.repo.rule_from_row(rule_row) if rule_row is not None else None

            adjustments = []
            for merchant_id in self.repo.period_merchant_ids(conn, country, period):
                # 该月最终真实有效净成交额：完单有效 GMV 之和 - 退款净额冲回
                orders = self.repo.month_completed_orders(conn, merchant_id, period)
                final_gmv = Decimal("0")
                currency = None
                order_ids = set()
                for o in orders:
                    eff = parse_money(o["effective_gmv"] or o["goods_net"] or "0")
                    final_gmv += eff
                    currency = currency or o["settle_currency"] or o["order_currency"]
                    order_ids.add(o["order_id"])
                if currency is None:
                    currency = rule["settlement_currency"] if rule else "EUR"
                d = rule["currency_decimals"] if rule else 2

                # 退款净额冲回（按订单归属期）
                refunds = conn.execute(
                    "SELECT r.items_amount, r.tax_amount, r.reason, o.rule_id_used"
                    " FROM refunds r JOIN orders o ON o.order_id=r.order_id"
                    " WHERE o.merchant_id=? AND o.period=?",
                    (merchant_id, period),
                ).fetchall()
                for r in refunds:
                    items = parse_money(r["items_amount"])
                    tax = parse_money(r["tax_amount"])
                    net_ref = (items - tax) if _tax_mode_of(conn, r["rule_id_used"]) == "INCLUSIVE" \
                        else items
                    final_gmv -= net_ref

                tiers, _delay = self._resolve_commission(conn, rule or {
                    "commission_tiers": [], "settlement_delay_days": 0,
                }, None, merchant_id, settle_iso)
                expected_pc, expected_ac = marginal_commission(tiers, Decimal("0"),
                                                               max(Decimal("0"), final_gmv))
                expected_pc = qd(expected_pc, d)
                expected_ac = qd(expected_ac, d)
                actual_pc, actual_ac = self.repo.commission_sums(conn, merchant_id, period)
                delta_pc = qd(expected_pc - actual_pc, d)
                delta_ac = qd(expected_ac - actual_ac, d)
                if delta_pc == 0 and delta_ac == 0:
                    continue
                delta_merchant = qd(-(delta_pc + delta_ac), d)

                self.repo.insert_ledger_entry(conn, {
                    "order_id": None,
                    "entry_type": "ADJUSTMENT",
                    "period": self._route_period(conn, country, period, settle_iso, iso_z3(recorded_at)),
                    "currency": currency,
                    "country": country,
                    "merchant_id": merchant_id,
                    "agent_id": None,
                    "rider_id": None,
                    "merchant_delta": str(delta_merchant),
                    "platform_delta": str(delta_pc),
                    "agent_delta": str(delta_ac),
                    "rider_delta": "0",
                    "tax_delta": "0",
                    "customer_cash_delta": "0",
                    "occurred_at": settle_iso,
                    "recorded_at": iso_z_refund(recorded_at),
                    "explanation": f"Monthly bracket settlement ({settlement_id})",
                })
                self.repo.insert_commission_record(conn, {
                    "order_id": None, "merchant_id": merchant_id, "period": period,
                    "currency": currency,
                    "platform_commission": str(delta_pc), "agent_commission": str(delta_ac),
                    "kind": "BRACKET_ADJ", "occurred_at": settle_iso,
                    "recorded_at": iso_z_refund(recorded_at),
                })
                if delta_merchant > 0:
                    self.repo.credit_pending(conn, merchant_id, currency, str(delta_merchant))
                else:
                    self.repo.debit_merchant_with_pool(conn, merchant_id, currency, str(-delta_merchant))
                if delta_pc > 0:
                    self.repo.credit_pending(conn, PLATFORM_ENTITY, currency, str(delta_pc))
                elif delta_pc < 0:
                    self.repo.debit_entity_balance(conn, PLATFORM_ENTITY, currency, str(-delta_pc))
                if delta_ac > 0:
                    agent_id = self._merchant_agent(conn, merchant_id)
                    if agent_id:
                        self.repo.credit_pending(conn, agent_id, currency, str(delta_ac))
                elif delta_ac < 0:
                    agent_id = self._merchant_agent(conn, merchant_id)
                    if agent_id:
                        self.repo.debit_entity_balance(conn, agent_id, currency, str(-delta_ac))

                adjustments.append({
                    "merchant_id": merchant_id,
                    "currency": currency,
                    "delta_merchant_net": str(delta_merchant),
                    "delta_platform_net": str(delta_pc),
                    "delta_agent_net": str(delta_ac),
                })

            self.repo.insert_period_adjustment(conn, {
                "settlement_id": settlement_id,
                "country": country,
                "period": period,
                "adjustments": adjustments,
                "settled_at": settle_iso,
                "recorded_at": iso_z_refund(recorded_at),
            })
            return 200, {"ok": True, "settlement_id": settlement_id, "period": period,
                         "adjusted_merchants_count": len(adjustments),
                         "adjustments": adjustments, "duplicate": False}

    def _merchant_agent(self, conn, merchant_id: str) -> str | None:
        snapshot = self.repo.get_org_snapshot(conn)
        row = snapshot.get(merchant_id)
        if row is not None and row.get("parent_id"):
            parent = snapshot.get(row["parent_id"])
            if parent is not None and parent["node_type"] == "AGENT":
                return parent["node_id"]
        return None

    # =====================================================================
    # #26 组织视角账本汇总查询
    # =====================================================================
    def org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        mode = (query.get("attribution_mode") or "OCCURRENCE").upper()
        if mode not in ("OCCURRENCE", "CURRENT"):
            raise ApiError(400, "INVALID_REQUEST", detail=f"非法 attribution_mode {mode}")
        period = query.get("period")
        as_of = parse_iso(query.get("as_of"))
        with self.db.transaction(immediate=False) as conn:
            snapshot = self.repo.get_org_snapshot(conn)
            if org_id not in snapshot:
                raise ApiError(404, "NOT_FOUND", detail=f"组织节点不存在: {org_id}")
            if not self.repo.can_view(snapshot, self._actor(), org_id):
                raise ApiError(403, "FORBIDDEN")
            subtree_ids = set(self.repo.subtree(snapshot, org_id))
            entries = conn.execute(
                "SELECT * FROM ledger_entries ORDER BY entry_seq").fetchall()
            order_map = {o["order_id"]: o for o in conn.execute(
                "SELECT * FROM orders").fetchall()}
        as_iso = iso_z_refund(as_of) if as_of else None
        totals: dict[str, dict[str, Decimal]] = {}
        out_entries = []
        for e in entries:
            if period and e["period"] != period:
                continue
            if as_iso and (e["recorded_at"] or "") > as_iso:
                continue
            if mode == "OCCURRENCE":
                match = (e["merchant_id"] in subtree_ids or e["agent_id"] in subtree_ids
                         or e["rider_id"] in subtree_ids)
            else:
                o = order_map.get(e["order_id"]) if e["order_id"] else None
                if o is not None:
                    cur_m = o["merchant_id"]
                    cur_a = o["agent_id"]
                else:
                    cur_m = e["merchant_id"]
                    cur_a = e["agent_id"]
                match = (cur_m in subtree_ids or cur_a in subtree_ids
                         or (e["rider_id"] in subtree_ids))
            if not match:
                continue
            ccy = e["currency"]
            bucket = totals.setdefault(ccy, {k: Decimal("0") for k in (
                "merchant_delta", "platform_delta", "agent_delta", "rider_delta",
                "tax_delta", "customer_cash_delta")})
            for k in bucket:
                bucket[k] += parse_money(e[k] or "0")
            out_entries.append(_entry_view(e))
        return 200, {
            "ok": True,
            "org_id": org_id,
            "attribution_mode": mode,
            "entry_count": len(out_entries),
            "totals_by_currency": {c: {k: str(v) for k, v in b.items()} for c, b in totals.items()},
            "entries": out_entries,
        }

    # =====================================================================
    # #27 骑手收入对账单查询
    # =====================================================================
    def rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        period = query.get("period")
        with self.db.transaction(immediate=False) as conn:
            rider = self.repo.get_rider(conn, rider_id)
            if rider is None:
                raise ApiError(404, "NOT_FOUND", detail=f"骑手不存在: {rider_id}")
            snapshot = self.repo.get_org_snapshot(conn)
            actor = self._actor()
            allowed = actor == "HQ" or actor == rider_id
            if not allowed:
                allowed = actor in self.repo.ancestors_of(snapshot, rider["agent_id"])
            if not allowed:
                raise ApiError(403, "FORBIDDEN")
            entries = conn.execute(
                "SELECT * FROM ledger_entries WHERE rider_id=? ORDER BY entry_seq",
                (rider_id,)).fetchall()
            balances: dict[str, tuple[Decimal, Decimal]] = {}
            for acc in conn.execute(
                "SELECT * FROM accounts WHERE entity_id=?", (rider_id,)
            ).fetchall():
                balances[acc["currency"]] = (
                    parse_money(acc["pending_balance"] or "0"),
                    parse_money(acc["settled_balance"] or "0"),
                )
        as_of = parse_iso(query.get("as_of"))
        as_iso = iso_z_refund(as_of) if as_of else None
        currency = query.get("currency")
        totals: dict[str, Decimal] = {}
        completed = 0
        cancelled_comp = 0
        for e in entries:
            if as_iso and (e["recorded_at"] or "") > as_iso:
                continue
            ccy = e["currency"]
            if period and e["period"] != period:
                continue
            val = parse_money(e["rider_delta"] or "0")
            totals[ccy] = totals.get(ccy, Decimal("0")) + val
            if e["entry_type"] == "SETTLEMENT" and val > 0:
                completed += 1
            if e["entry_type"] == "CANCEL_SETTLEMENT" and val > 0:
                cancelled_comp += 1
        if not currency:
            currency = max(totals, key=lambda c: abs(totals[c])) if totals else "EUR"
        pend, settd = balances.get(currency, (Decimal("0"), Decimal("0")))
        return 200, {
            "ok": True,
            "rider_id": rider_id,
            "currency": currency,
            "pending_balance": q(pend, 2),
            "settled_balance": q(settd, 2),
            "total_earned": q(totals.get(currency, Decimal("0")), 2),
            "completed_orders_count": completed,
            "cancelled_comp_count": cancelled_comp,
        }

    # =====================================================================
    # #28 商家月度税务与发票预览单
    # =====================================================================
    def merchant_invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        period = query.get("period")
        if not period:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 period 参数（YYYY-MM）")
        with self.db.transaction(immediate=False) as conn:
            snapshot = self.repo.get_org_snapshot(conn)
            if merchant_id not in snapshot:
                raise ApiError(404, "NOT_FOUND", detail=f"商家不存在: {merchant_id}")
            if not self.repo.can_view(snapshot, self._actor(), merchant_id):
                raise ApiError(403, "FORBIDDEN")
            entries = conn.execute(
                "SELECT * FROM ledger_entries WHERE merchant_id=? AND period=?",
                (merchant_id, period)).fetchall()
            orders = self.repo.month_completed_orders(conn, merchant_id, period)
            vas = conn.execute(
                "SELECT amount_ex_tax, tax_amount FROM vas_charges WHERE merchant_id=?",
                (merchant_id,)).fetchall()
            refund_rows = conn.execute(
                "SELECT r.order_id, r.tax_amount FROM refunds r"
                " JOIN orders o ON o.order_id=r.order_id"
                " WHERE o.merchant_id=? AND o.period=?",
                (merchant_id, period)).fetchall()
        currency = query.get("currency") or (
            entries[0]["currency"] if entries else (
                orders[0]["settle_currency"] if orders else "EUR"))
        as_of = parse_iso(query.get("as_of"))
        as_iso = iso_z_refund(as_of) if as_of else None

        gross = Decimal("0")
        total_tax = Decimal("0")
        net_merchant = Decimal("0")
        for e in entries:
            if as_iso and (e["recorded_at"] or "") > as_iso:
                continue
            if e["currency"] != currency:
                continue
            gross += parse_money(e["customer_cash_delta"] or "0")
            if e["entry_type"] in ("SETTLEMENT", "REFUND", "ADJUSTMENT"):
                # total_tax 仅口径商品交易税；增值服务税单列 value_added_tax
                total_tax += parse_money(e["tax_delta"] or "0")
                net_merchant += parse_money(e["merchant_delta"] or "0")
        vas_ex = Decimal("0")
        vas_tax = Decimal("0")
        for v in vas:
            vas_ex += parse_money(v["amount_ex_tax"])
            vas_tax += parse_money(v["tax_amount"])

        tax_by_cat: dict[str, Decimal] = {}
        refund_tax_by_order: dict[str, Decimal] = {}
        for r in refund_rows:
            refund_tax_by_order[r["order_id"]] = refund_tax_by_order.get(
                r["order_id"], Decimal("0")) + parse_money(r["tax_amount"])
        for o in orders:
            if as_iso and (o["recorded_at"] or "") > as_iso:
                continue
            breakdown = json_loads(o["tax_breakdown_json"] or "{}")
            rt = refund_tax_by_order.get(o["order_id"], Decimal("0"))
            total_cat = sum((parse_money(v) for v in breakdown.values()), Decimal("0"))
            for cat, v in breakdown.items():
                amount = parse_money(v)
                if total_cat > 0 and rt > 0:
                    amount -= amount / total_cat * rt  # 退款税按品类税占比回冲
                tax_by_cat[cat] = tax_by_cat.get(cat, Decimal("0")) + amount
        return 200, {
            "ok": True,
            "merchant_id": merchant_id,
            "period": period,
            "currency": currency,
            "gross_customer_paid": q(gross, 2),
            "total_tax": q(total_tax, 2),
            "tax_by_category": {k: q(v, 2) for k, v in sorted(tax_by_cat.items())},
            "value_added_fees_ex_tax": q(vas_ex, 2),
            "value_added_tax": q(vas_tax, 2),
            "net_merchant_revenue": q(net_merchant, 2),
        }


# ---------------------------------------------------------------------------
# 模块级辅助
# ---------------------------------------------------------------------------
def iso_z_refund(dt) -> str:
    from money import iso_z
    return iso_z(dt) if dt is not None else None


def _line_rate(ln: dict | None, rule: dict) -> Decimal:
    if not ln:
        return parse_money(rule.get("default_tax_rate") or "0")
    cat = ln.get("category")
    rates = rule.get("category_tax_rates") or {}
    return parse_money(rates.get(cat, rule.get("default_tax_rate") or "0"))


def _tax_mode_of(conn, rule_id: str | None) -> str:
    if not rule_id:
        return "INCLUSIVE"
    row = conn.execute("SELECT tax_mode FROM rules WHERE rule_id=?", (rule_id,)).fetchone()
    return row["tax_mode"] if row is not None else "INCLUSIVE"


def _pure_commission_of(conn, order_id: str, merchant_id: str, period: str, which: str) -> str:
    row = conn.execute(
        "SELECT platform_commission, agent_commission FROM commission_records"
        " WHERE order_id=? AND kind IN ('SETTLE','BACKFILL','CANCEL_SETTLE') LIMIT 1",
        (order_id,),
    ).fetchone()
    if row is None:
        return "0"
    return row["platform_commission"] if which == "pc" else row["agent_commission"]


def _entry_view(e) -> dict:
    return {
        "entry_id": f"LE_{int(e['entry_seq']):04d}",
        "order_id": e["order_id"],
        "entry_type": e["entry_type"],
        "period": e["period"],
        "currency": e["currency"],
        "merchant_id": e["merchant_id"],
        "agent_id": e["agent_id"],
        "rider_id": e["rider_id"],
        "merchant_delta": e["merchant_delta"],
        "platform_delta": e["platform_delta"],
        "agent_delta": e["agent_delta"],
        "rider_delta": e["rider_delta"],
        "tax_delta": e["tax_delta"],
        "customer_cash_delta": e["customer_cash_delta"],
        "occurred_at": e["occurred_at"],
        "recorded_at": e["recorded_at"],
        "explanation": e["explanation"],
    }
