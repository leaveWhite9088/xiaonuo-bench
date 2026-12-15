# -*- coding: utf-8 -*-
"""多次部分售后退款：按行/整单比例退、责任归属与零尾差轧差。"""
from __future__ import annotations

from common import ApiError, dumps, loads, month_of, now_iso
from db import DatabaseManager, check_stage_fault
from money import AmountError, ZERO, allocate_proportional, dec, fmt, from_minor, quant
from pricing import quote_order
from transfers import effective_merchant_for_event

REFUND_REASONS = {"ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"}
MERCHANT_FAULT_REASONS = {"FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY"}


class RefundService:
    def __init__(self, db: DatabaseManager, accounts, orgs) -> None:
        self.db = db
        self.accounts = accounts
        self.orgs = orgs

    # ------------------------------------------------------------------ 入口
    def create_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        refund_id = str(payload.get("refund_id") or "").strip()
        reason = str(payload.get("reason") or "").strip().upper()
        if not event_id or not refund_id:
            raise ApiError(400, "INVALID_ARGUMENT", "event_id/refund_id 必填")
        if reason not in REFUND_REASONS:
            raise ApiError(400, "INVALID_REASON", f"非法退款原因: {reason}")
        with self.db.transaction() as conn:
            dup = conn.execute(
                "SELECT * FROM refunds WHERE refund_id=? OR event_id=?", (refund_id, event_id)
            ).fetchone()
            if dup is not None:
                resp = dict(loads(dup["response"], {}) or {})
                resp["duplicate"] = True
                if not resp:
                    resp = {"ok": True, "refund_id": dup["refund_id"], "order_id": dup["order_id"],
                            "duplicate": True, "status": dup["status"]}
                return 200 if dup["status"] == "APPLIED" else 202, resp
            order_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order_row is not None and order_row["status"] == "CANCELLED":
                raise ApiError(409, "ORDER_CANCELLED", "订单已取消，不能发起退款")
            if order_row is None or order_row["status"] != "COMPLETED":
                conn.execute(
                    "INSERT INTO refunds(refund_id, event_id, order_id, amount, reason, status, payload, "
                    "created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (refund_id, event_id, order_id, str(payload.get("total_refund_to_customer", "0")),
                     reason, "PENDING_ORDER", dumps(payload), now_iso()),
                )
                return 202, {"ok": True, "refund_id": refund_id, "order_id": order_id,
                             "duplicate": False, "status": "PENDING_ORDER"}
            resp, fields = self._apply_refund(conn, dict(order_row), payload)
            self._insert_refund_row(conn, refund_id, event_id, order_id, payload, resp, fields)
        return 200, resp

    def drain_pending(self, conn, order: dict) -> None:
        """完单落账后自动按序回冲此前暂存的退款。"""
        rows = conn.execute(
            "SELECT * FROM refunds WHERE order_id=? AND status='PENDING_ORDER' "
            "ORDER BY COALESCE(applied_at, created_at), created_at",
            (order["order_id"],),
        ).fetchall()
        for row in rows:
            payload = loads(row["payload"], {}) or {}
            try:
                resp, fields = self._apply_refund(conn, order, payload)
                conn.execute(
                    "UPDATE refunds SET status='APPLIED', amount=?, items_refund=?, delivery_refund=?, "
                    "tax_refund=?, line_refunds=?, tax_breakdown=?, platform_delta=?, agent_delta=?, "
                    "merchant_delta=?, rider_delta=?, customer_delta=?, applied_at=?, response=? "
                    "WHERE refund_id=?",
                    (fields["amount"], fields["items_refund"], fields["delivery_refund"],
                     fields["tax_refund"], fields["line_refunds"], fields["tax_breakdown"],
                     fields["platform_delta"], fields["agent_delta"], fields["merchant_delta"],
                     fields["rider_delta"], fields["customer_delta"], fields["applied_at"],
                     dumps(resp), row["refund_id"]),
                )
            except ApiError as e:
                conn.execute("UPDATE refunds SET status='ERROR', response=? WHERE refund_id=?",
                             (dumps(e.payload()), row["refund_id"]))
                continue
            order = dict(conn.execute(
                "SELECT * FROM orders WHERE order_id=?", (order["order_id"],)).fetchone())

    # ------------------------------------------------------------------ 核心
    def _apply_refund(self, conn, order: dict, payload: dict) -> tuple[dict, dict]:
        decimals = int(order["currency_decimals"] or 2)
        currency = order["settlement_currency"]
        reason = str(payload.get("reason") or "").upper()
        refund_id = str(payload.get("refund_id") or "").strip()
        refunded_at = str(payload.get("refunded_at") or now_iso())
        recorded_at = str(payload.get("recorded_at") or now_iso())
        rule = loads(order["rule_snapshot"], {}) or {}
        lines = loads(order["lines"], [])
        coupon_specs = loads(order.get("coupon_specs"), []) or []
        quote = quote_order(rule, lines, order.get("tax_charged"),
                            loads(order["delivery_pricing"], {}) or {}, coupon_specs)
        try:
            fx_rate = dec(payload.get("fx_rate") or order.get("fx_rate_used") or "1", "fx_rate")
        except AmountError as e:
            raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
        if fx_rate <= 0:
            raise ApiError(400, "INVALID_AMOUNT", "fx_rate 必须为正")
        if fx_rate != 1:
            quote = _scale_quote(quote, fx_rate, decimals)
        splits = loads(order["splits"], {}) or {}
        line_details = quote["line_details"]
        orig_goods_customer = quote["goods_customer_total"]
        orig_tax = quote["tax_total"]
        orig_gmv_net = from_minor(int(order["gmv_net_minor"] or 0), decimals)
        if orig_gmv_net == 0:
            orig_gmv_net = quote["goods_net"]
        orig_merchant = dec(splits.get("merchant_net", "0"))
        fee_orig = dec(order.get("customer_delivery_fee_original") or
                       (loads(order["delivery_pricing"], {}) or {}).get("customer_delivery_fee", "0"))
        rider_orig = dec(order.get("rider_net_original") or splits.get("rider_net", "0"))
        platform_delivery_orig = dec(order.get("platform_delivery_original") or "0")
        if platform_delivery_orig == 0:
            platform_delivery_orig = quant(fee_orig - rider_orig, decimals)
        platform_comm_orig = dec(order.get("platform_commission_original") or "0")
        if platform_comm_orig == 0:
            platform_comm_orig = quant(dec(splits.get("platform_net", "0")) - platform_delivery_orig, decimals)
        agent_comm_orig = dec(order.get("agent_commission_original") or splits.get("agent_net", "0"))

        prev_items = dec(order.get("refunded_items_total") or "0")
        prev_delivery = dec(order.get("refunded_delivery_total") or "0")
        prev_tax = dec(order.get("refunded_tax_total") or "0")
        prev_total = dec(order.get("refunded_total") or "0")
        prev_net = dec(order.get("refunded_net_total") or "0")
        prev_gmv_refund = dec(order.get("refunded_gmv_net") or "0")
        prev_pcomm_rev = dec(order.get("refunded_platform_commission") or "0")
        prev_acomm_rev = dec(order.get("refunded_agent_commission") or "0")

        # 历史逐行已退
        hist = conn.execute(
            "SELECT li.line_id, li.refund_amount, li.net_amount, li.tax_amount FROM refund_line_items li "
            "JOIN refunds r ON r.refund_id=li.refund_id WHERE r.order_id=? AND r.status='APPLIED'",
            (order["order_id"],),
        ).fetchall()
        prev_line: dict[str, dict] = {}
        for h in hist:
            cur = prev_line.setdefault(h["line_id"], {"amount": ZERO, "net": ZERO, "tax": ZERO})
            cur["amount"] += dec(h["refund_amount"])
            cur["net"] += dec(h["net_amount"])
            cur["tax"] += dec(h["tax_amount"])

        line_requests: list[tuple[str, object]] = []
        raw_line_refunds = payload.get("line_refunds") or []
        if raw_line_refunds:
            if not isinstance(raw_line_refunds, list):
                raise ApiError(400, "INVALID_ARGUMENT", "line_refunds 必须是数组")
            for item in raw_line_refunds:
                if not isinstance(item, dict):
                    raise ApiError(400, "INVALID_ARGUMENT", "line_refunds 元素非法")
                line_id = item.get("line_id")
                try:
                    amt = quant(dec(item.get("refund_amount"), "refund_amount") * fx_rate, decimals)
                except AmountError as e:
                    raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
                if amt <= 0:
                    continue
                line_requests.append((line_id, amt))
        else:
            items_amount_raw = payload.get("refund_items_amount")
            if items_amount_raw not in (None, "") and str(items_amount_raw).strip() != "":
                try:
                    items_amount = quant(dec(items_amount_raw, "refund_items_amount") * fx_rate, decimals)
                except AmountError as e:
                    raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
                if items_amount < 0:
                    raise ApiError(400, "INVALID_AMOUNT", "refund_items_amount 不能为负")
                remaining = []
                idxs = []
                for i, ld in enumerate(line_details):
                    customer_amt = _line_customer_amount(ld, quote["tax_mode"], decimals)
                    done = prev_line.get(ld["line_id"], {}).get("amount", ZERO)
                    rem = customer_amt - done
                    if rem > 0:
                        remaining.append(rem)
                        idxs.append((i, ld["line_id"]))
                if items_amount > sum(remaining, ZERO):
                    raise ApiError(409, "OVER_REFUND", "退款商品金额超过剩余可退金额")
                alloc = allocate_proportional(items_amount, remaining, decimals)
                for (i, line_id), amt in zip(idxs, alloc):
                    if amt > 0:
                        line_requests.append((line_id, amt))

        # 逐行校验与净额/税额拆分
        line_items = []
        for line_id, amt in line_requests:
            ld = next((x for x in line_details if x["line_id"] == line_id), None)
            if ld is None:
                raise ApiError(400, "LINE_NOT_FOUND", f"订单行不存在: {line_id}")
            customer_amt = _line_customer_amount(ld, quote["tax_mode"], decimals)
            done = prev_line.get(line_id, {"amount": ZERO, "net": ZERO, "tax": ZERO})
            rem_amount = customer_amt - done["amount"]
            rem_net = dec(ld["net"]) - done["net"]
            rem_tax = dec(ld["tax"]) - done["tax"]
            if amt > rem_amount:
                raise ApiError(409, "OVER_REFUND", f"行 {line_id} 退款 {amt} 超过剩余可退 {rem_amount}")
            is_final = amt == rem_amount
            if is_final:
                net_amt, tax_amt = quant(rem_net, decimals), quant(rem_tax, decimals)
            else:
                ratio = amt / rem_amount if rem_amount != 0 else ZERO
                net_amt = quant(rem_net * ratio, decimals)
                tax_amt = quant(rem_tax * ratio, decimals)
            line_items.append({"line_id": line_id, "refund_amount": amt, "net": net_amt, "tax": tax_amt})

        items_refund = quant(sum((x["refund_amount"] for x in line_items), ZERO), decimals)
        try:
            delivery_refund = quant(dec(payload.get("refund_delivery_amount", "0"), "refund_delivery_amount") * fx_rate, decimals)
        except AmountError as e:
            raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
        if delivery_refund < 0:
            raise ApiError(400, "INVALID_AMOUNT", "refund_delivery_amount 不能为负")
        if delivery_refund > fee_orig - prev_delivery:
            raise ApiError(409, "OVER_REFUND", "退款配送费超过剩余可退配送费")

        total_raw = payload.get("total_refund_to_customer")
        try:
            total_refund = quant(dec(total_raw, "total_refund_to_customer") * fx_rate, decimals)
        except AmountError as e:
            raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
        if total_refund != quant(items_refund + delivery_refund, decimals):
            raise ApiError(400, "REFUND_AMOUNT_MISMATCH",
                           f"total_refund_to_customer={total_refund} 与商品 {items_refund}+配送 {delivery_refund} 不一致")
        if prev_total + total_refund > dec(splits.get("customer_paid", "0")):
            raise ApiError(409, "OVER_REFUND", "累计退款超过顾客实付")

        line_tax_sum = quant(sum((x["tax"] for x in line_items), ZERO), decimals)
        explicit_tax_raw = payload.get("refund_tax_amount")
        if explicit_tax_raw not in (None, "") and str(explicit_tax_raw).strip() != "":
            try:
                tax_refund = quant(dec(explicit_tax_raw, "refund_tax_amount") * fx_rate, decimals)
            except AmountError as e:
                raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
        else:
            tax_refund = line_tax_sum
        if prev_tax + tax_refund > orig_tax:
            raise ApiError(409, "OVER_REFUND", "累计退税超过原税额")
        net_refund = quant(sum((x["net"] for x in line_items), ZERO), decimals)
        if prev_net + net_refund > orig_gmv_net:
            net_refund = orig_gmv_net - prev_net
        gmv_refund_this = quant(orig_gmv_net * (net_refund / quote["goods_net"]), decimals) \
            if quote["goods_net"] != 0 else ZERO
        if prev_gmv_refund + gmv_refund_this > orig_gmv_net:
            gmv_refund_this = orig_gmv_net - prev_gmv_refund

        # ---------------- 责任归属差额 ----------------
        customer_delta = -total_refund
        pcomm_rev = ac_rev = ZERO
        if reason == "GOODWILL":
            platform_delta = -total_refund
            agent_delta = rider_delta = tax_delta = ZERO
            merchant_delta = ZERO
        elif reason == "ORDER_ABORTED":
            cum_items = prev_items + items_refund
            cum_delivery = prev_delivery + delivery_refund
            ratio_goods = cum_items / orig_goods_customer if orig_goods_customer != 0 else ZERO
            ratio_delivery = cum_delivery / fee_orig if fee_orig != 0 else ZERO
            prev_ratio_goods = prev_items / orig_goods_customer if orig_goods_customer != 0 else ZERO
            prev_ratio_delivery = prev_delivery / fee_orig if fee_orig != 0 else ZERO
            pcomm_cum = quant(-platform_comm_orig * ratio_goods, decimals)
            pcomm_prev = quant(-platform_comm_orig * prev_ratio_goods, decimals)
            pdel_cum = quant(-platform_delivery_orig * ratio_delivery, decimals)
            pdel_prev = quant(-platform_delivery_orig * prev_ratio_delivery, decimals)
            platform_delta = quant((pcomm_cum + pdel_cum) - (pcomm_prev + pdel_prev), decimals)
            agent_cum = quant(-agent_comm_orig * ratio_goods, decimals)
            agent_prev = quant(-agent_comm_orig * prev_ratio_goods, decimals)
            agent_delta = quant(agent_cum - agent_prev, decimals)
            rider_cum = quant(-rider_orig * ratio_delivery, decimals)
            rider_prev = quant(-rider_orig * prev_ratio_delivery, decimals)
            rider_delta = quant(rider_cum - rider_prev, decimals)
            tax_cum = quant(-orig_tax * ratio_goods, decimals)
            tax_prev = quant(-orig_tax * prev_ratio_goods, decimals)
            tax_delta = quant(tax_cum - tax_prev, decimals)
            merchant_delta = quant(customer_delta - platform_delta - agent_delta - rider_delta - tax_delta, decimals)
            pcomm_rev = -pcomm_cum + pcomm_prev
            ac_rev = -agent_cum + agent_prev
            tax_refund = -tax_delta
        else:  # 商家责任：骑手不扣，配送退款窟窿由商家承担
            cum_net = prev_gmv_refund + gmv_refund_this
            ratio = cum_net / orig_gmv_net if orig_gmv_net != 0 else ZERO
            prev_ratio = prev_gmv_refund / orig_gmv_net if orig_gmv_net != 0 else ZERO
            pcomm_rev = quant(platform_comm_orig * (ratio - prev_ratio), decimals)
            ac_rev = quant(agent_comm_orig * (ratio - prev_ratio), decimals)
            platform_delta = quant(-pcomm_rev - delivery_refund, decimals)
            agent_delta = quant(-ac_rev, decimals)
            rider_delta = ZERO
            tax_delta = quant(-tax_refund, decimals)
            merchant_delta = quant(customer_delta - platform_delta - agent_delta - rider_delta - tax_delta, decimals)

        # 守恒校验
        total_check = quant(merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta, decimals)
        if total_check != customer_delta:
            # 商家承担尾差
            merchant_delta = quant(merchant_delta + (customer_delta - total_check), decimals)

        # ---------------- 落账 ----------------
        check_stage_fault("FAIL_MID_REFUND")
        check_stage_fault("FAIL_MID_SETTLEMENT")
        eff_merchant, eff_agent = effective_merchant_for_event(order, refunded_at)
        entry_id, debts = self.accounts.record_custom_entry(
            conn, entry_type="REFUND", order_id=order["order_id"], currency=currency,
            decimals=decimals, occurred_at=refunded_at, recorded_at=recorded_at,
            explanation=f"Order refund ({reason})",
            merchant_id=eff_merchant, agent_id=eff_agent, country=order.get("country"),
            rider_id=order["rider_id"], merchant_delta=merchant_delta,
            platform_delta=platform_delta, agent_delta=agent_delta, rider_delta=rider_delta,
            tax_delta=tax_delta, customer_cash_delta=customer_delta,
            extra={"refund_id": refund_id, "reason": reason},
            order_funds_stage=order.get("funds_stage"),
        )
        # 逐行退款明细
        for li in line_items:
            conn.execute(
                "INSERT INTO refund_line_items(refund_id, line_id, refund_amount, net_amount, tax_amount) "
                "VALUES(?,?,?,?,?)",
                (refund_id, li["line_id"], fmt(li["refund_amount"], decimals),
                 fmt(li["net"], decimals), fmt(li["tax"], decimals)),
            )
        # 品类税额明细
        eff_tax = abs(tax_delta) if tax_delta != 0 else ZERO
        cats = list(quote["tax_breakdown"].keys())
        weights = [quote["tax_breakdown"][c] for c in cats]
        scaled = allocate_proportional(eff_tax, weights, decimals) if cats else []
        tax_breakdown = {c: fmt(v, decimals) for c, v in zip(cats, scaled)}

        new_refunded_total = prev_total + total_refund
        new_refunded_tax = prev_tax + (-tax_delta if tax_delta < 0 else ZERO)
        new_pcomm_rev = prev_pcomm_rev + (pcomm_rev if pcomm_rev > 0 else ZERO)
        new_acomm_rev = prev_acomm_rev + (ac_rev if ac_rev > 0 else ZERO)
        conn.execute(
            "UPDATE orders SET refunded_total=?, refunded_items_total=?, refunded_delivery_total=?, "
            "refunded_tax_total=?, refunded_net_total=?, refunded_gmv_net=?, "
            "refunded_platform_commission=?, refunded_agent_commission=? WHERE order_id=?",
            (fmt(new_refunded_total, decimals), fmt(prev_items + items_refund, decimals),
             fmt(prev_delivery + delivery_refund, decimals), fmt(new_refunded_tax, decimals),
             fmt(prev_net + net_refund, decimals), fmt(prev_gmv_refund + gmv_refund_this, decimals),
             fmt(new_pcomm_rev, decimals), fmt(new_acomm_rev, decimals), order["order_id"]),
        )
        response = {"ok": True, "refund_id": refund_id, "order_id": order["order_id"],
                    "duplicate": False, "status": "APPLIED"}
        fields = {
            "amount": fmt(total_refund, decimals),
            "items_refund": fmt(items_refund, decimals),
            "delivery_refund": fmt(delivery_refund, decimals),
            "tax_refund": fmt(eff_tax, decimals),
            "line_refunds": dumps([{k: (fmt(v, decimals) if isinstance(v, object) and not isinstance(v, str)
                                         else v) for k, v in li.items()} for li in line_items]),
            "tax_breakdown": dumps(tax_breakdown),
            "platform_delta": fmt(platform_delta, decimals),
            "agent_delta": fmt(agent_delta, decimals),
            "merchant_delta": fmt(merchant_delta, decimals),
            "rider_delta": fmt(rider_delta, decimals),
            "customer_delta": fmt(customer_delta, decimals),
            "applied_at": refunded_at,
        }
        return response, fields

    def _insert_refund_row(self, conn, refund_id, event_id, order_id, payload, resp, fields) -> None:
        conn.execute(
            "INSERT INTO refunds(refund_id, event_id, order_id, amount, reason, status, payload, "
            "items_refund, delivery_refund, tax_refund, line_refunds, tax_breakdown, platform_delta, "
            "agent_delta, merchant_delta, rider_delta, customer_delta, applied_at, response, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (refund_id, event_id, order_id, fields["amount"], str(payload.get("reason") or "").upper(),
             "APPLIED", dumps(payload), fields["items_refund"], fields["delivery_refund"],
             fields["tax_refund"], fields["line_refunds"], fields["tax_breakdown"],
             fields["platform_delta"], fields["agent_delta"], fields["merchant_delta"],
             fields["rider_delta"], fields["customer_delta"], fields["applied_at"],
             dumps(resp), now_iso()),
        )

    # ------------------------------------------------------------------ 查询
    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        from db import get_actor_id
        actor = get_actor_id()
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
            if not self.orgs.can_view_entity_conn(conn, actor, order["store_id"]) and not (
                    order["rider_id"] and self.orgs.can_view_entity_conn(conn, actor, order["rider_id"])):
                raise ApiError(403, "FORBIDDEN")
            rows = conn.execute(
                "SELECT * FROM refunds WHERE order_id=? AND status='APPLIED' ORDER BY created_at, refund_id",
                (order_id,),
            ).fetchall()
            decimals = int(order["currency_decimals"] or 2)
            refunds = []
            total = ZERO
            for r in rows:
                if as_of and r["applied_at"] and str(r["applied_at"]) > str(as_of):
                    continue
                total += dec(r["amount"] or "0")
                refunds.append({
                    "refund_id": r["refund_id"], "reason": r["reason"],
                    "total_refund_to_customer": fmt(dec(r["amount"] or "0"), decimals),
                    "status": r["status"], "refunded_at": r["applied_at"],
                })
            if not as_of:
                total = dec(order["refunded_total"] or "0")
        return 200, {"ok": True, "order_id": order_id, "refund_count": len(refunds),
                     "refunded_total": fmt(total, decimals), "refunds": refunds}


