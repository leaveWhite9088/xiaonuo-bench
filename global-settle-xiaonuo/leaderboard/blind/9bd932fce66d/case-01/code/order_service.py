# -*- coding: utf-8 -*-
"""两阶段订单生命周期、乱序事件汇合、三方联合券扣减/退还、专属协议覆盖与订单解释服务模块（Round 2 升级）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from db import DatabaseManager, check_stage_fault
from fx_service import FxService
from ledger_service import LedgerService, PoolMovement
from money import (
    ONE,
    ZERO,
    ConflictError,
    NotFoundError,
    ValidationError,
    add_days_canonical,
    canonical_ts,
    fmt_money,
    fmt_rate,
    month_period,
    now_iso,
    quantize_money,
    to_decimal,
    to_non_negative_decimal,
    to_positive_decimal,
)
from org_service import OrgService
from pricing import (
    SplitResult,
    calculate_cancellation_split,
    calculate_completion_split,
)
from promo_service import PromoService
from refund_service import RefundService
from rule_service import RuleService

VALID_CANCEL_STAGES = frozenset({"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"})
VALID_FAULT_PARTIES = frozenset({"CUSTOMER", "MERCHANT", "PLATFORM"})


class OrderService:
    def __init__(
        self,
        db: DatabaseManager,
        org_service: OrgService,
        rule_service: RuleService,
        ledger_service: LedgerService,
        promo_service: PromoService,
        refund_service: RefundService,
        fx_service: FxService,
    ) -> None:
        self.db = db
        self.org_service = org_service
        self.rule_service = rule_service
        self.ledger_service = ledger_service
        self.promo_service = promo_service
        self.refund_service = refund_service
        self.fx_service = fx_service

    # -------------------- 校验工具 --------------------

    @staticmethod
    def _validate_create_payload(payload: dict) -> dict:
        order_id = (payload.get("order_id") or "").strip()
        country = (payload.get("country") or "").strip().upper()
        store_id = (payload.get("store_id") or "").strip()
        if not order_id or not country or not store_id:
            raise ValidationError("order_id, country, store_id are required")

        lines = payload.get("lines")
        if not isinstance(lines, list) or len(lines) == 0:
            raise ValidationError("lines must be a non-empty list")

        clean_lines = []
        orig_goods_sum = ZERO
        for i, line in enumerate(lines):
            if not isinstance(line, dict):
                raise ValidationError(f"lines[{i}] must be an object")
            unit_price = to_non_negative_decimal(line.get("unit_price"), f"lines[{i}].unit_price")
            raw_qty = line.get("qty")
            if isinstance(raw_qty, bool) or not isinstance(raw_qty, int) or raw_qty <= 0:
                raise ValidationError(f"lines[{i}].qty must be a positive integer")
            orig_goods_sum += unit_price * Decimal(raw_qty)
            clean_lines.append(
                {
                    "line_id": str(line.get("line_id") or f"L{i + 1}"),
                    "sku": str(line.get("sku") or ""),
                    "category": str(line.get("category") or "DEFAULT"),
                    "unit_price": format(unit_price, "f"),
                    "qty": raw_qty,
                }
            )

        customer_paid = to_non_negative_decimal(payload.get("customer_paid"), "customer_paid")

        raw_tax_charged = payload.get("tax_charged")
        tax_charged_str = None
        if raw_tax_charged is not None:
            tax_charged_str = format(to_non_negative_decimal(raw_tax_charged, "tax_charged"), "f")

        raw_fx = payload.get("fx_rate")
        fx_rate_str = None
        if raw_fx is not None:
            fx_rate_str = format(to_positive_decimal(raw_fx, "fx_rate"), "f")

        dp_raw = payload.get("delivery_pricing") or {}
        if not isinstance(dp_raw, dict):
            raise ValidationError("delivery_pricing must be an object")
        dp = {}
        for k in (
            "customer_delivery_fee",
            "rider_base_fee",
            "distance_surcharge",
            "weather_surcharge",
            "night_surcharge",
        ):
            dp[k] = format(to_non_negative_decimal(dp_raw.get(k, "0"), f"delivery_pricing.{k}"), "f")

        ordered_at_raw = payload.get("ordered_at")
        if not ordered_at_raw:
            raise ValidationError("ordered_at is required")
        ordered_at_ts = canonical_ts(ordered_at_raw, "ordered_at")
        rec_raw = payload.get("recorded_at") or ordered_at_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        coupons = payload.get("coupons") or []
        if not isinstance(coupons, list):
            raise ValidationError("coupons must be a list")

        event_id = (payload.get("event_id") or f"EVT_CREATE_{order_id}").strip()
        channel = str(payload.get("channel") or "")
        rider_id = payload.get("rider_id")
        if rider_id is not None:
            rider_id = str(rider_id).strip() or None
        order_currency = (payload.get("order_currency") or "").strip().upper() or "USD"

        return {
            "order_id": order_id,
            "event_id": event_id,
            "channel": channel,
            "country": country,
            "store_id": store_id,
            "rider_id": rider_id,
            "order_currency": order_currency,
            "lines": clean_lines,
            "orig_goods_sum": orig_goods_sum,
            "tax_charged": tax_charged_str,
            "coupons": coupons,
            "delivery_pricing": dp,
            "customer_paid": format(customer_paid, "f"),
            "fx_rate": fx_rate_str,
            "ordered_at": ordered_at_ts,
            "ordered_at_raw": ordered_at_raw,
            "recorded_at": rec_ts,
            "recorded_at_raw": rec_raw,
        }

    # -------------------- #07 创建订单 --------------------

    def create_order(self, payload: dict) -> tuple[int, dict]:
        data = self._validate_create_payload(payload)
        order_id = data["order_id"]

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT order_id, status, settlement_currency, splits_json FROM orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if existing:
                resp = {
                    "ok": True,
                    "order_id": existing["order_id"],
                    "duplicate": True,
                    "status": existing["status"],
                }
                if existing["status"] in ("COMPLETED", "CANCELLED"):
                    resp["settlement_currency"] = existing["settlement_currency"]
                    resp["splits"] = json.loads(existing["splits_json"] or "{}")
                return 200, resp

            store_status = self.org_service.get_store_status_at(conn, data["store_id"], data["ordered_at"])
            if store_status != "ACTIVE":
                raise ConflictError(f"Store {data['store_id']} is {store_status} and cannot accept new orders")

            # 跨境币种自动锁定不晚于下单日期的最新官方中间牌价（无可用汇率则拒单 409）
            if data["fx_rate"] is not None:
                fx_rate = to_positive_decimal(data["fx_rate"], "fx_rate")
            else:
                active_rule = self.rule_service.resolve_active_rule(conn, data["country"], at_ts=data["ordered_at"])
                if active_rule and active_rule["settlement_currency"] != data["order_currency"]:
                    quote = self.fx_service.resolve_fx_rate(
                        conn,
                        base_currency=data["order_currency"],
                        quote_currency=active_rule["settlement_currency"],
                        date_str=data["ordered_at_raw"][:10],
                        as_of_ts=data["recorded_at"],
                    )
                    if quote is None:
                        raise ConflictError(
                            f"No FX rate available for {data['order_currency']}/{active_rule['settlement_currency']} "
                            f"on {data['ordered_at_raw'][:10]}"
                        )
                    fx_rate = quote["rate"]
                    data["fx_rate"] = format(fx_rate, "f")
                else:
                    fx_rate = ONE

            # 在原子事务内校验并扣减三方联合活动预算池与单次优惠券（高并发防超支）
            fallback_dec = self.rule_service.get_currency_decimals(conn, data["order_currency"])
            resolved_coupons = self.promo_service.reserve_coupons_for_order_tx(
                conn,
                order_id=order_id,
                raw_coupons=data["coupons"],
                orig_goods_total=data["orig_goods_sum"],
                ordered_at_ts=data["ordered_at"],
                recorded_at_ts=data["recorded_at"],
                fx_rate=fx_rate,
                fallback_decimals=fallback_dec,
            )

            conn.execute(
                """
                INSERT INTO orders(
                    order_id, create_event_id, channel, country, store_id, rider_id,
                    order_currency, lines_json, tax_charged, coupons_json, resolved_coupons_json,
                    delivery_pricing_json, customer_paid, fx_rate,
                    ordered_at, ordered_at_raw, created_recorded_at, created_recorded_at_raw,
                    status, funds_stage
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'UNSETTLED')
                """,
                (
                    order_id,
                    data["event_id"],
                    data["channel"],
                    data["country"],
                    data["store_id"],
                    data["rider_id"],
                    data["order_currency"],
                    json.dumps(data["lines"], ensure_ascii=False),
                    data["tax_charged"],
                    json.dumps(data["coupons"], ensure_ascii=False),
                    json.dumps(resolved_coupons, ensure_ascii=False),
                    json.dumps(data["delivery_pricing"], ensure_ascii=False),
                    data["customer_paid"],
                    data["fx_rate"],
                    data["ordered_at"],
                    data["ordered_at_raw"],
                    data["recorded_at"],
                    data["recorded_at_raw"],
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO idempotency_events(event_id, event_type, ref_id, created_at)
                VALUES (?, 'ORDER_CREATE', ?, ?)
                """,
                (data["event_id"], order_id, data["recorded_at"]),
            )

            pending_evt = conn.execute(
                """
                SELECT id, event_type, payload_json FROM pending_order_events
                WHERE order_id = ? AND consumed = 0
                ORDER BY id ASC
                LIMIT 1
                """,
                (order_id,),
            ).fetchone()

            if pending_evt is not None:
                order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                evt_payload = json.loads(pending_evt["payload_json"])
                if pending_evt["event_type"] == "COMPLETE":
                    settled_resp = self._settle_completion_tx(conn, order_row, evt_payload)
                else:
                    settled_resp = self._settle_cancellation_tx(conn, order_row, evt_payload)
                conn.execute("UPDATE pending_order_events SET consumed = 1 WHERE id = ?", (pending_evt["id"],))
                return 200, settled_resp

        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "CREATED",
        }

    # -------------------- #08 订单完单履约结算 --------------------

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        order_id = (order_id or "").strip()
        if not order_id:
            raise ValidationError("order_id is required")
        completed_at_raw = payload.get("completed_at")
        if not completed_at_raw:
            raise ValidationError("completed_at is required")
        canonical_ts(completed_at_raw, "completed_at")
        if payload.get("recorded_at"):
            canonical_ts(payload["recorded_at"], "recorded_at")
        event_id = (payload.get("event_id") or f"EVT_COMPLETE_{order_id}").strip()

        with self.db.transaction(immediate=True) as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None:
                return self._buffer_pending_event_tx(conn, order_id, "COMPLETE", event_id, payload)

            if order["status"] == "COMPLETED":
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "COMPLETED",
                    "settlement_currency": order["settlement_currency"],
                    "splits": json.loads(order["splits_json"] or "{}"),
                }
            if order["status"] == "CANCELLED":
                raise ConflictError(f"Order {order_id} is already CANCELLED and cannot be completed")

            resp = self._settle_completion_tx(conn, order, payload)
            return 200, resp

    # -------------------- #09 订单取消与违约餐损结算 --------------------

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        order_id = (order_id or "").strip()
        if not order_id:
            raise ValidationError("order_id is required")
        stage = (payload.get("stage") or "").strip().upper()
        fault_party = (payload.get("fault_party") or "").strip().upper()
        if stage not in VALID_CANCEL_STAGES:
            raise ValidationError(f"Invalid cancel stage: {stage}")
        if fault_party not in VALID_FAULT_PARTIES:
            raise ValidationError(f"Invalid fault_party: {fault_party}")
        cancelled_at_raw = payload.get("cancelled_at")
        if not cancelled_at_raw:
            raise ValidationError("cancelled_at is required")
        canonical_ts(cancelled_at_raw, "cancelled_at")
        if payload.get("recorded_at"):
            canonical_ts(payload["recorded_at"], "recorded_at")
        event_id = (payload.get("event_id") or f"EVT_CANCEL_{order_id}").strip()

        with self.db.transaction(immediate=True) as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None:
                return self._buffer_pending_event_tx(conn, order_id, "CANCEL", event_id, payload)

            if order["status"] == "CANCELLED":
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "CANCELLED",
                    "settlement_currency": order["settlement_currency"],
                    "splits": json.loads(order["splits_json"] or "{}"),
                }
            if order["status"] == "COMPLETED":
                raise ConflictError(f"Order {order_id} is already COMPLETED and cannot be cancelled")

            resp = self._settle_cancellation_tx(conn, order, payload)
            return 200, resp

    # -------------------- 乱序事件暂存与汇合核心 --------------------

    @staticmethod
    def _buffer_pending_event_tx(
        conn: sqlite3.Connection,
        order_id: str,
        event_type: str,
        event_id: str,
        payload: dict,
    ) -> tuple[int, dict]:
        rows = conn.execute(
            "SELECT event_type, event_id FROM pending_order_events WHERE order_id = ? AND consumed = 0",
            (order_id,),
        ).fetchall()
        for r in rows:
            if r["event_type"] == event_type:
                return 202, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "PENDING_CREATE",
                }
            raise ConflictError(f"Conflicting pending event {r['event_type']} already buffered for {order_id}")

        conn.execute(
            """
            INSERT INTO pending_order_events(order_id, event_type, event_id, payload_json, consumed, created_at)
            VALUES (?, ?, ?, ?, 0, ?)
            """,
            (order_id, event_type, event_id, json.dumps(payload, ensure_ascii=False), now_iso()),
        )
        return 202, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_CREATE",
        }

    def _get_prior_monthly_gmv(
        self,
        conn: sqlite3.Connection,
        merchant_id: str | None,
        period: str,
    ) -> Decimal:
        """汇总商家当月已完成且未退的有效不含税成交额（兼容 Round 1 老单）。"""
        if not merchant_id:
            return ZERO
        rows = conn.execute(
            """
            SELECT goods_net_settled, commission_base_settled, refunded_comm_base
            FROM orders
            WHERE merchant_id_at_occurrence = ? AND period = ? AND status = 'COMPLETED'
            """,
            (merchant_id, period),
        ).fetchall()
        total = ZERO
        for r in rows:
            base = (
                to_decimal(r["commission_base_settled"])
                if r["commission_base_settled"] is not None
                else to_decimal(r["goods_net_settled"])
            )
            refunded = to_decimal(r["refunded_comm_base"] or "0")
            total += max(ZERO, base - refunded)
        return total

    def _commit_settlement_tx(
        self,
        conn: sqlite3.Connection,
        *,
        order: sqlite3.Row,
        status: str,
        entry_type: str,
        event_id: str,
        occurred_at: str,
        occurred_at_raw: str,
        recorded_at: str,
        recorded_at_raw: str,
        rule: dict,
        fx_rate: Decimal,
        merchant_id: str | None,
        agent_id: str | None,
        rider_id: str | None,
        split: SplitResult,
        explanation: str,
        cancel_stage: str | None = None,
        cancel_fault_party: str | None = None,
    ) -> dict:
        order_id = order["order_id"]
        currency = rule["settlement_currency"]
        decimals = int(rule["currency_decimals"])
        period = month_period(occurred_at_raw)
        splits_dict = split.to_splits_dict(decimals)
        tax_bd_dict = split.to_tax_breakdown_dict(decimals)
        line_settle_json = json.dumps([ls.to_dict(decimals) for ls in split.line_settlements], ensure_ascii=False)

        has_pending_funds = any(v != ZERO for v in (split.merchant_net, split.agent_net, split.rider_net))
        funds_stage = "PENDING" if has_pending_funds else "RELEASED"
        # 若下单与完单跨越 ASSUME_LIABILITIES 过户边界，在途待结算款归属承债新商家
        pending_owner_merchant, _ = self.org_service.resolve_liability_owner(
            conn,
            store_id=order["store_id"],
            orig_merchant_id=merchant_id,
            orig_agent_id=agent_id,
            order_ordered_at=order["ordered_at"],
            event_occurred_at=occurred_at,
        )
        pending_splits_json = json.dumps(
            {
                "merchant_net": fmt_money(split.merchant_net if has_pending_funds else ZERO, decimals),
                "agent_net": fmt_money(split.agent_net if has_pending_funds else ZERO, decimals),
                "rider_net": fmt_money(split.rider_net if has_pending_funds else ZERO, decimals),
            },
            ensure_ascii=False,
        )
        delay_days = int(rule["settlement_delay_days"])
        release_eligible_at = add_days_canonical(occurred_at_raw, delay_days)

        # 写入步骤 1：更新订单状态与结算快照
        conn.execute(
            """
            UPDATE orders SET
                status = ?,
                funds_stage = ?,
                settled_event_id = ?,
                settled_at = ?,
                settled_at_raw = ?,
                settled_recorded_at = ?,
                settled_recorded_at_raw = ?,
                cancel_stage = ?,
                cancel_fault_party = ?,
                settlement_currency = ?,
                currency_decimals = ?,
                fx_rate_used = ?,
                rule_id_used = ?,
                contract_id_used = ?,
                merchant_id_at_occurrence = ?,
                pending_owner_merchant_id = ?,
                agent_id_at_occurrence = ?,
                rider_id_at_occurrence = ?,
                goods_net_settled = ?,
                commission_base_settled = ?,
                platform_comm_settled = ?,
                agent_comm_settled = ?,
                platform_coupon_settled = ?,
                agent_coupon_settled = ?,
                merchant_coupon_settled = ?,
                period = ?,
                release_eligible_at = ?,
                tax_breakdown_json = ?,
                splits_json = ?,
                line_settlement_json = ?,
                pending_splits_json = ?
            WHERE order_id = ?
            """,
            (
                status,
                funds_stage,
                event_id,
                occurred_at,
                occurred_at_raw,
                recorded_at,
                recorded_at_raw,
                cancel_stage,
                cancel_fault_party,
                currency,
                decimals,
                fmt_rate(fx_rate, min_decimals=4),
                rule["rule_id"],
                rule.get("contract_id_used"),
                merchant_id,
                pending_owner_merchant,
                agent_id,
                rider_id,
                fmt_money(split.goods_net, decimals),
                fmt_money(split.commission_base, decimals),
                fmt_money(split.platform_comm, decimals),
                fmt_money(split.agent_comm, decimals),
                fmt_money(split.plat_coupon, decimals),
                fmt_money(split.agent_coupon, decimals),
                fmt_money(split.merch_coupon, decimals),
                period,
                release_eligible_at,
                json.dumps(tax_bd_dict, ensure_ascii=False),
                json.dumps(splits_dict, ensure_ascii=False),
                line_settle_json,
                pending_splits_json,
                order_id,
            ),
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        # 写入步骤 2：追加不可变总账五方分录（含分类税额明细与关账期自动路由）
        self.ledger_service.append_ledger_entry(
            conn,
            order_id=order_id,
            entry_type=entry_type,
            period=period,
            country=order["country"],
            currency=currency,
            decimals=decimals,
            store_id=order["store_id"],
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id,
            merchant_delta=split.merchant_net,
            platform_delta=split.platform_net,
            agent_delta=split.agent_net,
            rider_delta=split.rider_net,
            tax_delta=split.tax_amount,
            customer_cash_delta=split.customer_paid,
            occurred_at=occurred_at,
            occurred_at_raw=occurred_at_raw,
            recorded_at=recorded_at,
            recorded_at_raw=recorded_at_raw,
            explanation=explanation,
            tax_breakdown_delta=split.tax_breakdown,
        )

        # 写入步骤 3 & 4：资金池流水与物化余额
        ref_type = "ORDER_COMPLETE" if status == "COMPLETED" else "ORDER_CANCEL"
        movements: list[PoolMovement] = []
        if pending_owner_merchant and split.merchant_net != ZERO:
            movements.append(
                PoolMovement(pending_owner_merchant, currency, "PENDING", split.merchant_net, ref_type, order_id, occurred_at, recorded_at)
            )
        if agent_id and split.agent_net != ZERO:
            movements.append(
                PoolMovement(agent_id, currency, "PENDING", split.agent_net, ref_type, order_id, occurred_at, recorded_at)
            )
        if rider_id and split.rider_net != ZERO:
            movements.append(
                PoolMovement(rider_id, currency, "PENDING", split.rider_net, ref_type, order_id, occurred_at, recorded_at)
            )
        if split.platform_net != ZERO:
            movements.append(
                PoolMovement("PLATFORM", currency, "SETTLED", split.platform_net, ref_type, order_id, occurred_at, recorded_at)
            )
        if split.tax_amount != ZERO:
            movements.append(
                PoolMovement("TAX", currency, "SETTLED", split.tax_amount, ref_type, order_id, occurred_at, recorded_at)
            )
        self.ledger_service.apply_movements_batch(conn, movements)

        conn.execute(
            """
            INSERT OR IGNORE INTO idempotency_events(event_id, event_type, ref_id, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (event_id, ref_type, order_id, recorded_at),
        )

        # 若为全额无责取消（如 BEFORE_ACCEPT / PLATFORM 责 / 无扣款取消），自动退回优惠券与活动预算池
        if status == "CANCELLED" and (
            cancel_stage == "BEFORE_ACCEPT"
            or (
                split.customer_paid == ZERO
                and split.merchant_net == ZERO
                and split.platform_net == ZERO
                and split.agent_net == ZERO
                and split.rider_net == ZERO
            )
        ):
            resolved_coupons = json.loads(order["resolved_coupons_json"] or "[]")
            self.promo_service.release_coupons_for_cancel_tx(
                conn, order_id=order_id, resolved_coupons=resolved_coupons, recorded_at_ts=recorded_at
            )

        # 若为完单，自动消化此前乱序暂存的售后退款事件
        if status == "COMPLETED":
            self.refund_service.apply_pending_refunds_tx(conn, order_id)

        return {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": status,
            "settlement_currency": currency,
            "splits": splits_dict,
        }

    def _settle_completion_tx(self, conn: sqlite3.Connection, order: sqlite3.Row, payload: dict) -> dict:
        completed_at_raw = payload["completed_at"]
        completed_at_ts = canonical_ts(completed_at_raw, "completed_at")
        rec_raw = payload.get("recorded_at") or completed_at_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")
        event_id = (payload.get("event_id") or f"EVT_COMPLETE_{order['order_id']}").strip()

        rider_id = (payload.get("rider_id") or order["rider_id"] or "").strip() or None
        rider_prof = self.org_service.get_rider_profile_at(conn, rider_id, at_ts=completed_at_ts)
        # 按下单时刻解析订单归属商家与代理（确保 CLEAN_CUTOFF 过户前在途老单继续归属原商家）
        merchant_id, agent_id = self.org_service.resolve_store_ancestry(conn, order["store_id"], at_ts=order["ordered_at"])
        if merchant_id is None:
            merchant_id, agent_id = self.org_service.resolve_store_ancestry(conn, order["store_id"], at_ts=completed_at_ts)
        if agent_id is None:
            agent_id = rider_prof.get("agent_id")

        rule = self.rule_service.resolve_effective_rule(
            conn,
            country=order["country"],
            store_id=order["store_id"],
            merchant_id=merchant_id,
            at_ts=completed_at_ts,
        )
        if rule is None:
            rule = self.rule_service.resolve_effective_rule(
                conn,
                country=order["country"],
                store_id=order["store_id"],
                merchant_id=merchant_id,
                at_ts=order["ordered_at"],
            )
        if rule is None:
            raise NotFoundError(f"No active settlement rule for country={order['country']}")

        period = month_period(completed_at_raw)
        prior_gmv = self._get_prior_monthly_gmv(conn, merchant_id, period)

        fx_rate = to_positive_decimal(order["fx_rate"], "fx_rate") if order["fx_rate"] is not None else ONE
        tax_charged = to_non_negative_decimal(order["tax_charged"], "tax_charged") if order["tax_charged"] is not None else None
        resolved_coupons = json.loads(order["resolved_coupons_json"] or "[]")

        split = calculate_completion_split(
            lines=json.loads(order["lines_json"]),
            delivery_pricing=json.loads(order["delivery_pricing_json"]),
            customer_paid_order=to_non_negative_decimal(order["customer_paid"], "customer_paid"),
            tax_charged_override=tax_charged,
            rule=rule,
            rider_tier=rider_prof["tier"],
            prior_monthly_gmv=prior_gmv,
            coupons=resolved_coupons,
            fx_rate=fx_rate,
        )

        return self._commit_settlement_tx(
            conn,
            order=order,
            status="COMPLETED",
            entry_type="SETTLEMENT",
            event_id=event_id,
            occurred_at=completed_at_ts,
            occurred_at_raw=completed_at_raw,
            recorded_at=rec_ts,
            recorded_at_raw=rec_raw,
            rule=rule,
            fx_rate=fx_rate,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id,
            split=split,
            explanation="Order completion settlement",
        )

    def _settle_cancellation_tx(self, conn: sqlite3.Connection, order: sqlite3.Row, payload: dict) -> dict:
        stage = (payload.get("stage") or "").strip().upper()
        fault_party = (payload.get("fault_party") or "").strip().upper()
        cancelled_at_raw = payload["cancelled_at"]
        cancelled_at_ts = canonical_ts(cancelled_at_raw, "cancelled_at")
        rec_raw = payload.get("recorded_at") or cancelled_at_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")
        event_id = (payload.get("event_id") or f"EVT_CANCEL_{order['order_id']}").strip()

        rider_id = (payload.get("rider_id") or order["rider_id"] or "").strip() or None
        rider_prof = self.org_service.get_rider_profile_at(conn, rider_id, at_ts=cancelled_at_ts)
        merchant_id, agent_id = self.org_service.resolve_store_ancestry(conn, order["store_id"], at_ts=order["ordered_at"])
        if merchant_id is None:
            merchant_id, agent_id = self.org_service.resolve_store_ancestry(conn, order["store_id"], at_ts=cancelled_at_ts)
        if agent_id is None:
            agent_id = rider_prof.get("agent_id")

        rule = self.rule_service.resolve_effective_rule(
            conn,
            country=order["country"],
            store_id=order["store_id"],
            merchant_id=merchant_id,
            at_ts=cancelled_at_ts,
        )
        if rule is None:
            rule = self.rule_service.resolve_effective_rule(
                conn,
                country=order["country"],
                store_id=order["store_id"],
                merchant_id=merchant_id,
                at_ts=order["ordered_at"],
            )
        if rule is None:
            raise NotFoundError(f"No active settlement rule for country={order['country']}")

        period = month_period(cancelled_at_raw)
        prior_gmv = self._get_prior_monthly_gmv(conn, merchant_id, period)

        fx_rate = to_positive_decimal(order["fx_rate"], "fx_rate") if order["fx_rate"] is not None else ONE
        tax_charged = to_non_negative_decimal(order["tax_charged"], "tax_charged") if order["tax_charged"] is not None else None
        resolved_coupons = json.loads(order["resolved_coupons_json"] or "[]")

        split = calculate_cancellation_split(
            stage=stage,
            fault_party=fault_party,
            lines=json.loads(order["lines_json"]),
            delivery_pricing=json.loads(order["delivery_pricing_json"]),
            tax_charged_override=tax_charged,
            rule=rule,
            rider_tier=rider_prof["tier"],
            prior_monthly_gmv=prior_gmv,
            coupons=resolved_coupons,
            fx_rate=fx_rate,
        )

        return self._commit_settlement_tx(
            conn,
            order=order,
            status="CANCELLED",
            entry_type="CANCELLATION",
            event_id=event_id,
            occurred_at=cancelled_at_ts,
            occurred_at_raw=cancelled_at_raw,
            recorded_at=rec_ts,
            recorded_at_raw=rec_raw,
            rule=rule,
            fx_rate=fx_rate,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id,
            split=split,
            explanation=f"Order cancellation ({stage}, fault={fault_party})",
            cancel_stage=stage,
            cancel_fault_party=fault_party,
        )

    # -------------------- #12 单笔订单拆解与账本解释 --------------------

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        order_id = (order_id or "").strip()
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None

        with self.db.read_connection() as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None:
                raise NotFoundError(f"Order not found: {order_id}")
            if as_of_ts is not None and order["created_recorded_at"] > as_of_ts:
                raise NotFoundError(f"Order {order_id} not yet recorded as_of {as_of_raw}")

            org_snap = self.org_service.load_org_snapshot(conn, as_of_ts=as_of_ts)
            self.org_service.check_order_access(
                conn,
                store_id=order["store_id"],
                rider_id=order["rider_id_at_occurrence"] or order["rider_id"],
                merchant_id_at_occ=order["merchant_id_at_occurrence"],
                agent_id_at_occ=order["agent_id_at_occurrence"],
                as_of_ts=as_of_ts,
                snapshot=org_snap,
            )

            curr_merch, curr_agent = self.org_service.resolve_store_ancestry(
                conn, order["store_id"], snapshot=org_snap
            )

            if as_of_ts is not None:
                entries = conn.execute(
                    "SELECT * FROM ledger_entries WHERE order_id = ? AND recorded_at <= ? ORDER BY seq ASC",
                    (order_id, as_of_ts),
                ).fetchall()
            else:
                entries = conn.execute(
                    "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY seq ASC",
                    (order_id,),
                ).fetchall()

            settled_visible = order["settled_recorded_at"] is not None and (
                as_of_ts is None or order["settled_recorded_at"] <= as_of_ts
            )
            if settled_visible:
                eff_status = order["status"]
                if order["funds_stage"] == "RELEASED":
                    if order["released_recorded_at"] is None or as_of_ts is None or order["released_recorded_at"] <= as_of_ts:
                        eff_funds_stage = "RELEASED"
                    else:
                        eff_funds_stage = "PENDING"
                else:
                    eff_funds_stage = order["funds_stage"]
                ccy = order["settlement_currency"] or order["order_currency"]
                decimals = int(order["currency_decimals"]) if order["currency_decimals"] is not None else self.rule_service.get_currency_decimals(conn, ccy)
                fx_used = order["fx_rate_used"] or fmt_rate(ONE, 4)
                rule_used = order["rule_id_used"]
                merch_occ = order["merchant_id_at_occurrence"]
                agent_occ = order["agent_id_at_occurrence"]
            else:
                eff_status = "CREATED"
                eff_funds_stage = "UNSETTLED"
                ccy = order["order_currency"]
                decimals = self.rule_service.get_currency_decimals(conn, ccy)
                fx_used = fmt_rate(
                    to_positive_decimal(order["fx_rate"], "fx_rate") if order["fx_rate"] is not None else ONE, 4
                )
                rule_used = None
                merch_occ, agent_occ = curr_merch, curr_agent

            sum_cust = sum_merch = sum_plat = sum_agent = sum_rider = sum_tax = ZERO
            tax_bd_accum: dict[str, Decimal] = {}
            formatted_entries = []
            for e in entries:
                sum_cust += to_decimal(e["customer_cash_delta"])
                sum_merch += to_decimal(e["merchant_delta"])
                sum_plat += to_decimal(e["platform_delta"])
                sum_agent += to_decimal(e["agent_delta"])
                sum_rider += to_decimal(e["rider_delta"])
                sum_tax += to_decimal(e["tax_delta"])

                tb_e = json.loads(e["tax_breakdown_delta_json"] or "{}")
                if not tb_e and e["entry_type"] in ("SETTLEMENT", "CANCELLATION"):
                    tb_e = json.loads(order["tax_breakdown_json"] or "{}")
                for cat, v_str in tb_e.items():
                    tax_bd_accum[cat] = tax_bd_accum.get(cat, ZERO) + to_decimal(v_str)

                formatted_entries.append(
                    {
                        "entry_id": e["entry_id"],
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
                        "occurred_at": e["occurred_at_raw"],
                        "recorded_at": e["recorded_at_raw"],
                        "explanation": e["explanation"],
                    }
                )

            tax_bd = {cat: fmt_money(val, decimals) for cat, val in tax_bd_accum.items()} if settled_visible else {}

            net_splits = {
                "customer_paid": fmt_money(sum_cust, decimals),
                "merchant_net": fmt_money(sum_merch, decimals),
                "platform_net": fmt_money(sum_plat, decimals),
                "agent_net": fmt_money(sum_agent, decimals),
                "rider_net": fmt_money(sum_rider, decimals),
                "tax_amount": fmt_money(sum_tax, decimals),
            }

            return 200, {
                "ok": True,
                "order_id": order_id,
                "status": eff_status,
                "funds_stage": eff_funds_stage,
                "as_of": as_of_raw if as_of_raw else None,
                "settlement_currency": ccy,
                "fx_rate_used": fx_used,
                "rule_id_used": rule_used,
                "attribution": {
                    "store_id": order["store_id"],
                    "merchant_id_at_occurrence": merch_occ,
                    "agent_id_at_occurrence": agent_occ,
                    "current_merchant_id": curr_merch,
                    "current_agent_id": curr_agent,
                },
                "tax_breakdown": tax_bd,
                "net_splits": net_splits,
                "ledger_entries": formatted_entries,
            }
