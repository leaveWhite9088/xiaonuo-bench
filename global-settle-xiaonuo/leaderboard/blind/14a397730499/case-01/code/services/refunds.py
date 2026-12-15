# -*- coding: utf-8 -*-
"""售后退款服务（#17、#18）：已完单订单的一次或多次部分 / 全额退款。

- 退款到达时订单尚未创建或尚未完单：只暂存（202 PENDING_ORDER），完单落账后由订单服务回调 drain_pending 依序回冲；
- 冲回金额全部由 domain/refunds.py 按累计口径算出（退满 100% 精确归零）；
- 资金池路由：原结算仍在担保池里就直接冲减 pending；已释放则即时生效——收款方入账（先还欠款），
  付款方从可用余额扣、不足部分自动转入欠款池。
- 每笔退款是一条 REFUND 总账分录；退款同步冲减商家当月的有效计佣基数，供月度阶梯清算重算。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core.errors import ApiError, conflict
from core.hashing import canonical_json, content_hash
from db import fault_checkpoint
from domain.order import STATUS_CANCELLED, STATUS_COMPLETED
from domain.pricing import GoodsBreakdown
from domain.refunds import (
    REASON_GOODWILL, STATUS_APPLIED, STATUS_PENDING_ORDER, STATUS_REJECTED, RefundBasis, RefundRequest, RefundState,
    plan_refund, parse_refund_payload,
)
from services.ledger import ENTRY_REFUND, POST_DIRECT, POST_PENDING, STAGE_PENDING, EntryDraft, LedgerService
from services.order_repo import load_entry, load_order, load_settlement
from services.pricing import PricingService
from services.transfers import TransferService


def _number(value: Decimal) -> str:
    """金额的规范写法（去掉无意义的尾零），让 "20.00" 与 "20.0" 的指纹一致。"""
    return format(value.normalize(), "f")


def refund_fingerprint(request: RefundRequest) -> str:
    """退款单的业务内容指纹：只看原因、各项金额与业务时间。

    不对原始报文取指纹——换渠道重推时多带一个无关字段不应该被误判成“内容不同”。
    """
    return content_hash({
        "reason": request.reason,
        "line_refunds": [[line_id, _number(amount)] for line_id, amount in request.line_refunds],
        "refund_items_amount": None if request.refund_items_amount is None else _number(request.refund_items_amount),
        "refund_delivery_amount": _number(request.refund_delivery_amount),
        "refund_tax_amount": None if request.refund_tax_amount is None else _number(request.refund_tax_amount),
        "total_refund_to_customer": _number(request.total_refund_to_customer),
        "fx_rate": None if request.fx_rate is None else _number(request.fx_rate),
        "refunded_at": tu.key(request.refunded_at),
    })


class RefundService:
    def __init__(self, pricing: PricingService, ledger: LedgerService, transfers: TransferService) -> None:
        self.pricing = pricing
        self.ledger = ledger
        self.transfers = transfers

    # -------------------- #17 订单售后部分/全额退款 --------------------
    def ingest(self, conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
        request = parse_refund_payload(payload)
        chash = refund_fingerprint(request)
        existing = conn.execute("SELECT * FROM refunds WHERE order_id=? AND refund_id=?", (order_id, request.refund_id)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("REFUND_CONFLICT", f"退款单 {request.refund_id} 已存在且内容不同")
            if existing["status"] == STATUS_REJECTED:
                raise conflict("REFUND_REJECTED", f"退款单 {request.refund_id} 因超退被拒绝")
            status = 200 if existing["status"] == STATUS_APPLIED else 202
            return status, self._response(order_id, request.refund_id, existing["status"], duplicate=True)
        clash = conn.execute("SELECT refund_id FROM refunds WHERE order_id=? AND event_id=?", (order_id, request.event_id)).fetchone()
        if clash is not None:
            raise conflict("REFUND_CONFLICT", f"event_id {request.event_id} 已被退款单 {clash['refund_id']} 占用")

        order = load_order(conn, order_id)
        if order is not None and request.fx_rate is None:
            # 未单独指定汇率：沿用原单锁定的结算汇率，避免汇兑损益错配（指纹在此之前已按原始请求算好）
            request = replace(request, fx_rate=Decimal(order["fx_rate"]))
        if order is not None and order["status"] == STATUS_CANCELLED:
            raise ApiError(409, "REFUND_NOT_ALLOWED", f"订单 {order_id} 已取消，不能再发起售后退款")
        conn.execute(
            "INSERT INTO refunds(order_id, event_id, refund_id, reason, status, line_refunds, refund_items_amount,"
            " refund_delivery_amount, refund_tax_amount, total_refund_to_customer, fx_rate, refunded_at, recorded_at,"
            " content_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                order_id, request.event_id, request.refund_id, request.reason, STATUS_PENDING_ORDER,
                canonical_json([{"line_id": line_id, "refund_amount": str(amount)} for line_id, amount in request.line_refunds]),
                None if request.refund_items_amount is None else str(request.refund_items_amount),
                str(request.refund_delivery_amount), None if request.refund_tax_amount is None else str(request.refund_tax_amount),
                str(request.total_refund_to_customer), "" if request.fx_rate is None else str(request.fx_rate),
                tu.key(request.refunded_at),
                tu.key(request.recorded_at), chash,
            ),
        )
        if order is None or order["status"] != STATUS_COMPLETED:
            # 乱序：订单还没建、或建了但尚未完单——先暂存，完单落账后自动依序回冲
            fault_checkpoint("REFUND_STAGED")
            return 202, self._response(order_id, request.refund_id, STATUS_PENDING_ORDER)
        fault_checkpoint("REFUND_RECORDED")
        row = conn.execute("SELECT * FROM refunds WHERE order_id=? AND refund_id=?", (order_id, request.refund_id)).fetchone()
        self.apply(conn, order, row, request)
        return 200, self._response(order_id, request.refund_id, STATUS_APPLIED)

    # -------------------- #18 查询订单历史退款列表 --------------------
    def listing(self, conn: sqlite3.Connection, order_id: str, as_of=None) -> dict:
        sql = "SELECT refund_id, reason, total_refund_to_customer, status, refunded_at FROM refunds WHERE order_id=?"
        args: list[str] = [order_id]
        if as_of is not None:
            sql += " AND recorded_at<=?"
            args.append(tu.key(as_of))
        items = []
        refunded_total = Decimal(0)
        decimals = self.pricing_rules_decimals(conn, order_id)
        for row in conn.execute(sql + " ORDER BY seq", args):
            items.append({
                "refund_id": row["refund_id"], "reason": row["reason"],
                "total_refund_to_customer": row["total_refund_to_customer"], "status": row["status"],
                "refunded_at": tu.fmt_key(row["refunded_at"]),
            })
            if row["status"] == STATUS_APPLIED:
                refunded_total += Decimal(row["total_refund_to_customer"])
        return {
            "ok": True, "order_id": order_id, "as_of": None if as_of is None else tu.fmt(as_of),
            "refund_count": len(items), "refunded_total": m.fmt_money(refunded_total, decimals), "refunds": items,
        }

    # -------------------- 完单后汇合暂存退款 --------------------
    def drain_pending(self, conn: sqlite3.Connection, order_id: str) -> list[str]:
        """完单落账后依序回冲此前暂存的退款；超退等无法执行的退款标记为 REJECTED，不影响订单完单。"""
        applied = []
        order = load_order(conn, order_id)
        for row in conn.execute(
            "SELECT * FROM refunds WHERE order_id=? AND status=? ORDER BY seq", (order_id, STATUS_PENDING_ORDER)
        ).fetchall():
            request = self._request_of(row, order)
            try:
                self.apply(conn, order, row, request)
            except ApiError as exc:
                conn.execute(
                    "UPDATE refunds SET status=?, detail=? WHERE seq=?",
                    (STATUS_REJECTED, canonical_json({"rejected_reason": exc.detail or exc.code}), row["seq"]),
                )
                continue
            applied.append(row["refund_id"])
        return applied

    def apply(self, conn: sqlite3.Connection, order: sqlite3.Row, row: sqlite3.Row, request: RefundRequest) -> dict:
        """执行一笔退款：算冲回 → 写 REFUND 分录并路由资金池 → 推进累计状态 → 冲减月度计佣基数。"""
        settlement = load_settlement(conn, order["order_id"])
        if settlement is None:
            raise ApiError(409, "REFUND_NOT_ALLOWED", "订单尚未完单结算，无法退款")
        if request.fx_rate is None:                         # 建单前就暂存的退款：此刻才能拿到原单汇率
            request = replace(request, fx_rate=Decimal(order["fx_rate"]))
        # 责任方：承债过户生效后，历史老订单的售后退款由新商家（及其上级代理）承担
        merchant_id, agent_id = self.transfers.liable_party(conn, order, request.refunded_at)
        basis, decimals = self.basis(conn, order, settlement)
        state_key = order["order_id"]
        state_row = conn.execute("SELECT state FROM order_refund_state WHERE order_id=?", (state_key,)).fetchone()
        state = RefundState.from_json(json.loads(state_row["state"]) if state_row is not None else None)
        plan = plan_refund(basis, state, request)

        settlement_entry = load_entry(conn, settlement["entry_id"])
        in_pending = settlement_entry is not None and settlement_entry["funds_stage"] == STAGE_PENDING
        # 原结算还在担保池：退款直接冲减 pending，并与原结算同一天到期、同一次释放
        due_at = tu.unkey(settlement_entry["due_at"]) if in_pending and settlement_entry["due_at"] else None
        entry_id = self.ledger.post(conn, EntryDraft(
            order_id=order["order_id"], entry_type=ENTRY_REFUND, period=tu.period(request.refunded_at),
            country=order["country"], currency=order["currency"], merchant_id=merchant_id,
            agent_id=agent_id, rider_id=order["rider_id"], split=plan.splits, decimals=decimals,
            occurred_at=request.refunded_at, recorded_at=request.recorded_at,
            explanation=f"Refund {request.refund_id} ({request.reason})", due_at=due_at,
            store_id=order["store_id"], ref=(ENTRY_REFUND, request.refund_id),
        ), mode=POST_PENDING if in_pending else POST_DIRECT)
        detail = {
            "entry_id": entry_id, "posted_to": "PENDING" if in_pending else "DIRECT",
            "line_amounts": {line_id: str(amount) for line_id, amount in plan.line_amounts.items()},
            "items": str(plan.items), "delivery": str(plan.delivery), "total": str(plan.total),
            "reversal": {name: str(value) for name, value in plan.reversal.__dict__.items()},
            "splits": plan.splits.to_json(decimals),
        }
        conn.execute(
            "UPDATE refunds SET status=?, entry_id=?, detail=? WHERE order_id=? AND refund_id=?",
            (STATUS_APPLIED, entry_id, canonical_json(detail), order["order_id"], request.refund_id),
        )
        conn.execute(
            "INSERT INTO order_refund_state(order_id, state) VALUES (?, ?)"
            " ON CONFLICT(order_id) DO UPDATE SET state=excluded.state",
            (state_key, canonical_json(plan.state.to_json())),
        )
        if settlement["period"]:
            self.ledger.add_gmv(conn, order["merchant_id"], settlement["period"], -plan.reversal.base)
        return detail

    # -------------------- 读侧共享：退款后的剩余税额 --------------------
    def remaining_tax_by_category(self, conn, order: sqlite3.Row, settlement: sqlite3.Row,
                                  as_of_key: str | None = None) -> dict[str, Decimal]:
        """订单截至 as_of 按品类的剩余税额（订单拆解与发票预览共用，保证两处口径一致）。

        第 2 轮的结算留痕带逐行拆分；第 1 轮的老结算单没有，但可以从订单报文按同一套算法重建
        （老单无券，重建结果与当时结算完全一致）。两种情况都按各行实际被回冲的金额比例扣减。
        """
        detail = json.loads(settlement["detail"])
        reversed_by_line: dict[str, Decimal] = {}
        sql = "SELECT reason, detail FROM refunds WHERE order_id=? AND status=?"
        args: list[str] = [order["order_id"], STATUS_APPLIED]
        if as_of_key is not None:
            sql += " AND recorded_at<=?"
            args.append(as_of_key)
        for row in conn.execute(sql, args):
            data = json.loads(row["detail"]) if row["detail"] else {}
            if row["reason"] != REASON_GOODWILL:                      # 关怀赔付不回冲税
                for line_id, amount in data.get("line_amounts", {}).items():
                    reversed_by_line[line_id] = reversed_by_line.get(line_id, Decimal(0)) + Decimal(amount)

        lines = GoodsBreakdown.from_json(detail["goods"]).lines if "goods" in detail else self.basis(conn, order, settlement)[0].goods.lines
        decimals = self.pricing.for_order(conn, order).decimals
        out: dict[str, Decimal] = {}
        for line in lines:
            ratio = reversed_by_line.get(line.line_id, Decimal(0)) / line.paid if line.paid > 0 else Decimal(0)
            key = line.category or "UNSPECIFIED"
            out[key] = out.get(key, Decimal(0)) + line.tax - m.quantize(line.tax * ratio, decimals)
        return out

    # -------------------- 内部 --------------------
    def pricing_rules_decimals(self, conn, order_id: str) -> int:
        """退款金额的输出小数位：取订单结算币种在规则里的小数位（查不到订单时按 2 位）。"""
        row = conn.execute(
            "SELECT r.currency_decimals FROM orders o JOIN rules r ON r.seq = o.rule_seq WHERE o.order_id=?",
            (order_id,),
        ).fetchone()
        return int(row[0]) if row is not None else 2

    def basis(self, conn, order: sqlite3.Row, settlement: sqlite3.Row) -> tuple[RefundBasis, int]:
        """完单结算留在账上的原始金额。第 1 轮的老结算单没有逐行拆分，按同一套算法从订单重建（老单无券）。"""
        detail = json.loads(settlement["detail"])
        if "goods" in detail:
            goods = GoodsBreakdown.from_json(detail["goods"])
            decimals = self.pricing.for_order(conn, order).decimals
        else:
            pricing = self.pricing.for_order(conn, order)
            goods, decimals = pricing.goods, pricing.decimals
        return RefundBasis(
            goods=goods,
            customer_delivery_fee=Decimal(detail["customer_delivery_fee"]),
            rider_total=Decimal(detail["rider"]["total"]),
            customer_paid=Decimal(detail["splits"]["customer_paid"]),
            platform_commission=Decimal(settlement["platform_commission"]),
            agent_commission=Decimal(settlement["agent_commission"]),
            decimals=decimals,
        ), decimals

    @staticmethod
    def _request_of(row: sqlite3.Row, order: sqlite3.Row) -> RefundRequest:
        fx_rate = Decimal(row["fx_rate"]) if row["fx_rate"] else Decimal(order["fx_rate"])
        return RefundRequest(
            event_id=row["event_id"], refund_id=row["refund_id"], reason=row["reason"],
            line_refunds=tuple((item["line_id"], Decimal(item["refund_amount"])) for item in json.loads(row["line_refunds"])),
            refund_items_amount=None if row["refund_items_amount"] is None else Decimal(row["refund_items_amount"]),
            refund_delivery_amount=Decimal(row["refund_delivery_amount"]),
            refund_tax_amount=None if row["refund_tax_amount"] is None else Decimal(row["refund_tax_amount"]),
            total_refund_to_customer=Decimal(row["total_refund_to_customer"]), fx_rate=fx_rate,
            refunded_at=tu.unkey(row["refunded_at"]), recorded_at=tu.unkey(row["recorded_at"]),
        )

    @staticmethod
    def _response(order_id: str, refund_id: str, status: str, *, duplicate: bool = False) -> dict:
        return {"ok": True, "refund_id": refund_id, "order_id": order_id, "duplicate": duplicate, "status": status}