def _scale_quote(quote: dict, rate, decimals: int) -> dict:
    """把订单币种报价整体换算为结算币种，保证退款累计口径与已落账 splits 一致。"""
    from money import allocate_proportional
    out = dict(quote)
    for key in ("goods_gross", "goods_net", "original_goods_net", "tax_total",
                "goods_customer_total", "total_discount", "platform_subsidy",
                "agent_subsidy", "merchant_discount", "commission_base"):
        if key in out and isinstance(out[key], object) and not isinstance(out[key], str):
            out[key] = quant(dec(out[key]) * rate, decimals)
    lines = []
    for ld in quote["line_details"]:
        row = dict(ld)
        for key in ("gross", "discount", "customer_amount", "merchant_discount", "taxable_gross", "net", "tax"):
            if key in ld:
                row[key] = fmt(quant(dec(ld[key]) * rate, decimals), decimals)
        lines.append(row)
    out["line_details"] = lines
    cats = list(quote["tax_breakdown"].keys())
    weights = [dec(quote["tax_breakdown"][c]) for c in cats]
    scaled = allocate_proportional(out["tax_total"], weights, decimals) if cats else []
    out["tax_breakdown"] = dict(zip(cats, scaled))
    return out


def _line_customer_amount(ld: dict, tax_mode: str, decimals: int):
    if ld.get("customer_amount") not in (None, ""):
        return quant(dec(ld["customer_amount"]), decimals)
    gross = dec(ld["gross"])
    if tax_mode == "INCLUSIVE":
        return quant(gross, decimals)
    return quant(gross + dec(ld["tax"]), decimals)
