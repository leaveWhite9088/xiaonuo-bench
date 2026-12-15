# -*- coding: utf-8 -*-
"""Round 2 售后与风控：多次部分退款、骑手补贴调整、争议仲裁、增值扣费与欠款追偿。"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import json

import accounting as acct
from db import DatabaseManager
from money import (
    ApiError,
    fmt_money,
    now_iso,
    parse_decimal,
    parse_ts,
    period_of,
    quantize,
)
from org_service import OrgService, maybe_inject_mid_fault, norm_ts, norm_ts_or
from promo_service import PromoService, decimals_for_currency
from settle_math import (
    financial_from_dict,
    _allocate_amount,
)


VALID_REFUND_REASONS = {
    "ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL",
}
MERCHANT_FAULT_REASONS = {"FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY"}
VALID_VERDICTS = {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}


def _split_public_dec(splits: dict, decimals: int) -> dict[str, str]:
    out = {}
    for k, v in splits.items():
        out[k] = fmt_money(parse_decimal(v, k, allow_negative=True), decimals)
    return out


class AfterSalesService:
    def __init__(self, db: DatabaseManager, org: OrgService, promo: PromoService) -> None:
        self.db = db
        self.org = org
        self.promo = promo

    # ------------------------------------------------------------------
    # #17 订单售后退款
    # ------------------------------------------------------------------
    def create_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_BODY", "request body must be object")
        event_id = str(payload.get("event_id") or "").strip()
        refund_id = str(payload.get("refund_id") or "").strip()
        if not event_id or not refund_id:
            raise ApiError(400, "INVALID_BODY", "event_id and refund_id are required")
        reason = str(payload.get("reason") or "").upper()
        if reason not in VALID_REFUND_REASONS:
            raise ApiError(400, "INVALID_REASON", f"unknown reason {reason}")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        refunded_at = norm_ts_or(payload.get("refunded_at"), recorded_at, "refunded_at")
        stored_payload = dict(payload)
        stored_payload["reason"] = reason
        stored_payload["recorded_at"] = recorded_at
        stored_payload["refunded_at"] = refunded_at
        with self.db.transaction() as conn:
            # 1) 已应用事件/退款单幂等
            ev_row = conn.execute(
                "SELECT * FROM refunds WHERE event_id=?", (event_id,)
            ).fetchone()
            if ev_row is not None:
                resp = json.loads(ev_row["response_json"])
                resp["duplicate"] = True
                return 200, resp
            rf_row = conn.execute(
                "SELECT * FROM refunds WHERE refund_id=? ORDER BY id DESC LIMIT 1", (refund_id,)
            ).fetchone()
            if rf_row is not None:
                resp = json.loads(rf_row["response_json"])
                resp["duplicate"] = True
                return 200, resp
            # 2) 暂存事件幂等
            pend = conn.execute(
                "SELECT * FROM pending_refunds WHERE event_id=?", (event_id,)
            ).fetchone()
            if pend is not None:
                if pend["processed"]:
                    resp = json.loads(pend["response_json"] or "{}")
                    resp["duplicate"] = True
                    return int(pend["response_status"] or 200), resp
                resp = {
                    "ok": True, "refund_id": refund_id, "order_id": order_id,
                    "duplicate": True, "status": "PENDING_ORDER",
                }
                return 202, resp
            order = conn.execute(
                "SELECT * FROM orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if order is None or order["status"] != "COMPLETED":
                if order is not None and order["status"] == "CANCELLED":
                    raise ApiError(409, "ORDER_CANCELLED", "cannot refund cancelled order")
                resp = {
                    "ok": True, "refund_id": refund_id, "order_id": order_id,
                    "duplicate": False, "status": "PENDING_ORDER",
                }
                conn.execute(
                    "INSERT INTO pending_refunds(event_id,refund_id,order_id,payload_json,"
                    "received_at) VALUES (?,?,?,?,?)",
                    (event_id, refund_id, order_id,
                     json.dumps(stored_payload, ensure_ascii=False, sort_keys=True), now_iso()),
                )
                return 202, resp
            status, resp = self._apply_refund(conn, order, stored_payload, event_id, refund_id)
            return status, resp

    def process_pending_refunds(self, conn, order_id: str) -> None:
        if conn is None:
            return
        rows = conn.execute(
            "SELECT * FROM pending_refunds WHERE order_id=? AND processed=0 ORDER BY id ASC",
            (order_id,),
        ).fetchall()
        for r in rows:
            payload = json.loads(r["payload_json"])
            try:
                order = conn.execute(
                    "SELECT * FROM orders WHERE order_id=?", (order_id,)
                ).fetchone()
                if order is None:
                    raise ApiError(404, "ORDER_NOT_FOUND")
                # 已应用过同 refund_id 则幂等返回
                existing = conn.execute(
                    "SELECT response_json FROM refunds WHERE refund_id=? ORDER BY id DESC LIMIT 1",
                    (r["refund_id"],),
                ).fetchone()
                if existing is not None:
                    resp = json.loads(existing["response_json"])
                    resp["duplicate"] = True
                    st = 200
                else:
                    st, resp = self._apply_refund(
                        conn, order, payload, r["event_id"], r["refund_id"])
            except ApiError as exc:
                st, resp = exc.status, exc.to_dict()
            conn.execute(
                "UPDATE pending_refunds SET processed=1, response_status=?, response_json=? "
                "WHERE id=?",
                (st, json.dumps(resp, ensure_ascii=False), r["id"]),
            )

    def _apply_refund(self, conn, order, payload: dict, event_id: str, refund_id: str) -> tuple[int, dict]:
        order_id = order["order_id"]
        reason = str(payload.get("reason") or "").upper()
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        refunded_at = norm_ts_or(payload.get("refunded_at"), recorded_at, "refunded_at")
        fin = financial_from_dict(json.loads(order["financial_json"]))
        decimals = fin.currency_decimals
        currency = order["settlement_currency"]
        merchant_id = order["merchant_id"]
        agent_id = order["agent_id"]
        rider_id = order["rider_id"]
        store_id = order["store_id"]
        initial_splits = json.loads(order["initial_splits_json"] or order["splits_json"] or "{}")
        current_splits = json.loads(order["splits_json"] or "{}")
        initial_comm_p = parse_decimal(
            order["commission_platform_current"] or "0", "commission_platform_current",
            allow_negative=True)
        initial_comm_a = parse_decimal(
            order["commission_agent_current"] or "0", "commission_agent_current",
            allow_negative=True)
        # 注意：commission_*_current 已随前序退款扣减；累计已退佣金单独存列
        prev_ref_comm_p = parse_decimal(
            order["refunded_commission_platform"] or "0", "refunded_commission_platform",
            allow_negative=True)
        prev_ref_comm_a = parse_decimal(
            order["refunded_commission_agent"] or "0", "refunded_commission_agent",
            allow_negative=True)
        orig_comm_p = initial_comm_p + prev_ref_comm_p
        orig_comm_a = initial_comm_a + prev_ref_comm_a

        prev_ref_items = parse_decimal(order["refunded_items_gross"] or "0", "refunded_items_gross", allow_negative=True)
        prev_ref_delivery = parse_decimal(order["refunded_delivery"] or "0", "refunded_delivery", allow_negative=True)
        prev_ref_tax = parse_decimal(order["refunded_tax"] or "0", "refunded_tax", allow_negative=True)
        prev_ref_total = parse_decimal(order["refunded_total"] or "0", "refunded_total", allow_negative=True)
        prev_ref_goods_net = parse_decimal(order["refunded_goods_net"] or "0", "refunded_goods_net", allow_negative=True)
        prev_ref_rider = parse_decimal(order["refunded_rider_net"] or "0", "refunded_rider_net", allow_negative=True)
        line_detail = json.loads(order["refunded_line_detail_json"] or "{}")
        current_tax_breakdown = json.loads(order["tax_breakdown_json"] or "{}")

        order_ccy = str(order["order_currency"] or currency).strip().upper()
        fx_conv = Decimal("1")
        if order_ccy != currency.strip().upper():
            req_fx = parse_decimal(payload.get("fx_rate"), "fx_rate", required=False)
            if req_fx is not None:
                if req_fx <= 0:
                    raise ApiError(400, "INVALID_AMOUNT", "fx_rate must be positive")
                fx_conv = req_fx
            else:
                fx_conv = fin.fx_rate if fin.fx_rate > 0 else parse_decimal(
                    order["fx_rate"] or "1", "fx_rate")
        refund_delivery_req = quantize(
            parse_decimal(payload.get("refund_delivery_amount"), "refund_delivery_amount", default="0") * fx_conv,
            decimals)
        total_refund_input = parse_decimal(payload.get("total_refund_to_customer"), "total_refund_to_customer", required=False)
        if total_refund_input is not None:
            total_refund_input = quantize(total_refund_input * fx_conv, decimals)

        # ---------------- GOODWILL：平台全担，税与商家收入不变 ----------------
        if reason == "GOODWILL":
            if total_refund_input is None:
                raise ApiError(400, "INVALID_AMOUNT", "total_refund_to_customer is required")
            total = quantize(total_refund_input, decimals)
            rem_customer = parse_decimal(
                current_splits.get("customer_paid", "0"), "customer_paid", allow_negative=True)
            if total > rem_customer:
                raise ApiError(409, "REFUND_EXCEEDS_ORDER", "refund exceeds remaining customer paid")
            platform_delta = -total
            deltas = {
                "merchant": Decimal("0"),
                "platform": platform_delta,
                "agent": Decimal("0"),
                "rider": Decimal("0"),
                "tax": Decimal("0"),
            }
            cust_refund = total
            delta_tax_total = Decimal("0")
            delta_net_total = Decimal("0")
            comm_p_ref = Decimal("0")
            comm_a_ref = Decimal("0")
            rider_ref = Decimal("0")
            tax_cat_delta: dict[str, Decimal] = {}
            new_ref_items = prev_ref_items
            new_ref_goods_net = prev_ref_goods_net
            new_ref_rider = prev_ref_rider
        else:
            # ---------------- 商品行退款分摊 ----------------
            line_refunds_raw = payload.get("line_refunds") or []
            allocations: dict[str, Decimal] = {}
            if line_refunds_raw:
                if not isinstance(line_refunds_raw, list):
                    raise ApiError(400, "INVALID_BODY", "line_refunds must be list")
                for item in line_refunds_raw:
                    if not isinstance(item, dict):
                        raise ApiError(400, "INVALID_BODY", "line_refunds item must be object")
                    lid = str(item.get("line_id") or "")
                    amt = parse_decimal(item.get("refund_amount"), f"line_refunds.{lid}")
                    amt = quantize(amt * fx_conv, decimals)
                    allocations[lid] = allocations.get(lid, Decimal("0")) + amt
            else:
                items_amt = parse_decimal(payload.get("refund_items_amount"), "refund_items_amount", default="0")
                items_amt = quantize(items_amt * fx_conv, decimals)
                remaining_rows = []
                for ln in fin.lines:
                    det = line_detail.get(ln.line_id, {})
                    prev_g = parse_decimal(det.get("gross", "0"), "gross", allow_negative=True)
                    remaining = quantize(ln.gross - prev_g, decimals)
                    if remaining > 0:
                        remaining_rows.append((ln, remaining))
                if items_amt > 0:
                    total_remaining = sum((r for _, r in remaining_rows), Decimal("0"))
                    if items_amt > total_remaining:
                        raise ApiError(409, "REFUND_EXCEEDS_ORDER", "refund_items_amount exceeds remaining goods")
                    weights = [(idx, r) for idx, (_, r) in enumerate(remaining_rows)]
                    alloc = _allocate_amount(items_amt, weights, decimals)
                    for idx, (ln, _) in enumerate(remaining_rows):
                        allocations[ln.line_id] = alloc.get(idx, Decimal("0"))
            line_map = {ln.line_id: ln for ln in fin.lines}
            for lid in allocations:
                if lid not in line_map:
                    raise ApiError(400, "INVALID_LINE", f"unknown line_id {lid}")

            new_detail = dict(line_detail)
            delta_net_total = Decimal("0")
            delta_tax_total = Decimal("0")
            tax_cat_delta: dict[str, Decimal] = {}
            req_items_total = Decimal("0")
            for ln in fin.lines:
                req = allocations.get(ln.line_id, Decimal("0"))
                if req <= 0:
                    continue
                det = line_detail.get(ln.line_id, {})
                prev_g = parse_decimal(det.get("gross", "0"), "gross", allow_negative=True)
                prev_t = parse_decimal(det.get("tax", "0"), "tax", allow_negative=True)
                prev_n = parse_decimal(det.get("net", "0"), "net", allow_negative=True)
                new_g = quantize(prev_g + req, decimals)
                if new_g > ln.gross:
                    raise ApiError(409, "REFUND_EXCEEDS_ORDER",
                                   f"line {ln.line_id} refund exceeds line amount")
                if ln.gross > 0 and new_g == ln.gross:
                    target_t = ln.tax
                    target_n = ln.net
                elif ln.gross > 0:
                    ratio = new_g / ln.gross
                    target_t = quantize(ln.tax * ratio, decimals)
                    target_n = quantize(ln.net * ratio, decimals)
                else:
                    target_t = Decimal("0")
                    target_n = Decimal("0")
                d_tax = target_t - prev_t
                d_net = target_n - prev_n
                delta_net_total += d_net
                delta_tax_total += d_tax
                if d_tax != 0:
                    tax_cat_delta[ln.category] = tax_cat_delta.get(ln.category, Decimal("0")) + d_tax
                req_items_total += req
                new_detail[ln.line_id] = {
                    "gross": fmt_money(new_g, decimals),
                    "tax": fmt_money(target_t, decimals),
                    "net": fmt_money(target_n, decimals),
                }

            # 退货商品累计净额与佣金按累计比例轧差回冲
            new_ref_goods_net = quantize(prev_ref_goods_net + delta_net_total, decimals)
            denom = fin.goods_net
            if denom > 0:
                ratio = new_ref_goods_net / denom
                if ratio > 1:
                    ratio = Decimal("1")
            else:
                ratio = Decimal("0")
            if ratio >= 1:
                target_cp = orig_comm_p
                target_ca = orig_comm_a
            else:
                target_cp = quantize(orig_comm_p * ratio, decimals)
                target_ca = quantize(orig_comm_a * ratio, decimals)
            comm_p_ref = target_cp - prev_ref_comm_p
            comm_a_ref = target_ca - prev_ref_comm_a

            # 运费退款与骑手扣回
            orig_delivery_fee = fin.delivery["customer_delivery_fee"]
            new_ref_delivery = quantize(prev_ref_delivery + refund_delivery_req, decimals)
            if new_ref_delivery > orig_delivery_fee:
                raise ApiError(409, "REFUND_EXCEEDS_ORDER", "refund_delivery_amount exceeds delivery fee")
            if reason == "ORDER_ABORTED":
                initial_rider = parse_decimal(
                    initial_splits.get("rider_net", "0"), "rider_net", allow_negative=True)
                if orig_delivery_fee > 0:
                    dratio = new_ref_delivery / orig_delivery_fee
                    if dratio > 1:
                        dratio = Decimal("1")
                else:
                    dratio = Decimal("0")
                if dratio >= 1:
                    target_rider = initial_rider
                else:
                    target_rider = quantize(initial_rider * dratio, decimals)
                rider_ref = target_rider - prev_ref_rider
                new_ref_rider = prev_ref_rider + rider_ref
                merchant_delta = -delta_net_total + comm_p_ref + comm_a_ref
                platform_delta = -comm_p_ref + rider_ref - refund_delivery_req
                agent_delta = -comm_a_ref
                rider_delta = -rider_ref
                tax_delta = -delta_tax_total
            else:
                # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY：骑手不扣，配送费窟窿商家承担
                rider_ref = Decimal("0")
                new_ref_rider = prev_ref_rider
                merchant_delta = (-delta_net_total + comm_p_ref + comm_a_ref
                                  - refund_delivery_req)
                platform_delta = -comm_p_ref
                agent_delta = -comm_a_ref
                rider_delta = Decimal("0")
                tax_delta = -delta_tax_total
            deltas = {
                "merchant": merchant_delta,
                "platform": platform_delta,
                "agent": agent_delta,
                "rider": rider_delta,
                "tax": tax_delta,
            }
            cust_refund = delta_net_total + delta_tax_total + refund_delivery_req
            new_ref_items = prev_ref_items + req_items_total
            # 若外部显式 total_refund_to_customer 与内部派生值存在券分摊差异，
            # 差额由平台补贴科目吸收，确保五方变动和严格等于 -total_refund_to_customer
            if total_refund_input is not None and total_refund_input != cust_refund:
                diff = total_refund_input - cust_refund
                deltas["platform"] = deltas["platform"] - diff
                cust_refund = total_refund_input

        # ---------------- 更新订单剩余分账/税/佣金/GMV 列 ----------------
        new_splits = {}
        for key, role_key in (
            ("customer_paid", None),
            ("merchant_net", "merchant"),
            ("platform_net", "platform"),
            ("agent_net", "agent"),
            ("rider_net", "rider"),
            ("tax_amount", "tax"),
        ):
            old = parse_decimal(current_splits.get(key, "0"), key, allow_negative=True)
            if key == "customer_paid":
                new_val = quantize(old - cust_refund, decimals)
            else:
                new_val = quantize(old + deltas[role_key], decimals)
            new_splits[key] = fmt_money(new_val, decimals)

        # 税分类明细更新
        new_tax_breakdown = dict(current_tax_breakdown)
        for cat, d_tax in tax_cat_delta.items():
            old = parse_decimal(new_tax_breakdown.get(cat, "0"), cat, allow_negative=True)
            new_tax_breakdown[cat] = fmt_money(quantize(old - d_tax, decimals), decimals)

        new_ref_tax = quantize(prev_ref_tax + delta_tax_total, decimals)
        new_ref_total = quantize(prev_ref_total + cust_refund, decimals)
        new_ref_comm_p = quantize(prev_ref_comm_p + comm_p_ref, decimals)
        new_ref_comm_a = quantize(prev_ref_comm_a + comm_a_ref, decimals)
        new_comm_p_cur = quantize(initial_comm_p - comm_p_ref, decimals)
        new_comm_a_cur = quantize(initial_comm_a - comm_a_ref, decimals)
        if reason == "GOODWILL":
            new_goods_net_cur = parse_decimal(
                order["net_goods_amount"] or "0", "net_goods_amount", allow_negative=True)
            new_tax_breakdown = current_tax_breakdown
        else:
            if fin.commission_base_mode == "GROSS_EX_TAX" and fin.goods_net > 0:
                remain_ratio = max(Decimal("0"), Decimal("1") - new_ref_goods_net / fin.goods_net)
                new_goods_net_cur = quantize(fin.commission_base * remain_ratio, decimals)
            else:
                new_goods_net_cur = max(Decimal("0"), quantize(fin.goods_net - new_ref_goods_net, decimals))

        # 若累计退满商品且已退满运费，对 ORDER_ABORTED 强制归零避免尾差
        if reason == "ORDER_ABORTED" and new_ref_goods_net >= fin.goods_net and new_ref_delivery >= fin.delivery["customer_delivery_fee"]:
            z = fmt_money(Decimal("0"), decimals)
            new_splits = {k: z for k in new_splits}
            new_tax_breakdown = {k: z for k in new_tax_breakdown}
            new_goods_net_cur = Decimal("0")

        # ---------------- 账户变动（PENDING 冲待结算池，RELEASED 走 settled/debt） ----------------
        order_funds_stage = order["funds_stage"]
        if order_funds_stage == "PENDING":
            acct.apply_pending_deltas(
                conn, order, deltas, event_type="REFUND",
                occurred_at=refunded_at, recorded_at=recorded_at,
            )
        else:
            for role, entity_id in (
                ("merchant", merchant_id), ("platform", acct.PLATFORM_ENTITY),
                ("agent", agent_id), ("rider", rider_id), ("tax", acct.TAX_ENTITY),
            ):
                if entity_id:
                    acct.apply_signed_settled(
                        conn, entity_id, currency, decimals, deltas[role],
                        event_type="REFUND", order_id=order_id,
                        occurred_at=refunded_at, recorded_at=recorded_at,
                    )

        # 总账 REFUND 分录
        acct.insert_ledger_entry(
            conn,
            order_id=order_id,
            entry_type="REFUND",
            country=order["country"],
            currency=currency,
            decimals=decimals,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id,
            store_id=store_id,
            merchant_delta=deltas["merchant"],
            platform_delta=deltas["platform"],
            agent_delta=deltas["agent"],
            rider_delta=deltas["rider"],
            tax_delta=deltas["tax"],
            customer_cash_delta=-cust_refund,
            occurred_at=refunded_at,
            recorded_at=recorded_at,
            explanation=f"Order refund {reason}",
            source_type="REFUND",
            source_id=refund_id,
            period=period_of(refunded_at),
        )

        maybe_inject_mid_fault()
        update_funds_stage = order_funds_stage
        if order_funds_stage == "PENDING":
            remaining_all_zero = all(
                parse_decimal(v, k, allow_negative=True) == 0 for k, v in new_splits.items()
            )
            if remaining_all_zero and acct.all_pending_zero(conn, order_id):
                update_funds_stage = "NONE"

        conn.execute(
            "UPDATE orders SET splits_json=?, tax_breakdown_json=?, net_goods_amount=?, "
            "commission_platform_current=?, commission_agent_current=?, "
            "refunded_items_gross=?, refunded_delivery=?, refunded_tax=?, refunded_total=?, "
            "refunded_goods_net=?, refunded_commission_platform=?, "
            "refunded_commission_agent=?, refunded_rider_net=?, "
            "refunded_lines_json=?, refunded_line_detail_json=?, funds_stage=? "
            "WHERE order_id=?",
            (
                json.dumps(new_splits, ensure_ascii=False),
                json.dumps(new_tax_breakdown, ensure_ascii=False),
                fmt_money(new_goods_net_cur, decimals),
                fmt_money(new_comm_p_cur, decimals),
                fmt_money(new_comm_a_cur, decimals),
                fmt_money(new_ref_items, decimals),
                fmt_money(new_ref_delivery if reason != "GOODWILL" else prev_ref_delivery, decimals),
                fmt_money(new_ref_tax, decimals),
                fmt_money(new_ref_total, decimals),
                fmt_money(new_ref_goods_net, decimals),
                fmt_money(new_ref_comm_p, decimals),
                fmt_money(new_ref_comm_a, decimals),
                fmt_money(new_ref_rider, decimals),
                order["refunded_lines_json"] or "{}",
                json.dumps(new_detail if reason != "GOODWILL" else line_detail, ensure_ascii=False),
                update_funds_stage,
                order_id,
            ),
        )

        response = {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "APPLIED",
        }
        conn.execute(
            "INSERT INTO refunds(refund_id,event_id,order_id,reason,total_refund_to_customer,"
            "status,refunded_at,recorded_at,line_refunds_json,deltas_json,"
            "tax_breakdown_delta_json,period,currency,decimals,response_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                refund_id, event_id, order_id, reason, fmt_money(cust_refund, decimals),
                "APPLIED", refunded_at, recorded_at,
                json.dumps(payload.get("line_refunds") or [], ensure_ascii=False),
                json.dumps({k: fmt_money(v, decimals) for k, v in deltas.items()}, ensure_ascii=False),
                json.dumps({k: fmt_money(-v, decimals) for k, v in tax_cat_delta.items()}, ensure_ascii=False),
                period_of(refunded_at), currency, decimals,
                json.dumps(response, ensure_ascii=False),
            ),
        )
        # 对外的 total_refund_to_customer 以实际守恒退额为准
        response_stored = dict(response)
        response_stored["total_refund_to_customer"] = fmt_money(cust_refund, decimals)
        conn.execute(
            "UPDATE refunds SET response_json=? WHERE event_id=?",
            (json.dumps(response, ensure_ascii=False), event_id),
        )
        return 200, response

    # ------------------------------------------------------------------
    # #18 查询订单历史退款列表
    # ------------------------------------------------------------------
    def list_refunds(self, order_id: str, query: dict[str, str], actor_id: str | None) -> tuple[int, dict]:
        as_of_raw = query.get("as_of")
        as_of_norm = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND")
            actor = (actor_id or "HQ").strip() or "HQ"
            allowed = self.org.is_ancestor_or_self(conn, actor, order["store_id"])
            if not allowed and order["rider_id"] and actor == order["rider_id"]:
                allowed = True
            if not allowed:
                raise ApiError(403, "FORBIDDEN")
            decimals = int(order["currency_decimals"])
            if as_of_norm is not None:
                rows = conn.execute(
                    "SELECT * FROM refunds WHERE order_id=? AND status='APPLIED' "
                    "AND recorded_at <= ? ORDER BY id ASC",
                    (order_id, as_of_norm),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM refunds WHERE order_id=? AND status='APPLIED' ORDER BY id ASC",
                    (order_id,),
                ).fetchall()
            out = []
            total = Decimal("0")
            for r in rows:
                amt = parse_decimal(r["total_refund_to_customer"], "total_refund_to_customer")
                total += amt
                out.append({
                    "refund_id": r["refund_id"],
                    "reason": r["reason"],
                    "total_refund_to_customer": fmt_money(amt, decimals),
                    "status": r["status"],
                    "refunded_at": r["refunded_at"],
                })
            return 200, {
                "ok": True,
                "order_id": order_id,
                "refund_count": len(out),
                "refunded_total": fmt_money(total, decimals),
                "refunds": out,
            }

    # ------------------------------------------------------------------
    # #19 已完单追加骑手补贴
    # ------------------------------------------------------------------
    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        adjustment_id = str(payload.get("adjustment_id") or "").strip()
        if not adjustment_id:
            raise ApiError(400, "INVALID_BODY", "adjustment_id is required")
        extra = parse_decimal(payload.get("extra_rider_payout"), "extra_rider_payout")
        p_ratio = parse_decimal(payload.get("platform_share_ratio"), "platform_share_ratio")
        a_ratio = parse_decimal(payload.get("agent_share_ratio"), "agent_share_ratio")
        if p_ratio + a_ratio != Decimal("1"):
            raise ApiError(400, "INVALID_RATIOS", "platform_share_ratio + agent_share_ratio must equal 1")
        if p_ratio > 1 or a_ratio > 1:
            raise ApiError(400, "INVALID_RATIOS", "ratios must be <= 1")
        reason = payload.get("reason")
        occurred_at = norm_ts_or(payload.get("occurred_at"), now_iso(), "occurred_at")
        recorded_at = norm_ts_or(payload.get("recorded_at"), occurred_at, "recorded_at")
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT response_json FROM delivery_adjustments WHERE adjustment_id=?",
                (adjustment_id,),
            ).fetchone()
            if existing is not None:
                return 200, json.loads(existing["response_json"])
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND")
            if order["status"] != "COMPLETED":
                raise ApiError(409, "ORDER_NOT_COMPLETED")
            decimals = int(order["currency_decimals"])
            currency = order["settlement_currency"]
            extra_q = quantize(extra, decimals)
            platform_share = quantize(extra_q * p_ratio, decimals)
            agent_share = quantize(extra_q - platform_share, decimals)
            # 骑手补贴即时入已结算可用余额；平台/代理按比例扣减
            acct.credit_settled(
                conn, order["rider_id"], currency, decimals, extra_q,
                event_type="DELIVERY_ADJUSTMENT", order_id=order_id,
                occurred_at=occurred_at, recorded_at=recorded_at,
            )
            acct.debit_settled(
                conn, acct.PLATFORM_ENTITY, currency, decimals, platform_share,
                event_type="DELIVERY_ADJUSTMENT", order_id=order_id,
                occurred_at=occurred_at, recorded_at=recorded_at,
            )
            acct.debit_settled(
                conn, order["agent_id"], currency, decimals, agent_share,
                event_type="DELIVERY_ADJUSTMENT", order_id=order_id,
                occurred_at=occurred_at, recorded_at=recorded_at,
            )
            acct.insert_ledger_entry(
                conn,
                order_id=order_id,
                entry_type="DELIVERY_ADJUSTMENT",
                country=order["country"],
                currency=currency,
                decimals=decimals,
                merchant_id=order["merchant_id"],
                agent_id=order["agent_id"],
                rider_id=order["rider_id"],
                store_id=order["store_id"],
                merchant_delta=Decimal("0"),
                platform_delta=-platform_share,
                agent_delta=-agent_share,
                rider_delta=extra_q,
                tax_delta=Decimal("0"),
                customer_cash_delta=Decimal("0"),
                occurred_at=occurred_at,
                recorded_at=recorded_at,
                explanation=f"Delivery adjustment: {reason or ''}".strip(),
                source_type="DELIVERY_ADJUSTMENT",
                source_id=adjustment_id,
                period=period_of(occurred_at),
            )
            response = {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}
            maybe_inject_mid_fault()
            conn.execute(
                "INSERT INTO delivery_adjustments(adjustment_id,order_id,extra_rider_payout,"
                "platform_share,agent_share,reason,occurred_at,recorded_at,response_json) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (adjustment_id, order_id, fmt_money(extra_q, decimals),
                 fmt_money(platform_share, decimals), fmt_money(agent_share, decimals),
                 None if reason is None else str(reason), occurred_at, recorded_at,
                 json.dumps(response, ensure_ascii=False)),
            )
            return 200, response

    # ------------------------------------------------------------------
    # #20-22 投诉争议
    # ------------------------------------------------------------------
    def _entity_permission_for_merchant(self, conn, actor_id, merchant_id, order_store_id=None):
        actor = (actor_id or "HQ").strip() or "HQ"
        if actor == "HQ":
            return True
        if self.org.is_ancestor_or_self(conn, actor, merchant_id):
            return True
        if order_store_id and self.org.is_ancestor_or_self(conn, actor, order_store_id):
            return True
        return False

    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        dispute_id = str(payload.get("dispute_id") or "").strip()
        order_id = str(payload.get("order_id") or "").strip()
        merchant_id = str(payload.get("merchant_id") or "").strip()
        currency = str(payload.get("currency") or "").strip().upper()
        if not dispute_id or not order_id or not merchant_id or not currency:
            raise ApiError(400, "INVALID_BODY", "dispute_id, order_id, merchant_id, currency are required")
        freeze = parse_decimal(payload.get("freeze_amount"), "freeze_amount")
        reason = payload.get("reason")
        opened_at = norm_ts_or(payload.get("opened_at"), now_iso(), "opened_at")
        recorded_at = norm_ts_or(payload.get("recorded_at"), opened_at, "recorded_at")
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)
            ).fetchone()
            if existing is not None:
                decimals = int(existing["currency_decimals"])
                frozen = parse_decimal(existing["frozen_remaining"], "frozen_remaining", allow_negative=True)
                return 200, {
                    "ok": True, "dispute_id": dispute_id,
                    "status": existing["status"],
                    "frozen_amount": fmt_money(frozen, decimals),
                }
            if not self._entity_permission_for_merchant(conn, "HQ", merchant_id):
                pass  # 占位（open 无 actor 限制）
            decimals = decimals_for_currency(conn, currency, str(payload.get("freeze_amount")))
            order = conn.execute(
                "SELECT store_id,merchant_id FROM orders WHERE order_id=?", (order_id,)
            ).fetchone()
            store_id = order["store_id"] if order is not None else None
            if order is not None and order["merchant_id"]:
                merchant_id = order["merchant_id"]
            freeze_q = quantize(freeze, decimals)
            acct.adjust_account(
                conn, merchant_id, currency, decimals, event_type="DISPUTE_FREEZE",
                frozen_delta=freeze_q, order_id=order_id,
                occurred_at=opened_at, recorded_at=recorded_at,
            )
            frozen_str = fmt_money(freeze_q, decimals)
            maybe_inject_mid_fault()
            conn.execute(
                "INSERT INTO disputes(dispute_id,order_id,merchant_id,currency,currency_decimals,"
                "reason,status,verdict,original_frozen,frozen_remaining,penalty_total,"
                "opened_at,opened_recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (dispute_id, order_id, merchant_id, currency, decimals,
                 None if reason is None else str(reason), "OPEN", None,
                 frozen_str, frozen_str, fmt_money(Decimal("0"), decimals),
                 opened_at, recorded_at),
            )
            return 200, {
                "ok": True, "dispute_id": dispute_id, "status": "OPEN",
                "frozen_amount": frozen_str,
            }

    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        if not event_id:
            raise ApiError(400, "INVALID_BODY", "event_id is required")
        verdict = str(payload.get("verdict") or "").upper()
        if verdict not in VALID_VERDICTS:
            raise ApiError(400, "INVALID_VERDICT", f"unknown verdict {verdict}")
        penalty_total = parse_decimal(payload.get("penalty_total"), "penalty_total", default="0")
        ratio = parse_decimal(payload.get("merchant_penalty_ratio"), "merchant_penalty_ratio", default="1")
        if ratio > 1:
            raise ApiError(400, "INVALID_AMOUNT", "merchant_penalty_ratio must be <= 1")
        occurred_at = norm_ts_or(payload.get("occurred_at"), now_iso(), "occurred_at")
        recorded_at = norm_ts_or(payload.get("recorded_at"), occurred_at, "recorded_at")
        with self.db.transaction() as conn:
            disp = conn.execute(
                "SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)
            ).fetchone()
            if disp is None:
                raise ApiError(404, "NOT_FOUND", f"dispute {dispute_id} not found")
            if disp["status"] == "RESOLVED":
                if disp["resolve_event_id"] == event_id and disp["resolve_response_json"]:
                    return 200, json.loads(disp["resolve_response_json"])
                raise ApiError(409, "DISPUTE_ALREADY_RESOLVED")
            decimals = int(disp["currency_decimals"])
            currency = disp["currency"]
            merchant_id = disp["merchant_id"]
            order_id = disp["order_id"]
            order = conn.execute(
                "SELECT store_id,country FROM orders WHERE order_id=?", (order_id,)
            ).fetchone()
            store_id = order["store_id"] if order is not None else None
            order_country = order["country"] if order is not None else None
            frozen_rem = parse_decimal(disp["frozen_remaining"], "frozen_remaining", allow_negative=True)
            if frozen_rem != 0:
                acct.adjust_account(
                    conn, merchant_id, currency, decimals, event_type="DISPUTE_UNFREEZE",
                    frozen_delta=-frozen_rem, order_id=order_id,
                    occurred_at=occurred_at, recorded_at=recorded_at,
                )
            penalty_q = quantize(penalty_total, decimals)
            if verdict == "DISMISS":
                acct.insert_ledger_entry(
                    conn, order_id=order_id, entry_type="DISPUTE_DISMISS",
                    country=order_country, currency=currency, decimals=decimals,
                    merchant_id=merchant_id,
                    agent_id=self._order_agent(conn, order_id),
                    rider_id=self._order_rider(conn, order_id),
                    store_id=store_id,
                    occurred_at=occurred_at, recorded_at=recorded_at,
                    explanation="Dispute dismissed without penalty",
                    source_type="DISPUTE", source_id=dispute_id,
                    period=period_of(occurred_at),
                )
                stored_penalty = Decimal("0")
            elif verdict == "MERCHANT_PENALTY":
                acct.debit_settled(
                    conn, merchant_id, currency, decimals, penalty_q,
                    event_type="DISPUTE_PENALTY", order_id=order_id,
                    occurred_at=occurred_at, recorded_at=recorded_at,
                )
                acct.credit_settled(
                    conn, acct.PLATFORM_ENTITY, currency, decimals, penalty_q,
                    event_type="DISPUTE_PENALTY", order_id=order_id,
                    occurred_at=occurred_at, recorded_at=recorded_at,
                )
                acct.insert_ledger_entry(
                    conn, order_id=order_id, entry_type="DISPUTE_PENALTY",
                    country=order_country, currency=currency, decimals=decimals,
                    merchant_id=merchant_id,
                    agent_id=self._order_agent(conn, order_id),
                    rider_id=self._order_rider(conn, order_id),
                    store_id=store_id,
                    merchant_delta=-penalty_q,
                    platform_delta=penalty_q,
                    occurred_at=occurred_at, recorded_at=recorded_at,
                    explanation="Dispute merchant penalty",
                    source_type="DISPUTE", source_id=dispute_id,
                    period=period_of(occurred_at),
                )
                stored_penalty = penalty_q
            else:  # SPLIT_LIABILITY
                merchant_pen = quantize(penalty_q * ratio, decimals)
                agent_pen = quantize(penalty_q - merchant_pen, decimals)
                agent_id = self._order_agent(conn, order_id)
                acct.debit_settled(
                    conn, merchant_id, currency, decimals, merchant_pen,
                    event_type="DISPUTE_PENALTY", order_id=order_id,
                    occurred_at=occurred_at, recorded_at=recorded_at,
                )
                if agent_id:
                    acct.debit_settled(
                        conn, agent_id, currency, decimals, agent_pen,
                        event_type="DISPUTE_PENALTY", order_id=order_id,
                        occurred_at=occurred_at, recorded_at=recorded_at,
                    )
                acct.credit_settled(
                    conn, acct.PLATFORM_ENTITY, currency, decimals, penalty_q,
                    event_type="DISPUTE_PENALTY", order_id=order_id,
                    occurred_at=occurred_at, recorded_at=recorded_at,
                )
                acct.insert_ledger_entry(
                    conn, order_id=order_id, entry_type="DISPUTE_PENALTY",
                    country=order_country, currency=currency, decimals=decimals,
                    merchant_id=merchant_id,
                    agent_id=agent_id,
                    rider_id=self._order_rider(conn, order_id),
                    store_id=store_id,
                    merchant_delta=-merchant_pen,
                    platform_delta=penalty_q,
                    agent_delta=-agent_pen,
                    occurred_at=occurred_at, recorded_at=recorded_at,
                    explanation="Dispute split liability penalty",
                    source_type="DISPUTE", source_id=dispute_id,
                    period=period_of(occurred_at),
                )
                stored_penalty = penalty_q
            response = {
                "ok": True, "dispute_id": dispute_id,
                "status": "RESOLVED", "verdict": verdict,
            }
            maybe_inject_mid_fault()
            zero = fmt_money(Decimal("0"), decimals)
            conn.execute(
                "UPDATE disputes SET status='RESOLVED', verdict=?, frozen_remaining=?, "
                "penalty_total=?, resolved_at=?, resolved_recorded_at=?, "
                "resolve_event_id=?, resolve_response_json=? WHERE dispute_id=?",
                (verdict, zero, fmt_money(stored_penalty, decimals),
                 occurred_at, recorded_at, event_id,
                 json.dumps(response, ensure_ascii=False), dispute_id),
            )
            return 200, response

    def _order_agent(self, conn, order_id: str):
        row = conn.execute("SELECT agent_id FROM orders WHERE order_id=?", (order_id,)).fetchone()
        return row["agent_id"] if row is not None else None

    def _order_rider(self, conn, order_id: str):
        row = conn.execute("SELECT rider_id FROM orders WHERE order_id=?", (order_id,)).fetchone()
        return row["rider_id"] if row is not None else None

    def get_dispute(self, dispute_id: str, query: dict[str, str],
                    actor_id: str | None) -> tuple[int, dict]:
        as_of_raw = query.get("as_of")
        as_of_norm = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            disp = conn.execute(
                "SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)
            ).fetchone()
            if disp is None:
                raise ApiError(404, "NOT_FOUND", f"dispute {dispute_id} not found")
            order = conn.execute(
                "SELECT store_id FROM orders WHERE order_id=?", (disp["order_id"],)
            ).fetchone()
            store_id = order["store_id"] if order is not None else None
            if not self._entity_permission_for_merchant(conn, actor_id, disp["merchant_id"], store_id):
                raise ApiError(403, "FORBIDDEN")
            decimals = int(disp["currency_decimals"])
            status = disp["status"]
            verdict = disp["verdict"]
            frozen = parse_decimal(disp["frozen_remaining"], "frozen_remaining", allow_negative=True)
            penalty = parse_decimal(disp["penalty_total"] or "0", "penalty_total", allow_negative=True)
            if as_of_norm is not None:
                if disp["opened_recorded_at"] and disp["opened_recorded_at"] > as_of_norm:
                    raise ApiError(404, "NOT_FOUND", f"dispute {dispute_id} not opened yet")
                if disp["resolved_recorded_at"] and disp["resolved_recorded_at"] <= as_of_norm:
                    status = "RESOLVED"
                    verdict = disp["verdict"]
                    frozen = Decimal("0")
                    penalty = parse_decimal(disp["penalty_total"] or "0", "penalty_total", allow_negative=True)
                else:
                    status = "OPEN"
                    verdict = None
                    frozen = parse_decimal(disp["original_frozen"], "original_frozen", allow_negative=True)
                    penalty = Decimal("0")
            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "order_id": disp["order_id"],
                "merchant_id": disp["merchant_id"],
                "currency": disp["currency"],
                "status": status,
                "verdict": verdict,
                "frozen_amount": fmt_money(frozen, decimals),
                "penalty_total": fmt_money(penalty, decimals),
            }

    # ------------------------------------------------------------------
    # #23 增值服务费扣收
    # ------------------------------------------------------------------
    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        charge_id = str(payload.get("charge_id") or "").strip()
        merchant_id = str(payload.get("merchant_id") or "").strip()
        currency = str(payload.get("currency") or "").strip().upper()
        if not charge_id or not merchant_id or not currency:
            raise ApiError(400, "INVALID_BODY", "charge_id, merchant_id, currency are required")
        country = str(payload.get("country") or "").strip().upper() or None
        service_type = payload.get("service_type")
        amount_ex = parse_decimal(payload.get("amount_ex_tax"), "amount_ex_tax")
        tax_rate = parse_decimal(payload.get("tax_rate"), "tax_rate")
        if tax_rate > 1:
            raise ApiError(400, "INVALID_AMOUNT", "tax_rate must be <= 1")
        occurred_at = norm_ts_or(payload.get("occurred_at"), now_iso(), "occurred_at")
        recorded_at = norm_ts_or(payload.get("recorded_at"), occurred_at, "recorded_at")
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT response_json FROM value_added_charges WHERE charge_id=?", (charge_id,)
            ).fetchone()
            if existing is not None:
                return 200, json.loads(existing["response_json"])
            if not conn.execute(
                "SELECT 1 FROM org_nodes WHERE node_id=?", (merchant_id,)
            ).fetchone():
                raise ApiError(404, "NOT_FOUND", f"merchant {merchant_id} not found")
            decimals = decimals_for_currency(conn, currency, str(payload.get("amount_ex_tax")))
            ex = quantize(amount_ex, decimals)
            tax = quantize(ex * tax_rate, decimals)
            total = quantize(ex + tax, decimals)
            debt_inc = acct.debit_settled(
                conn, merchant_id, currency, decimals, total,
                event_type="VALUE_ADDED", order_id="", occurred_at=occurred_at,
                recorded_at=recorded_at,
            )
            acct.credit_settled(
                conn, acct.PLATFORM_ENTITY, currency, decimals, ex,
                event_type="VALUE_ADDED", order_id="", occurred_at=occurred_at,
                recorded_at=recorded_at,
            )
            acct.credit_settled(
                conn, acct.TAX_ENTITY, currency, decimals, tax,
                event_type="VALUE_ADDED", order_id="", occurred_at=occurred_at,
                recorded_at=recorded_at,
            )
            if country is None:
                mrow = conn.execute(
                    "SELECT country FROM org_nodes WHERE node_id=?", (merchant_id,)
                ).fetchone()
                country = mrow["country"] if mrow is not None else None
            acct.insert_ledger_entry(
                conn, order_id="", entry_type="VALUE_ADDED", country=country, currency=currency,
                decimals=decimals, merchant_id=merchant_id,
                merchant_delta=-total, platform_delta=ex, tax_delta=tax,
                occurred_at=occurred_at, recorded_at=recorded_at,
                explanation=f"Value-added charge {service_type or ''}".strip(),
                source_type="VALUE_ADDED", source_id=charge_id,
                period=period_of(occurred_at),
            )
            response = {
                "ok": True,
                "charge_id": charge_id,
                "total_charged": fmt_money(total, decimals),
                "debt_incurred": fmt_money(debt_inc, decimals),
            }
            maybe_inject_mid_fault()
            conn.execute(
                "INSERT INTO value_added_charges(charge_id,merchant_id,country,currency,"
                "currency_decimals,service_type,amount_ex_tax,tax_rate,tax_amount,"
                "total_charged,debt_incurred,occurred_at,recorded_at,response_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (charge_id, merchant_id, country, currency, decimals,
                 None if service_type is None else str(service_type),
                 fmt_money(ex, decimals), str(tax_rate), fmt_money(tax, decimals),
                 fmt_money(total, decimals), fmt_money(debt_inc, decimals),
                 occurred_at, recorded_at, json.dumps(response, ensure_ascii=False)),
            )
            return 200, response

    # ------------------------------------------------------------------
    # #24 穿仓欠款主动追偿
    # ------------------------------------------------------------------
    def debt_clawback(self, payload: dict) -> tuple[int, dict]:
        clawback_id = str(payload.get("clawback_id") or "").strip()
        merchant_id = str(payload.get("merchant_id") or "").strip()
        currency = str(payload.get("currency") or "").strip().upper()
        if not clawback_id or not merchant_id or not currency:
            raise ApiError(400, "INVALID_BODY", "clawback_id, merchant_id, currency are required")
        recorded_at = norm_ts(payload.get("recorded_at"), "recorded_at")
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT response_json FROM debt_clawbacks WHERE clawback_id=?", (clawback_id,)
            ).fetchone()
            if existing is not None:
                return 200, json.loads(existing["response_json"])
            decimals = decimals_for_currency(conn, currency)
            recorded_dt = parse_ts(recorded_at)
            orders = conn.execute(
                "SELECT * FROM orders WHERE merchant_id=? AND funds_stage='PENDING' "
                "AND status IN ('COMPLETED','CANCELLED')",
                (merchant_id,),
            ).fetchall()
            for order in orders:
                business_at = order["business_at"]
                if not business_at:
                    continue
                due_dt = parse_ts(business_at) + timedelta(
                    days=int(order["settlement_delay_days"] or 0))
                if due_dt > recorded_dt:
                    continue
                acct.ensure_order_pending(conn, order)
                row = conn.execute(
                    "SELECT * FROM order_pending WHERE order_id=? AND role='merchant'",
                    (order["order_id"],),
                ).fetchone()
                if row is None:
                    continue
                amt = parse_decimal(row["amount"], "amount", allow_negative=True)
                if amt == 0:
                    continue
                conn.execute(
                    "UPDATE order_pending SET amount=? WHERE order_id=? AND role='merchant'",
                    (fmt_money(Decimal("0"), decimals), order["order_id"]),
                )
                if amt > 0:
                    acct.adjust_account(
                        conn, merchant_id, currency, decimals,
                        event_type="CLAWBACK_SETTLE",
                        pending_delta=-amt, settled_delta=amt,
                        order_id=order["order_id"],
                        occurred_at=recorded_at, recorded_at=recorded_at,
                    )
                else:
                    acct.adjust_account(
                        conn, merchant_id, currency, decimals,
                        event_type="CLAWBACK_SETTLE_CLEAR",
                        pending_delta=-amt, order_id=order["order_id"],
                        occurred_at=recorded_at, recorded_at=recorded_at,
                    )
                    acct.debit_settled(
                        conn, merchant_id, currency, decimals, -amt,
                        event_type="CLAWBACK_SETTLE", order_id=order["order_id"],
                        occurred_at=recorded_at, recorded_at=recorded_at,
                    )
            vals = acct.get_account_values(conn, merchant_id, currency)
            avail = acct.available_of(vals)
            debt = vals["debt_balance"]
            recover = quantize(min(avail, debt), decimals) if debt > 0 and avail > 0 else Decimal("0")
            if recover > 0:
                acct.adjust_account(
                    conn, merchant_id, currency, decimals, event_type="DEBT_RECOVERY",
                    settled_delta=-recover, debt_delta=-recover,
                    occurred_at=recorded_at, recorded_at=recorded_at,
                )
            remaining_debt = quantize(debt - recover, decimals)
            maybe_inject_mid_fault()
            response = {
                "ok": True,
                "clawback_id": clawback_id,
                "merchant_id": merchant_id,
                "recovered_amount": fmt_money(recover, decimals),
                "remaining_debt": fmt_money(remaining_debt, decimals),
            }
            conn.execute(
                "INSERT INTO debt_clawbacks(clawback_id,merchant_id,currency,"
                "currency_decimals,recorded_at,response_json) VALUES (?,?,?,?,?,?)",
                (clawback_id, merchant_id, currency, decimals, recorded_at,
                 json.dumps(response, ensure_ascii=False)),
            )
            return 200, response
