# -*- coding: utf-8 -*-
"""售后域服务（#17–#19）：多次部分退款、退款列表与骑手补贴追加。

退款铁律：
  1. 轧差基于"剩余额度"（原单分账分量 − 已退累计），比例法回冲，
     累计退满 100% 时各分量精确归零（比例分母用剩余额，末笔自动取整到剩余值）；
  2. 责任归属由 reason 决定：ABORTED 全链路比例回冲；商家餐损类骑手一分不扣、
     配送窟窿商家背；GOODWILL 全额平台关怀；
  3. 商家扣款路由：本单在途池 -> 可用结算款 -> 穿仓欠款（available 永不为负）。
"""
from __future__ import annotations

import json
from decimal import Decimal

from db import DatabaseManager, check_stage_fault
from errors import bad_request, conflict, not_found
from money import ZERO, dec_str, fmt, parse_dec, q
import ledger

REFUND_REASONS = ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL")
MERCHANT_FAULT_REASONS = ("FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY")


class RefundService:
    def __init__(self, dbm: DatabaseManager, orders) -> None:
        self.dbm = dbm
        self.orders = orders  # OrderService 复用（加载订单 / 事件幂等）

    # ---------------- #17 订单售后部分/全额退款 ----------------
    def apply_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = payload.get("event_id")
        refund_id = payload.get("refund_id")
        reason = payload.get("reason")
        if not event_id or not refund_id:
            raise bad_request("MISSING_FIELD", "event_id and refund_id are required")
        if reason not in REFUND_REASONS:
            raise bad_request("INVALID_REASON", f"reason must be one of {REFUND_REASONS}")
        refunded_at = payload.get("refunded_at")
        recorded_at = payload.get("recorded_at")

        with self.dbm.transaction() as conn:
            dup = self._processed(conn, event_id)
            if dup is not None:
                body = dict(dup)
                body["duplicate"] = True
                return 200, body
            existing = conn.execute(
                "SELECT * FROM refunds WHERE refund_id = ?", (str(refund_id),)
            ).fetchone()
            if existing is not None:
                return 200, {"ok": True, "refund_id": str(refund_id), "order_id": existing["order_id"],
                             "duplicate": True, "status": existing["status"]}

            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None or order["status"] != "COMPLETED":
                self._stage(conn, order_id, payload)
                return 202, {"ok": True, "refund_id": str(refund_id), "order_id": order_id,
                             "duplicate": False, "status": "PENDING_ORDER"}

            result = self._apply(conn, dict(order), payload)
        return 200, result

    # ---------------- #18 查询订单历史退款列表 ----------------
    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        from db import get_actor_id
        as_of = query.get("as_of")
        with self.dbm.transaction(immediate=False) as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None:
                raise not_found("ORDER_NOT_FOUND")
            self.orders._assert_order_visible(conn, order)
            rows = conn.execute(
                "SELECT * FROM refunds WHERE order_id = ? ORDER BY rowid", (order_id,)
            ).fetchall()
            from timeutil import ts
            if as_of:
                rows = [r for r in rows if not (ts(r["recorded_at"] or "") and ts(r["recorded_at"]) > ts(as_of))]
            decimals = order["currency_decimals"] or 2
            total = sum((parse_dec(r["total_to_customer"], "t") for r in rows), ZERO)
            return 200, {
                "ok": True,
                "order_id": order_id,
                "refund_count": len(rows),
                "refunded_total": fmt(total, decimals),
                "refunds": [{
                    "refund_id": r["refund_id"], "reason": r["reason"],
                    "total_refund_to_customer": r["total_to_customer"],
                    "status": r["status"], "refunded_at": r["refunded_at"],
                } for r in rows],
            }

    # ---------------- #19 已完单追加骑手补贴 ----------------
    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        adjustment_id = payload.get("adjustment_id")
        if not adjustment_id:
            raise bad_request("MISSING_FIELD", "missing field: adjustment_id")
        try:
            payout = parse_dec(payload.get("extra_rider_payout", "0"), "extra_rider_payout")
            ratio = parse_dec(payload.get("platform_share_ratio", "1"), "platform_share_ratio")
            if payload.get("agent_share_ratio") is not None:
                agent_ratio = parse_dec(payload["agent_share_ratio"], "agent_share_ratio")
            else:
                agent_ratio = Decimal("1") - ratio
        except (ValueError, ArithmeticError) as e:
            raise bad_request("INVALID_AMOUNT", str(e))
        if payout <= 0:
            raise bad_request("INVALID_AMOUNT", "extra_rider_payout must be > 0")
        if ratio < 0 or agent_ratio < 0 or ratio + agent_ratio != Decimal("1"):
            raise bad_request("INVALID_RATIOS", "share ratios must be in [0,1] and sum to 1")
        occurred_at = payload.get("occurred_at")
        recorded_at = payload.get("recorded_at")

        with self.dbm.transaction() as conn:
            dup = self._processed(conn, str(adjustment_id))
            if dup is not None:
                body = dict(dup)
                body["duplicate"] = True
                return 200, body

            order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order is None:
                raise not_found("ORDER_NOT_FOUND")
            if order["status"] != "COMPLETED":
                raise conflict("ORDER_NOT_COMPLETED", "adjust-delivery requires a COMPLETED order")

            order = dict(order)
            currency = order["settlement_currency"]
            decimals = order["currency_decimals"] or 2
            plat_share = q(payout * ratio, decimals)
            agent_share = payout - plat_share  # 尾差归代理侧闭合
            deltas = {
                "merchant": ZERO, "platform": -plat_share,
                "agent": -agent_share, "rider": payout, "tax": ZERO,
            }
            check_stage_fault("FAIL_MID_ADJUST")

            ledger.append_entry(
                conn, order_id=order_id, entry_type="DELIVERY_ADJUSTMENT",
                period=order["period"], currency=currency,
                merchant_id=order["merchant_id_at"], agent_id=order["agent_id_at"],
                rider_id=order["rider_id"], deltas=deltas, customer_cash=ZERO,
                occurred_at=occurred_at, recorded_at=recorded_at,
                explanation=str(payload.get("reason") or "Delivery compensation adjustment"),
            )
            # 骑手 +payout：在途池未释放则加进行内 delta，否则直接入 settled
            if order["funds_stage"] == "PENDING":
                row = conn.execute(
                    """SELECT seq, delta FROM order_funds
                       WHERE order_id = ? AND entity_id = ? AND state = 'PENDING'""",
                    (order_id, order["rider_id"]),
                ).fetchone()
                if row is not None:
                    conn.execute(
                        "UPDATE order_funds SET delta = ? WHERE seq = ?",
                        (dec_str(parse_dec(row["delta"], "d") + payout), row["seq"]),
                    )
                    ledger.bump_account(conn, order["rider_id"], currency, "pending", payout,
                                        order_id=order_id, ref_kind="DELIVERY_ADJ",
                                        ref_id=str(adjustment_id), recorded_at=recorded_at)
                else:
                    ledger.stage_order_funds(conn, order_id, currency,
                                             {order["rider_id"]: payout}, recorded_at)
            else:
                ledger.credit_settled(conn, order["rider_id"], currency, payout,
                                      order_id=order_id, ref_kind="DELIVERY_ADJ",
                                      ref_id=str(adjustment_id), recorded_at=recorded_at)
            if agent_share > 0:
                ledger.take_from_entity(conn, order["agent_id_at"], currency, agent_share,
                                        order_id=order_id, ref_kind="DELIVERY_ADJ",
                                        ref_id=str(adjustment_id), recorded_at=recorded_at)
            # 骑手总收入基准上调，供后续退款按剩余额封顶
            state = self._load_state(order)
            state["rider_total"] = dec_str(parse_dec(state["rider_total"], "r") + payout)
            self._save_state(conn, order_id, state)

            result = {"ok": True, "adjustment_id": str(adjustment_id), "order_id": order_id}
            self._mark_processed(conn, str(adjustment_id), "DELIVERY_ADJ", order_id, result, recorded_at)
        return 200, result

    # ---------------- 退款计算与应用（事务内） ----------------
    def _apply(self, conn, order: dict, payload: dict) -> dict:
        reason = payload["reason"]
        state = self._load_state(order)
        refunded = state["refunded"]
        lines_refunded = state.setdefault("lines_refunded", {})

        d = order["currency_decimals"] or 2
        G = parse_dec(state["goods_gross"], "goods_gross")
        Z = parse_dec(state["tax"], "tax")
        F = parse_dec(state["delivery_fee"], "delivery_fee")
        R = parse_dec(state["rider_total"], "rider_total")
        Cp = parse_dec(order["plat_commission"] or state["com_plat"], "com_plat")
        Ca = parse_dec(order["agent_commission"] or state["com_agent"], "com_agent")

        G_rem = G - parse_dec(refunded["goods"], "rg")
        Z_rem = Z - parse_dec(refunded["tax"], "rt")
        F_rem = F - parse_dec(refunded["delivery"], "rf")
        R_rem = R - parse_dec(refunded.get("rider", "0"), "rr")
        # plat/agent_commission 列在每次退款后同步扣减，本身就是"剩余已收佣金"单一事实源
        Cp_rem = Cp
        Ca_rem = Ca

        # 请求退额解析：line_refunds 优先，否则 refund_items_amount 按剩余行比例
        try:
            line_req = self._resolve_line_requests(payload, state, lines_refunded, G_rem, d)
            items = sum(line_req.values(), ZERO)
            delivery = parse_dec(payload.get("refund_delivery_amount", "0"), "refund_delivery_amount")
            if payload.get("refund_delivery_amount") is None:
                delivery = ZERO
            if items < 0 or delivery < 0:
                raise ValueError("refund amounts must be >= 0")
        except (ValueError, ArithmeticError) as e:
            raise bad_request("INVALID_AMOUNT", str(e))
        if items > G_rem:
            raise conflict("EXCEEDS_REFUNDABLE", f"items refund {items} exceeds remaining goods {G_rem}")
        if delivery > F_rem:
            raise conflict("EXCEEDS_REFUNDABLE", f"delivery refund {delivery} exceeds remaining {F_rem}")

        I, W = q(items, d), q(delivery, d)
        if I > 0 and G_rem > 0:
            ratio = I / G_rem
        else:
            ratio = ZERO

        tax_rev = ZERO if reason == "GOODWILL" else self._tax_reversal(payload, Z_rem, ratio, d)
        cp_rev = q(Cp_rem * ratio, d) if reason != "GOODWILL" else ZERO
        ca_rev = q(Ca_rem * ratio, d) if reason != "GOODWILL" else ZERO
        cp_rev = min(cp_rev, Cp_rem)
        ca_rev = min(ca_rev, Ca_rem)

        if reason == "ORDER_ABORTED":
            rider_rev = q(R_rem * (W / F_rem), d) if F_rem > 0 and R_rem > 0 else ZERO
            rider_rev = min(rider_rev, R_rem)
            merchant_delta = -(I - tax_rev - cp_rev - ca_rev)
            platform_delta = -cp_rev - (W - rider_rev)
            agent_delta = -ca_rev
            rider_delta = -rider_rev
            gmv_cut = I - tax_rev
        elif reason in MERCHANT_FAULT_REASONS:
            merchant_delta = -(I - tax_rev - cp_rev - ca_rev) - W
            platform_delta = -cp_rev
            agent_delta = -ca_rev
            rider_delta = ZERO
            gmv_cut = I - tax_rev
        else:  # GOODWILL
            merchant_delta = ZERO
            platform_delta = -(I + W)
            agent_delta = ZERO
            rider_delta = ZERO
            gmv_cut = ZERO

        check_stage_fault("FAIL_MID_REFUND")
        currency = order["settlement_currency"]
        # ASSUME 过户生效后的退款责任重定向（CLEAN_CUTOFF 维持原归属）
        from orderservice import liable_parties_for_store
        liable_m, liable_a = liable_parties_for_store(conn, self.orders.org, order["store_id"],
                                                      payload.get("refunded_at"))
        merchant_charge = liable_m or order["merchant_id_at"]
        agent_charge = liable_a or order["agent_id_at"]
        total_customer = I + W
        deltas = {
            "merchant": q(merchant_delta, d), "platform": q(platform_delta, d),
            "agent": q(agent_delta, d), "rider": q(rider_delta, d), "tax": q(-tax_rev, d),
        }
        ledger.append_entry(
            conn, order_id=order["order_id"], entry_type="REFUND",
            period=order["period"], currency=currency,
            merchant_id=merchant_charge, agent_id=agent_charge,
            rider_id=order["rider_id"], deltas=deltas, customer_cash=-total_customer,
            occurred_at=payload.get("refunded_at"), recorded_at=payload.get("recorded_at"),
            explanation=f"After-sale refund ({reason})",
        )
        if deltas["merchant"] < 0:
            ledger.take_from_entity(conn, merchant_charge, currency, -deltas["merchant"],
                                    order_id=order["order_id"], ref_kind="REFUND",
                                    ref_id=str(payload["refund_id"]), recorded_at=payload.get("recorded_at"))
        elif deltas["merchant"] > 0:
            ledger.credit_settled(conn, merchant_charge, currency, deltas["merchant"],
                                  order_id=order["order_id"], ref_kind="REFUND",
                                  ref_id=str(payload["refund_id"]), recorded_at=payload.get("recorded_at"))
        if deltas["agent"] < 0:
            ledger.take_from_entity(conn, agent_charge, currency, -deltas["agent"],
                                    order_id=order["order_id"], ref_kind="REFUND",
                                    ref_id=str(payload["refund_id"]), recorded_at=payload.get("recorded_at"))
        if deltas["rider"] < 0:
            ledger.take_from_entity(conn, order["rider_id"], currency, -deltas["rider"],
                                    order_id=order["order_id"], ref_kind="REFUND",
                                    ref_id=str(payload["refund_id"]), recorded_at=payload.get("recorded_at"))

        # 状态累计回写（剩余额基准，保证累计退满即精确归零）
        refunded["goods"] = dec_str(parse_dec(refunded["goods"], "rg") + I)
        refunded["tax"] = dec_str(parse_dec(refunded["tax"], "rt") + tax_rev)
        refunded["delivery"] = dec_str(parse_dec(refunded["delivery"], "rf") + W)
        refunded["com_plat"] = dec_str(parse_dec(refunded["com_plat"], "rcp") + cp_rev)
        refunded["com_agent"] = dec_str(parse_dec(refunded["com_agent"], "rca") + ca_rev)
        refunded["customer"] = dec_str(parse_dec(refunded["customer"], "rc") + total_customer)
        refunded["rider"] = dec_str(parse_dec(refunded.get("rider", "0"), "rr") - deltas["rider"])
        refunded["gmv"] = dec_str(parse_dec(refunded["gmv"], "rgm") + gmv_cut)
        for lid, amt in line_req.items():
            lines_refunded[lid] = dec_str(parse_dec(lines_refunded.get(lid, "0"), "l") + amt)
        self._save_state(conn, order["order_id"], state)
        conn.execute(
            "UPDATE orders SET effective_gmv = ?, plat_commission = ?, agent_commission = ? WHERE order_id = ?",
            (dec_str(max(parse_dec(order["effective_gmv"] or state["net_goods"], "g") - gmv_cut, ZERO)),
             dec_str(Cp - cp_rev), dec_str(Ca - ca_rev), order["order_id"]),
        )
        conn.execute(
            """INSERT INTO refunds(refund_id, event_id, order_id, reason, items_amount,
               delivery_amount, tax_amount, total_to_customer, deltas_json, status,
               refunded_at, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?)""",
            (str(payload["refund_id"]), payload.get("event_id"), order["order_id"], reason,
             dec_str(I), dec_str(W), dec_str(tax_rev), dec_str(total_customer),
             json.dumps({k: dec_str(v) for k, v in deltas.items()}, ensure_ascii=False),
             payload.get("refunded_at"), payload.get("recorded_at")),
        )
        result = {"ok": True, "refund_id": str(payload["refund_id"]), "order_id": order["order_id"],
                  "duplicate": False, "status": "APPLIED"}
        self._mark_processed(conn, payload["event_id"], "REFUND", order["order_id"], result,
                             payload.get("recorded_at"))
        return result

    @staticmethod
    def _tax_reversal(payload, Z_rem, ratio, d) -> Decimal:
        raw = payload.get("refund_tax_amount")
        if raw is not None:
            tax = q(parse_dec(raw, "refund_tax_amount"), d)
            if tax < 0 or tax > Z_rem:
                raise conflict("EXCEEDS_REFUNDABLE", f"tax refund {tax} exceeds remaining {Z_rem}")
            return tax
        return q(Z_rem * ratio, d)

    @staticmethod
    def _resolve_line_requests(payload, state, lines_refunded, G_rem, d) -> dict[str, Decimal]:
        lines_eff = state.get("lines_eff") or {}
        line_reqs = payload.get("line_refunds") or []
        if line_reqs:
            req: dict[str, Decimal] = {}
            for lr in line_reqs:
                lid = str(lr.get("line_id"))
                if lid not in lines_eff:
                    raise ValueError(f"unknown line_id {lid}")
                amt = q(parse_dec(lr.get("refund_amount", "0"), "refund_amount"), d)
                if amt < 0:
                    raise ValueError("line refund must be >= 0")
                already = parse_dec(lines_refunded.get(lid, "0"), "l")
                eff = parse_dec(lines_eff[lid], "e")
                if amt > eff - already:
                    raise ValueError(f"line {lid} refund exceeds remaining")
                req[lid] = req.get(lid, ZERO) + amt
            return req
        raw = payload.get("refund_items_amount")
        if raw is None:
            return {}
        total = q(parse_dec(raw, "refund_items_amount"), d)
        if total < 0:
            raise ValueError("refund_items_amount must be >= 0")
        if total > G_rem:
            raise ValueError("items refund exceeds remaining goods")
        eligible = []
        for lid, eff_s in lines_eff.items():
            eff = parse_dec(eff_s, "e")
            already = parse_dec(lines_refunded.get(lid, "0"), "l")
            if eff - already > 0:
                eligible.append((lid, eff - already))
        base = sum((x for _, x in eligible), ZERO)
        out: dict[str, Decimal] = {}
        alloc = ZERO
        for i, (lid, rem) in enumerate(eligible):
            if i == len(eligible) - 1:
                share = total - alloc
            else:
                share = q(total * rem / base, d)
                alloc += share
            if share > 0:
                out[lid] = share
        return out

    # ---------------- 状态装载 ----------------
    @staticmethod
    def _load_state(order: dict) -> dict:
        raw = order.get("refund_state_json")
        if raw:
            state = json.loads(raw)
        else:
            # R1 老订单无退款状态：按已存分账与行明细精确反推基准（R1 无券/无协议，分量可完全还原）
            splits = json.loads(order.get("splits_json") or "{}")
            delivery = json.loads(order.get("delivery_json") or "{}")
            lines = json.loads(order.get("lines_json") or "[]")
            fee = parse_dec(delivery.get("customer_delivery_fee", "0"), "fee")
            rider_net = parse_dec(splits.get("rider_net", "0"), "rider")
            platform_net = parse_dec(splits.get("platform_net", "0"), "platform")
            agent_net = parse_dec(splits.get("agent_net", "0"), "agent")
            tax = parse_dec(splits.get("tax_amount", "0"), "tax")
            lines_eff = {}
            goods_gross = ZERO
            for line in lines:
                lid = str(line.get("line_id"))
                gross = q(parse_dec(line.get("unit_price", "0"), "unit_price")
                          * int(line.get("qty", 1) or 1), 2)
                lines_eff[lid] = dec_str(gross)
                goods_gross += gross
            state = {
                "goods_gross": dec_str(goods_gross),
                "net_goods": dec_str(goods_gross - tax),
                "tax": dec_str(tax),
                "delivery_fee": dec_str(fee),
                "rider_total": dec_str(rider_net),
                # R1 结算形态：platform_net = 佣金 + 配送费 - 骑手收入 => 佣金 = platform_net - fee + rider
                "com_plat": order.get("plat_commission") or dec_str(platform_net - fee + rider_net),
                "com_agent": order.get("agent_commission") or dec_str(agent_net),
                "lines_eff": lines_eff, "lines_refunded": {},
                "refunded": {"goods": "0", "tax": "0", "delivery": "0", "com_plat": "0",
                             "com_agent": "0", "customer": "0", "rider": "0", "gmv": "0"},
            }
        state.setdefault("lines_refunded", {})
        state["refunded"].setdefault("rider", "0")
        return state

    @staticmethod
    def _save_state(conn, order_id: str, state: dict) -> None:
        conn.execute(
            "UPDATE orders SET refund_state_json = ? WHERE order_id = ?",
            (json.dumps(state, ensure_ascii=False), order_id),
        )

    @staticmethod
    def _stage(conn, order_id: str, payload: dict) -> None:
        conn.execute(
            """INSERT INTO staged_events(order_id, kind, payload_json, received_at)
               VALUES (?, 'REFUND', ?, ?)""",
            (order_id, json.dumps(payload, ensure_ascii=False), payload.get("recorded_at")),
        )

    @staticmethod
    def _processed(conn, event_id: str) -> dict | None:
        row = conn.execute(
            "SELECT result_json FROM processed_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        return json.loads(row["result_json"]) if row else None

    @staticmethod
    def _mark_processed(conn, event_id, kind, order_id, result, recorded_at) -> None:
        conn.execute(
            """INSERT OR REPLACE INTO processed_events(event_id, kind, order_id, result_json, recorded_at)
               VALUES (?, ?, ?, ?, ?)""",
            (event_id, kind, order_id, json.dumps(result, ensure_ascii=False), recorded_at),
        )
