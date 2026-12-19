# -*- coding: utf-8 -*-
"""多次部分/全额售后退款（含乱序暂存汇合与 Round 1 老单兼容）及骑手异常补贴调整服务模块。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from db import DatabaseManager, check_stage_fault
from ledger_service import LedgerService, PoolMovement, order_pending_merchant_owner, read_order_pending_splits
from money import (
    ONE,
    ZERO,
    ConflictError,
    NotFoundError,
    ValidationError,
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
    LineSettlement,
    calculate_refund_split,
    compute_goods_and_tax,
)
from rule_service import RuleService

VALID_REFUND_REASONS = frozenset(
    {"ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"}
)


class RefundService:
    def __init__(
        self,
        db: DatabaseManager,
        org_service: OrgService,
        rule_service: RuleService,
        ledger_service: LedgerService,
    ) -> None:
        self.db = db
        self.org_service = org_service
        self.rule_service = rule_service
        self.ledger_service = ledger_service

    # -------------------- #17 订单售后部分/全额退款 --------------------

    def create_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        order_id = (order_id or "").strip()
        refund_id = (payload.get("refund_id") or "").strip()
        reason = (payload.get("reason") or "").strip().upper()
        if not order_id or not refund_id:
            raise ValidationError("order_id and refund_id are required")
        if reason not in VALID_REFUND_REASONS:
            raise ValidationError(f"Invalid refund reason: {reason}")

        refunded_at_raw = payload.get("refunded_at")
        if not refunded_at_raw:
            raise ValidationError("refunded_at is required")
        canonical_ts(refunded_at_raw, "refunded_at")
        if payload.get("recorded_at"):
            canonical_ts(payload["recorded_at"], "recorded_at")

        # 校验金额字段合法性
        total_req = payload.get("total_refund_to_customer")
        if total_req is None:
            items_part = to_non_negative_decimal(payload.get("refund_items_amount") or "0", "refund_items_amount")
            deliv_part = to_non_negative_decimal(payload.get("refund_delivery_amount") or "0", "refund_delivery_amount")
            tax_part = to_non_negative_decimal(payload.get("refund_tax_amount") or "0", "refund_tax_amount")
            total_req = format(items_part + deliv_part + tax_part, "f")
            payload = {**payload, "total_refund_to_customer": total_req}
        to_positive_decimal(total_req, "total_refund_to_customer")
        if payload.get("refund_delivery_amount") is not None:
            to_non_negative_decimal(payload["refund_delivery_amount"], "refund_delivery_amount")
        if payload.get("refund_items_amount") is not None:
            to_non_negative_decimal(payload["refund_items_amount"], "refund_items_amount")
        if payload.get("refund_tax_amount") is not None:
            to_non_negative_decimal(payload["refund_tax_amount"], "refund_tax_amount")
        if payload.get("fx_rate") is not None:
            to_positive_decimal(payload["fx_rate"], "fx_rate")

        event_id = (payload.get("event_id") or f"EVT_REF_{refund_id}").strip()

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT refund_id, order_id, status FROM order_refunds WHERE refund_id = ?",
                (refund_id,),
            ).fetchone()
            if existing:
                if existing["order_id"] != order_id:
                    raise ConflictError(
                        f"refund_id {refund_id} already used by another order {existing['order_id']}"
                    )
                return 200, {
                    "ok": True,
                    "refund_id": existing["refund_id"],
                    "order_id": existing["order_id"],
                    "duplicate": True,
                    "status": existing["status"],
                }

            pending = conn.execute(
                "SELECT refund_id, order_id FROM pending_refund_events WHERE refund_id = ?",
                (refund_id,),
            ).fetchone()
            if pending:
                return 202, {
                    "ok": True,
                    "refund_id": pending["refund_id"],
                    "order_id": pending["order_id"],
                    "duplicate": True,
                    "status": "PENDING_ORDER",
                }

            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None or order["status"] == "CREATED":
                # 乱序早于建单/完单到达：暂存等待完单后自动依序回冲
                conn.execute(
                    """
                    INSERT INTO pending_refund_events(
                        refund_id, event_id, order_id, payload_json, consumed, created_at
                    ) VALUES (?, ?, ?, ?, 0, ?)
                    """,
                    (refund_id, event_id, order_id, json.dumps(payload, ensure_ascii=False), now_iso()),
                )
                return 202, {
                    "ok": True,
                    "refund_id": refund_id,
                    "order_id": order_id,
                    "duplicate": False,
                    "status": "PENDING_ORDER",
                }

            if order["status"] != "COMPLETED":
                raise ConflictError(f"Order {order_id} has status {order['status']} and cannot be refunded")

            self._apply_refund_tx(conn, order, payload)

        return 200, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "APPLIED",
        }

    def apply_pending_refunds_tx(self, conn: sqlite3.Connection, order_id: str) -> None:
        """订单完单落账后，在同一事务内自动依序消化所有乱序暂存的售后退款。"""
        pendings = conn.execute(
            """
            SELECT id, payload_json FROM pending_refund_events
            WHERE order_id = ? AND consumed = 0
            ORDER BY id ASC
            """,
            (order_id,),
        ).fetchall()
        for p in pendings:
            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            payload = json.loads(p["payload_json"])
            self._apply_refund_tx(conn, order, payload)
            conn.execute("UPDATE pending_refund_events SET consumed = 1 WHERE id = ?", (p["id"],))

    def _reconstruct_order_settlement_context(
        self,
        conn: sqlite3.Connection,
        order: sqlite3.Row,
    ) -> dict:
        """提取订单结算基线；兼容 Round 1 老单（缺少 Round 2 扩展列时实时精确重建）。"""
        rule = self.rule_service.resolve_rule_by_id(conn, order["rule_id_used"])
        if rule is None:
            rule = self.rule_service.resolve_active_rule(conn, order["country"], at_ts=order["settled_at"] or order["ordered_at"])
        decimals = int(order["currency_decimals"]) if order["currency_decimals"] is not None else (
            int(rule["currency_decimals"]) if rule else 2
        )
        tax_mode = rule["tax_mode"] if rule else "INCLUSIVE"
        default_tax_rate = to_non_negative_decimal(rule["default_tax_rate"], "default_tax_rate") if rule else ZERO
        cat_rates = (
            {k: to_non_negative_decimal(v, f"cat.{k}") for k, v in rule["category_tax_rates"].items()}
            if rule
            else {}
        )
        orig_fx = to_positive_decimal(order["fx_rate_used"] or "1", "fx_rate_used")
        splits = json.loads(order["splits_json"] or "{}")
        dp = json.loads(order["delivery_pricing_json"] or "{}")
        orig_customer_paid = to_decimal(splits.get("customer_paid", order["customer_paid"]))
        orig_delivery_fee = quantize_money(
            to_non_negative_decimal(dp.get("customer_delivery_fee", "0")) * orig_fx, decimals
        )
        orig_rider_net = to_decimal(splits.get("rider_net", "0"))
        orig_goods_net = to_decimal(order["goods_net_settled"])
        orig_tax_total = to_decimal(splits.get("tax_amount", "0"))

        raw_line_settle = order["line_settlement_json"]
        if raw_line_settle:
            line_settlements = [LineSettlement.from_dict(d) for d in json.loads(raw_line_settle)]
        else:
            # Round 1 老单平滑兼容：用原规则与原明细精确重建每行税额与实付额
            tax_charged = (
                to_non_negative_decimal(order["tax_charged"]) if order["tax_charged"] is not None else None
            )
            gt = compute_goods_and_tax(
                lines=json.loads(order["lines_json"]),
                tax_mode=tax_mode,
                default_tax_rate=default_tax_rate,
                category_tax_rates=cat_rates,
                decimals=decimals,
                coupons=json.loads(order["resolved_coupons_json"] or "[]"),
                tax_charged_override=tax_charged,
                retention_ratio=ONE,
                fx_rate=orig_fx,
            )
            line_settlements = gt.line_settlements

        orig_plat_cpn = to_decimal(order["platform_coupon_settled"] or "0")
        orig_agent_cpn = to_decimal(order["agent_coupon_settled"] or "0")

        if order["platform_comm_settled"] is not None:
            orig_plat_comm = to_decimal(order["platform_comm_settled"])
        else:
            orig_plat_comm = quantize_money(
                to_decimal(splits.get("platform_net", "0")) + orig_plat_cpn - orig_delivery_fee + orig_rider_net,
                decimals,
            )

        if order["agent_comm_settled"] is not None:
            orig_agent_comm = to_decimal(order["agent_comm_settled"])
        else:
            orig_agent_comm = quantize_money(
                to_decimal(splits.get("agent_net", "0")) + orig_agent_cpn,
                decimals,
            )

        orig_comm_base = (
            to_decimal(order["commission_base_settled"])
            if order["commission_base_settled"] is not None
            else orig_goods_net
        )

        return {
            "decimals": decimals,
            "tax_mode": tax_mode,
            "default_tax_rate": default_tax_rate,
            "category_tax_rates": cat_rates,
            "orig_fx": orig_fx,
            "orig_customer_paid": orig_customer_paid,
            "orig_delivery_fee": orig_delivery_fee,
            "orig_rider_net": orig_rider_net,
            "orig_goods_net": orig_goods_net,
            "orig_comm_base": orig_comm_base,
            "orig_plat_comm": orig_plat_comm,
            "orig_agent_comm": orig_agent_comm,
            "orig_plat_cpn": orig_plat_cpn,
            "orig_agent_cpn": orig_agent_cpn,
            "orig_tax_total": orig_tax_total,
            "line_settlements": line_settlements,
        }

    def _apply_refund_tx(self, conn: sqlite3.Connection, order: sqlite3.Row, payload: dict) -> None:
        order_id = order["order_id"]
        refund_id = payload["refund_id"].strip()
        event_id = (payload.get("event_id") or f"EVT_REF_{refund_id}").strip()
        reason = payload["reason"].strip().upper()
        refunded_at_raw = payload["refunded_at"]
        refunded_at_ts = canonical_ts(refunded_at_raw, "refunded_at")
        rec_raw = payload.get("recorded_at") or refunded_at_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        ctx = self._reconstruct_order_settlement_context(conn, order)
        decimals = ctx["decimals"]
        currency = order["settlement_currency"] or order["order_currency"]

        refund_fx = (
            to_positive_decimal(payload["fx_rate"], "fx_rate")
            if payload.get("fx_rate") is not None
            else ctx["orig_fx"]
        )
        total_refund = quantize_money(
            to_positive_decimal(payload["total_refund_to_customer"], "total_refund_to_customer") * refund_fx,
            decimals,
        )
        refund_deliv = quantize_money(
            to_non_negative_decimal(payload.get("refund_delivery_amount") or "0", "refund_delivery_amount") * refund_fx,
            decimals,
        )
        refund_tax_override = (
            quantize_money(to_non_negative_decimal(payload["refund_tax_amount"], "refund_tax_amount") * refund_fx, decimals)
            if payload.get("refund_tax_amount") is not None
            else None
        )

        # 校验总退额与运费退额不超限（409）
        prev_total_refunded = to_decimal(order["refunded_total"] or "0")
        if prev_total_refunded + total_refund > ctx["orig_customer_paid"]:
            raise ConflictError(
                f"Over-refund on {order_id}: prev={prev_total_refunded} + req={total_refund} > paid={ctx['orig_customer_paid']}"
            )
        prev_deliv_rev = to_decimal(order["refunded_delivery"] or "0")
        if reason != "GOODWILL" and prev_deliv_rev + refund_deliv > ctx["orig_delivery_fee"]:
            raise ConflictError(
                f"Over-refund delivery on {order_id}: prev={prev_deliv_rev} + req={refund_deliv} > {ctx['orig_delivery_fee']}"
            )

        line_refunds_scaled = []
        for lr in payload.get("line_refunds") or []:
            line_refunds_scaled.append(
                {
                    "line_id": str(lr.get("line_id") or ""),
                    "refund_amount": format(
                        quantize_money(to_non_negative_decimal(lr.get("refund_amount", "0")) * refund_fx, decimals),
                        "f",
                    ),
                }
            )

        prev_cum_lines = {
            k: to_decimal(v) for k, v in json.loads(order["refunded_lines_json"] or "{}").items()
        }

        try:
            calc = calculate_refund_split(
                reason=reason,
                decimals=decimals,
                tax_mode=ctx["tax_mode"],
                default_tax_rate=ctx["default_tax_rate"],
                category_tax_rates=ctx["category_tax_rates"],
                orig_customer_paid=ctx["orig_customer_paid"],
                orig_delivery_fee=ctx["orig_delivery_fee"],
                orig_rider_net=ctx["orig_rider_net"],
                orig_goods_net=ctx["orig_goods_net"],
                orig_comm_base=ctx["orig_comm_base"],
                orig_plat_comm=ctx["orig_plat_comm"],
                orig_agent_comm=ctx["orig_agent_comm"],
                orig_plat_cpn=ctx["orig_plat_cpn"],
                orig_agent_cpn=ctx["orig_agent_cpn"],
                orig_tax_total=ctx["orig_tax_total"],
                line_settlements=ctx["line_settlements"],
                prev_total_refunded=prev_total_refunded,
                prev_cum_lines_refunded=prev_cum_lines,
                prev_cum_goods_net_rev=to_decimal(order["refunded_goods_net"] or "0"),
                prev_cum_comm_base_rev=to_decimal(order["refunded_comm_base"] or "0"),
                prev_cum_plat_comm_rev=to_decimal(order["refunded_platform_comm"] or "0"),
                prev_cum_agent_comm_rev=to_decimal(order["refunded_agent_comm"] or "0"),
                prev_cum_plat_cpn_rev=to_decimal(order["refunded_platform_coupon"] or "0"),
                prev_cum_agent_cpn_rev=to_decimal(order["refunded_agent_coupon"] or "0"),
                prev_cum_tax_rev=to_decimal(order["refunded_tax"] or "0"),
                prev_cum_delivery_rev=prev_deliv_rev,
                prev_cum_aborted_delivery_rev=to_decimal(order["refunded_aborted_delivery"] or "0"),
                prev_cum_rider_clawback=to_decimal(order["refunded_rider_clawback"] or "0"),
                line_refunds_req=line_refunds_scaled,
                refund_delivery_req=refund_deliv,
                refund_tax_override=refund_tax_override,
                total_refund_to_customer=total_refund,
            )
        except ValidationError as exc:
            if "exceeds" in str(exc).lower():
                raise ConflictError(str(exc)) from exc
            raise

        # 解析过户交割后的退款责任归属（ASSUME_LIABILITIES 由承债新商家及其代理承担；CLEAN_CUTOFF 仍归原商家）
        liable_merchant, liable_agent = self.org_service.resolve_liability_owner(
            conn,
            store_id=order["store_id"],
            orig_merchant_id=order["merchant_id_at_occurrence"],
            orig_agent_id=order["agent_id_at_occurrence"],
            order_ordered_at=order["ordered_at"],
            event_occurred_at=refunded_at_ts,
        )
        pending_owner_merch = order_pending_merchant_owner(order)
        orig_agent_id = order["agent_id_at_occurrence"]
        rider_id = order["rider_id_at_occurrence"]
        period = month_period(refunded_at_raw)

        # 决定各方在 PENDING 还是 SETTLED 扣减（仅当该主体正持有本单 PENDING 余额时才扣 PENDING）
        merch_to_pending = order["funds_stage"] == "PENDING" and liable_merchant == pending_owner_merch
        agent_to_pending = order["funds_stage"] == "PENDING" and liable_agent == orig_agent_id
        rider_to_pending = order["funds_stage"] == "PENDING"

        new_pending_json = order["pending_splits_json"]
        if order["funds_stage"] == "PENDING":
            cur_pend = read_order_pending_splits(order)
            if merch_to_pending:
                cur_pend["merchant_net"] = quantize_money(cur_pend["merchant_net"] + calc.merchant_delta, decimals)
            if agent_to_pending:
                cur_pend["agent_net"] = quantize_money(cur_pend["agent_net"] + calc.agent_delta, decimals)
            if rider_to_pending:
                cur_pend["rider_net"] = quantize_money(cur_pend["rider_net"] + calc.rider_delta, decimals)
            new_pending_json = json.dumps(
                {k: fmt_money(v, decimals) for k, v in cur_pend.items()}, ensure_ascii=False
            )

        new_total_refunded = quantize_money(prev_total_refunded + total_refund, decimals)

        # 写入步骤 1：写入退款记录表
        splits_delta = {
            "customer_cash_delta": fmt_money(calc.customer_cash_delta, decimals),
            "merchant_delta": fmt_money(calc.merchant_delta, decimals),
            "platform_delta": fmt_money(calc.platform_delta, decimals),
            "agent_delta": fmt_money(calc.agent_delta, decimals),
            "rider_delta": fmt_money(calc.rider_delta, decimals),
            "tax_delta": fmt_money(calc.tax_delta, decimals),
        }
        tb_delta_dict = {k: fmt_money(v, decimals) for k, v in calc.tax_breakdown_delta.items()}
        conn.execute(
            """
            INSERT INTO order_refunds(
                refund_id, event_id, order_id, reason, line_refunds_json,
                refund_items_amount, refund_delivery_amount, refund_tax_amount,
                total_refund_to_customer, fx_rate_used, currency, currency_decimals,
                status, splits_delta_json, tax_breakdown_delta_json,
                refunded_at, refunded_at_raw, recorded_at, recorded_at_raw
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?, ?)
            """,
            (
                refund_id,
                event_id,
                order_id,
                reason,
                json.dumps(payload.get("line_refunds") or [], ensure_ascii=False),
                str(payload["refund_items_amount"]) if payload.get("refund_items_amount") is not None else None,
                fmt_money(refund_deliv, decimals),
                fmt_money(refund_tax_override, decimals) if refund_tax_override is not None else None,
                fmt_money(total_refund, decimals),
                fmt_rate(refund_fx, 4),
                currency,
                decimals,
                json.dumps(splits_delta, ensure_ascii=False),
                json.dumps(tb_delta_dict, ensure_ascii=False),
                refunded_at_ts,
                refunded_at_raw,
                rec_ts,
                rec_raw,
            ),
        )

        # 写入步骤 2：更新订单累计已退状态
        conn.execute(
            """
            UPDATE orders SET
                refunded_total = ?,
                refunded_goods_net = ?,
                refunded_comm_base = ?,
                refunded_platform_comm = ?,
                refunded_agent_comm = ?,
                refunded_platform_coupon = ?,
                refunded_agent_coupon = ?,
                refunded_tax = ?,
                refunded_delivery = ?,
                refunded_aborted_delivery = ?,
                refunded_rider_clawback = ?,
                refunded_lines_json = ?,
                pending_splits_json = ?
            WHERE order_id = ?
            """,
            (
                fmt_money(new_total_refunded, decimals),
                fmt_money(calc.new_cum_goods_net_rev, decimals),
                fmt_money(calc.new_cum_comm_base_rev, decimals),
                fmt_money(calc.new_cum_plat_comm_rev, decimals),
                fmt_money(calc.new_cum_agent_comm_rev, decimals),
                fmt_money(calc.new_cum_plat_cpn_rev, decimals),
                fmt_money(calc.new_cum_agent_cpn_rev, decimals),
                fmt_money(calc.new_cum_tax_rev, decimals),
                fmt_money(calc.new_cum_delivery_rev, decimals),
                fmt_money(calc.new_cum_aborted_delivery_rev, decimals),
                fmt_money(calc.new_cum_rider_clawback, decimals),
                json.dumps({k: fmt_money(v, decimals) for k, v in calc.new_cum_lines_refunded.items()}, ensure_ascii=False),
                new_pending_json,
                order_id,
            ),
        )

        check_stage_fault("FAIL_MID_REFUND")

        # 写入步骤 3：追加不可变总账分录（含关账期自动路由与承债过户责任归属）
        self.ledger_service.append_ledger_entry(
            conn,
            order_id=order_id,
            entry_type="REFUND",
            period=period,
            country=order["country"],
            currency=currency,
            decimals=decimals,
            store_id=order["store_id"],
            merchant_id=liable_merchant,
            agent_id=liable_agent,
            rider_id=rider_id,
            merchant_delta=calc.merchant_delta,
            platform_delta=calc.platform_delta,
            agent_delta=calc.agent_delta,
            rider_delta=calc.rider_delta,
            tax_delta=calc.tax_delta,
            customer_cash_delta=calc.customer_cash_delta,
            occurred_at=refunded_at_ts,
            occurred_at_raw=refunded_at_raw,
            recorded_at=rec_ts,
            recorded_at_raw=rec_raw,
            explanation=f"Order refund {refund_id} ({reason})",
            tax_breakdown_delta=calc.tax_breakdown_delta,
        )

        # 写入步骤 4：资金池变动
        settled_parties: list[tuple[str | None, Decimal]] = [
            ("PLATFORM", calc.platform_delta),
            ("TAX", calc.tax_delta),
        ]
        pending_parties: list[tuple[str | None, Decimal]] = []

        if merch_to_pending:
            pending_parties.append((liable_merchant, calc.merchant_delta))
        else:
            settled_parties.append((liable_merchant, calc.merchant_delta))

        if agent_to_pending:
            pending_parties.append((liable_agent, calc.agent_delta))
        else:
            settled_parties.append((liable_agent, calc.agent_delta))

        if rider_to_pending:
            pending_parties.append((rider_id, calc.rider_delta))
        else:
            settled_parties.append((rider_id, calc.rider_delta))

        keys: set[tuple[str, str]] = set()
        for eid, amt in pending_parties + settled_parties:
            if eid and amt != ZERO:
                keys.add((eid, currency))
        running = self.ledger_service.load_balance_rows(conn, keys)
        movements: list[PoolMovement] = []

        for eid, amt in pending_parties:
            if eid and amt != ZERO:
                running[(eid, currency)]["pending_balance"] += amt
                movements.append(
                    PoolMovement(eid, currency, "PENDING", amt, "ORDER_REFUND", refund_id, refunded_at_ts, rec_ts)
                )
        for eid, amt in settled_parties:
            if eid and amt != ZERO:
                movements.extend(
                    self.ledger_service.plan_settled_delta(
                        entity_id=eid,
                        currency=currency,
                        amount=amt,
                        ref_type="ORDER_REFUND",
                        ref_id=refund_id,
                        occurred_at=refunded_at_ts,
                        recorded_at=rec_ts,
                        running_balances=running,
                    )
                )
        self.ledger_service.apply_movements_batch(
            conn, movements, preloaded_balances=running, already_updated_in_memory=True
        )

    # -------------------- #18 查询订单历史退款列表 --------------------

    def list_order_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        order_id = (order_id or "").strip()
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None

        with self.db.read_connection() as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None:
                raise NotFoundError(f"Order not found: {order_id}")
            if as_of_ts is not None and order["created_recorded_at"] > as_of_ts:
                raise NotFoundError(f"Order {order_id} not yet recorded as_of {as_of_raw}")

            self.org_service.check_order_access(
                conn,
                store_id=order["store_id"],
                rider_id=order["rider_id_at_occurrence"] or order["rider_id"],
                merchant_id_at_occ=order["merchant_id_at_occurrence"],
                agent_id_at_occ=order["agent_id_at_occurrence"],
                as_of_ts=as_of_ts,
            )

            decimals = (
                int(order["currency_decimals"])
                if order["currency_decimals"] is not None
                else self.rule_service.get_currency_decimals(conn, order["order_currency"])
            )
            if as_of_ts is not None:
                rows = conn.execute(
                    "SELECT * FROM order_refunds WHERE order_id = ? AND recorded_at <= ? ORDER BY id ASC",
                    (order_id, as_of_ts),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM order_refunds WHERE order_id = ? ORDER BY id ASC",
                    (order_id,),
                ).fetchall()

            total = ZERO
            items = []
            for r in rows:
                amt = to_decimal(r["total_refund_to_customer"])
                total += amt
                items.append(
                    {
                        "refund_id": r["refund_id"],
                        "reason": r["reason"],
                        "total_refund_to_customer": fmt_money(amt, decimals),
                        "status": r["status"],
                        "refunded_at": r["refunded_at_raw"],
                    }
                )

            return 200, {
                "ok": True,
                "order_id": order_id,
                "refund_count": len(items),
                "refunded_total": fmt_money(total, decimals),
                "refunds": items,
            }

    # -------------------- #19 已完单追加骑手补贴 --------------------

    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        order_id = (order_id or "").strip()
        adj_id = (payload.get("adjustment_id") or "").strip()
        if not order_id or not adj_id:
            raise ValidationError("order_id and adjustment_id are required")

        extra = to_positive_decimal(payload.get("extra_rider_payout"), "extra_rider_payout")
        p_ratio = to_non_negative_decimal(payload.get("platform_share_ratio", "1"), "platform_share_ratio")
        a_ratio = to_non_negative_decimal(payload.get("agent_share_ratio", "0"), "agent_share_ratio")
        if p_ratio + a_ratio != ONE:
            raise ValidationError(f"platform_share_ratio + agent_share_ratio must equal 1: {p_ratio}+{a_ratio}")

        occ_raw = payload.get("occurred_at") or now_iso()
        occ_ts = canonical_ts(occ_raw, "occurred_at")
        rec_raw = payload.get("recorded_at") or occ_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")
        reason = str(payload.get("reason") or "Delivery subsidy adjustment")

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT adjustment_id, order_id FROM delivery_adjustments WHERE adjustment_id = ?",
                (adj_id,),
            ).fetchone()
            if existing:
                return 200, {"ok": True, "adjustment_id": existing["adjustment_id"], "order_id": existing["order_id"]}

            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None:
                raise NotFoundError(f"Order not found: {order_id}")
            if order["status"] != "COMPLETED":
                raise ConflictError(f"Order {order_id} is not COMPLETED (status={order['status']})")

            currency = order["settlement_currency"] or order["order_currency"]
            decimals = int(order["currency_decimals"]) if order["currency_decimals"] is not None else 2
            rider_id = order["rider_id_at_occurrence"] or order["rider_id"]
            agent_id = order["agent_id_at_occurrence"]
            merchant_id = order["merchant_id_at_occurrence"]

            rider_delta = quantize_money(extra, decimals)
            agent_delta = quantize_money(-(extra * a_ratio), decimals)
            platform_delta = quantize_money(-(rider_delta + agent_delta), decimals)
            z = quantize_money(ZERO, decimals)

            conn.execute(
                """
                INSERT INTO delivery_adjustments(
                    adjustment_id, order_id, extra_rider_payout, platform_share_ratio,
                    agent_share_ratio, reason, currency, occurred_at, occurred_at_raw,
                    recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    adj_id,
                    order_id,
                    fmt_money(rider_delta, decimals),
                    format(p_ratio, "f"),
                    format(a_ratio, "f"),
                    reason,
                    currency,
                    occ_ts,
                    occ_raw,
                    rec_ts,
                    rec_raw,
                ),
            )

            self.ledger_service.append_ledger_entry(
                conn,
                order_id=order_id,
                entry_type="DELIVERY_ADJUSTMENT",
                period=month_period(occ_raw),
                country=order["country"],
                currency=currency,
                decimals=decimals,
                store_id=order["store_id"],
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=rider_id,
                merchant_delta=z,
                platform_delta=platform_delta,
                agent_delta=agent_delta,
                rider_delta=rider_delta,
                tax_delta=z,
                customer_cash_delta=z,
                occurred_at=occ_ts,
                occurred_at_raw=occ_raw,
                recorded_at=rec_ts,
                recorded_at_raw=rec_raw,
                explanation=f"Delivery adjustment {adj_id}: {reason}",
            )

            movements: list[PoolMovement] = []
            if order["funds_stage"] == "PENDING":
                cur_pend = read_order_pending_splits(order)
                cur_pend["rider_net"] = quantize_money(cur_pend["rider_net"] + rider_delta, decimals)
                cur_pend["agent_net"] = quantize_money(cur_pend["agent_net"] + agent_delta, decimals)
                conn.execute(
                    "UPDATE orders SET pending_splits_json = ? WHERE order_id = ?",
                    (json.dumps({k: fmt_money(v, decimals) for k, v in cur_pend.items()}), order_id),
                )
                if rider_id and rider_delta != ZERO:
                    movements.append(
                        PoolMovement(rider_id, currency, "PENDING", rider_delta, "DELIVERY_ADJUSTMENT", adj_id, occ_ts, rec_ts)
                    )
                if agent_id and agent_delta != ZERO:
                    movements.append(
                        PoolMovement(agent_id, currency, "PENDING", agent_delta, "DELIVERY_ADJUSTMENT", adj_id, occ_ts, rec_ts)
                    )
                if platform_delta != ZERO:
                    movements.append(
                        PoolMovement("PLATFORM", currency, "SETTLED", platform_delta, "DELIVERY_ADJUSTMENT", adj_id, occ_ts, rec_ts)
                    )
                self.ledger_service.apply_movements_batch(conn, movements)
            else:
                keys = {("PLATFORM", currency)}
                if rider_id:
                    keys.add((rider_id, currency))
                if agent_id:
                    keys.add((agent_id, currency))
                running = self.ledger_service.load_balance_rows(conn, keys)
                for eid, amt in ((rider_id, rider_delta), (agent_id, agent_delta), ("PLATFORM", platform_delta)):
                    if eid and amt != ZERO:
                        movements.extend(
                            self.ledger_service.plan_settled_delta(
                                entity_id=eid,
                                currency=currency,
                                amount=amt,
                                ref_type="DELIVERY_ADJUSTMENT",
                                ref_id=adj_id,
                                occurred_at=occ_ts,
                                recorded_at=rec_ts,
                                running_balances=running,
                            )
                        )
                self.ledger_service.apply_movements_batch(
                    conn, movements, preloaded_balances=running, already_updated_in_memory=True
                )

        return 200, {"ok": True, "adjustment_id": adj_id, "order_id": order_id}
