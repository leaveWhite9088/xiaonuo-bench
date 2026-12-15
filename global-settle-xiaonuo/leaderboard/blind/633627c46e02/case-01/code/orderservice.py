# -*- coding: utf-8 -*-
"""订单域服务：两阶段生命周期（create -> complete/cancel）。

工程不变量：
  1. 幂等：processed_events 以 event_id 全局去重，重复推送回放原结果（duplicate=true）；
  2. 乱序容错：complete/cancel 早于 create 到达时暂存 staged_events，create 落库后按到达序自动汇合结算；
  3. 原子性：结算 = 订单状态机迁移 + 总账分录 + 在途款入池，同一 IMMEDIATE 事务内完成，
     任一步异常（含故障注入）整体回滚。
"""
from __future__ import annotations

import json
from decimal import Decimal

from db import DatabaseManager, check_stage_fault
from errors import bad_request, conflict, not_found
from money import ZERO, dec_str, parse_dec, q
from orgservice import OrgService
from ruleservice import RuleService
from timeutil import month_of
import calc
import ledger

CANCEL_STAGES = ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP")
FAULT_PARTIES = ("CUSTOMER", "MERCHANT", "PLATFORM")


def liable_parties_for_store(conn, org, store_id: str, at: str | None) -> tuple[str | None, str | None]:
    """过户责任寻址：ASSUME_LIABILITIES 过户生效后（事件时间 >= effective_from）针对该门店
    历史老订单新发生的售后退款与争议罚责，商家与代理责任改由新商家及其上级代理承担；
    CLEAN_CUTOFF 或未过户则维持原发生时归属。"""
    from timeutil import ts as _ts
    rows = conn.execute(
        "SELECT * FROM store_transfers WHERE store_id = ? ORDER BY effective_from", (store_id,)
    ).fetchall()
    at_dt = _ts(at or "")
    best = None
    for tr in rows:
        if tr["transfer_mode"] != "ASSUME_LIABILITIES":
            continue
        eff = _ts(tr["effective_from"] or "")
        if eff and at_dt and at_dt >= eff:
            if best is None or (tr["effective_from"] or "") >= (best["effective_from"] or ""):
                best = tr
    if best is not None:
        new_merchant = best["new_merchant_id"]
        chain = org.ancestor_chain(conn, new_merchant)
        for nid in chain[1:]:
            state = org.node_state(conn, nid)
            if state and state["node_type"] == "AGENT":
                return new_merchant, nid
        return new_merchant, None
    return None, None


def _s(payload: dict, key: str, *, required: bool = True, default=None):
    v = payload.get(key, default)
    if v is None:
        if required:
            raise bad_request("MISSING_FIELD", f"missing field: {key}")
        return None
    return str(v)


class OrderService:
    def __init__(self, dbm: DatabaseManager, org: OrgService, rules: RuleService) -> None:
        self.dbm = dbm
        self.org = org
        self.rules = rules

    # ---------------- #07 创建订单 ----------------
    def create_order(self, payload: dict) -> tuple[int, dict]:
        event_id = _s(payload, "event_id")
        order_id = _s(payload, "order_id")
        country = _s(payload, "country")
        store_id = _s(payload, "store_id")
        ordered_at = _s(payload, "ordered_at")
        recorded_at = _s(payload, "recorded_at", required=False)

        lines = payload.get("lines")
        delivery = payload.get("delivery_pricing") or {}
        if not isinstance(lines, list) or not lines:
            raise bad_request("INVALID_LINES", "lines must be a non-empty array")
        if not isinstance(delivery, dict):
            raise bad_request("INVALID_DELIVERY", "delivery_pricing must be an object")

        try:
            for line in lines:
                parse_dec(line.get("unit_price", "0"), "unit_price")
            for field in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge",
                          "weather_surcharge", "night_surcharge"):
                if parse_dec(delivery.get(field, "0"), field) < 0:
                    raise ValueError(f"{field} must be >= 0")
            customer_paid = parse_dec(payload.get("customer_paid", "0"), "customer_paid")
            if customer_paid < 0:
                raise ValueError("customer_paid must be >= 0")
            if payload.get("tax_charged") is not None:
                if parse_dec(payload["tax_charged"], "tax_charged") < 0:
                    raise ValueError("tax_charged must be >= 0")
            calc.line_gross_by_category(lines, 2)  # qty 合法性校验
        except (ValueError, ArithmeticError) as e:
            raise bad_request("INVALID_AMOUNT", str(e))

        with self.dbm.transaction() as conn:
            dup = self._processed(conn, event_id)
            if dup is not None:
                body = dict(dup)
                body["duplicate"] = True
                self._refresh_status(conn, body)
                return 200, body

            existing = self._load_order(conn, order_id)
            if existing is not None:
                # 多渠道重复推送同一单：不报错、不重复建单
                return 200, {
                    "ok": True, "order_id": order_id, "duplicate": True,
                    "status": existing["status"],
                }

            store_state = self.org.node_state(conn, store_id)
            if store_state is None or store_state["node_type"] != "STORE":
                raise not_found("STORE_NOT_FOUND")
            status = self.org.store_status_at(conn, store_id, ordered_at)
            if status in ("PAUSED", "CLOSED"):
                raise conflict("STORE_NOT_ACCEPTING", f"store {store_id} is {status}")

            rule = self.rules.find_active(conn, country, at=ordered_at)
            if rule is None:
                raise conflict("NO_ACTIVE_RULE", f"no active rule for country {country} at {ordered_at}")

            # 跨境订单锁汇：未显式传 fx_rate 时取不晚于下单日期的最新生效中间牌价
            # （正向币对缺失时回退反向币担负倒数，双方报价任一存在即可锁汇）
            fx_rate = payload.get("fx_rate")
            order_currency = payload.get("order_currency") or rule["settlement_currency"]
            if fx_rate is None and order_currency != rule["settlement_currency"]:
                from treasuryservice import TreasuryService
                date = (ordered_at or "")[:10] or None
                rate_row = TreasuryService.find_rate(
                    conn, str(order_currency), rule["settlement_currency"], date)
                if rate_row is not None:
                    fx_rate = rate_row["rate"]
                else:
                    inverse = TreasuryService.find_rate(
                        conn, rule["settlement_currency"], str(order_currency), date)
                    if inverse is not None:
                        fx_rate = str((Decimal("1") / parse_dec(inverse["rate"], "rate")).quantize(
                            Decimal("0.000001")))
                    else:
                        raise conflict("FX_RATE_MISSING",
                                       f"no fx rate {order_currency}<->{rule['settlement_currency']} "
                                       f"on/before {date}")

            # 联合券解析与预算预占（检查+占用在同一 IMMEDIATE 事务，并发下绝不扣穿）
            from coupon import CouponBook
            book = CouponBook(conn, rule["currency_decimals"])
            book.resolve(payload.get("coupons") or [], lines, ordered_at,
                         payload.get("order_currency") or rule["settlement_currency"])
            line_borne = {k: dec_str(v) for k, v in book.total_borne.items()}

            conn.execute(
                """INSERT INTO orders
                   (order_id, event_id, channel, country, store_id, rider_id, order_currency,
                    fx_rate, customer_paid, tax_charged, lines_json, delivery_json, coupons_json,
                    ordered_at, recorded_at, status, rule_id_used)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', ?)""",
                (order_id, event_id, payload.get("channel"), country, store_id,
                 payload.get("rider_id"), order_currency, fx_rate,
                 dec_str(customer_paid),
                 dec_str(parse_dec(payload["tax_charged"], "tax_charged")) if payload.get("tax_charged") is not None else None,
                 json.dumps(lines, ensure_ascii=False), json.dumps(delivery, ensure_ascii=False),
                 json.dumps(payload.get("coupons") or [], ensure_ascii=False),
                 ordered_at, recorded_at, rule["rule_id"]),
            )
            if book.reservations:
                conn.execute(
                    "UPDATE orders SET campaign_refs_json = ?, line_borne_json = ? WHERE order_id = ?",
                    (json.dumps(book.reservations, ensure_ascii=False),
                     json.dumps(line_borne, ensure_ascii=False), order_id),
                )
            result = {"ok": True, "order_id": order_id, "duplicate": False, "status": "CREATED"}
            self._mark_processed(conn, event_id, "ORDER_CREATE", order_id, result, recorded_at)

            # 乱序汇合：处理先于 create 暂存的 complete/cancel（REFUND 暂存须等完单落账）
            final_status = "CREATED"
            for row in conn.execute(
                "SELECT * FROM staged_events WHERE order_id = ? AND kind IN ('COMPLETE','CANCEL') ORDER BY seq",
                (order_id,),
            ).fetchall():
                staged = json.loads(row["payload_json"])
                if row["kind"] == "COMPLETE":
                    staged_result = self._apply_complete(conn, self._load_order(conn, order_id), staged)
                else:
                    staged_result = self._apply_cancel(conn, self._load_order(conn, order_id), staged)
                final_status = staged_result.get("status", final_status)
                staged_event_id = staged.get("event_id")
                if staged_event_id:
                    self._mark_processed(conn, staged_event_id, row["kind"], order_id,
                                         staged_result, staged.get("recorded_at"))
                conn.execute("DELETE FROM staged_events WHERE seq = ?", (row["seq"],))
            result["status"] = final_status

        return 200, result

    # ---------------- #08 完单履约结算 ----------------
    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = _s(payload, "event_id")
        completed_at = _s(payload, "completed_at")
        recorded_at = _s(payload, "recorded_at", required=False)

        with self.dbm.transaction() as conn:
            dup = self._processed(conn, event_id)
            if dup is not None:
                body = dict(dup)
                body["duplicate"] = True
                self._refresh_status(conn, body)
                return 200, body

            order = self._load_order(conn, order_id)
            if order is None:
                self._stage(conn, order_id, "COMPLETE", payload)
                return 202, {"ok": True, "order_id": order_id, "duplicate": False,
                             "status": "PENDING_CREATE"}
            if order["status"] == "COMPLETED":
                raise conflict("ORDER_ALREADY_COMPLETED")
            if order["status"] == "CANCELLED":
                raise conflict("ORDER_ALREADY_CANCELLED")

            result = self._apply_complete(conn, order, payload)
            self._mark_processed(conn, event_id, "ORDER_COMPLETE", order_id, result, recorded_at)
        return 200, result

    # ---------------- #09 取消与违约餐损结算 ----------------
    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = _s(payload, "event_id")
        stage = _s(payload, "stage")
        fault = _s(payload, "fault_party")
        cancelled_at = _s(payload, "cancelled_at")
        recorded_at = _s(payload, "recorded_at", required=False)
        if stage not in CANCEL_STAGES:
            raise bad_request("INVALID_STAGE", f"stage must be one of {CANCEL_STAGES}")
        if fault not in FAULT_PARTIES:
            raise bad_request("INVALID_FAULT_PARTY", f"fault_party must be one of {FAULT_PARTIES}")

        with self.dbm.transaction() as conn:
            dup = self._processed(conn, event_id)
            if dup is not None:
                body = dict(dup)
                body["duplicate"] = True
                self._refresh_status(conn, body)
                return 200, body

            order = self._load_order(conn, order_id)
            if order is None:
                self._stage(conn, order_id, "CANCEL", payload)
                return 202, {"ok": True, "order_id": order_id, "duplicate": False,
                             "status": "PENDING_CREATE"}
            if order["status"] == "COMPLETED":
                raise conflict("ORDER_ALREADY_COMPLETED")
            if order["status"] == "CANCELLED":
                raise conflict("ORDER_ALREADY_CANCELLED")

            result = self._apply_cancel(conn, order, payload)
            self._mark_processed(conn, event_id, "ORDER_CANCEL", order_id, result, recorded_at)
        return 200, result

    # ---------------- 结算应用（事务内） ----------------
    def _effective_rule(self, conn, order: dict, at: str | None) -> dict:
        """计费配置寻址：门店协议 > 商家协议 > 订单固化规则。"""
        merchant_id, agent_id = self.org.store_owners_at(conn, order["store_id"], order["ordered_at"])
        if order["rule_id_used"]:
            rule = self.rules.get_by_id(conn, order["rule_id_used"])
            if rule is not None:
                override = self.rules.resolve_effective(
                    conn, rule["country"], order["store_id"], merchant_id, at)
                if override is not None:
                    return override, merchant_id, agent_id
                return rule, merchant_id, agent_id
        rule = self.rules.find_active(conn, order["country"], at=order["ordered_at"])
        if rule is None:
            raise conflict("NO_ACTIVE_RULE", "settlement rule missing")
        override = self.rules.resolve_effective(
            conn, rule["country"], order["store_id"], merchant_id, at)
        return (override or rule), merchant_id, agent_id

    def _apply_complete(self, conn, order: dict, payload: dict) -> dict:
        completed_at = payload.get("completed_at")
        recorded_at = payload.get("recorded_at")
        rider_id = payload.get("rider_id") or order["rider_id"]

        rule, merchant_id, agent_id = self._effective_rule(conn, order, completed_at)
        rider = self.org.rider_state_at(conn, rider_id, completed_at) if rider_id else None
        tier = rider["tier"] if rider else "STANDARD"
        prior_cum = self._prior_cum(conn, merchant_id, month_of(completed_at), order["order_id"])

        line_borne = {k: parse_dec(v, "borne") for k, v in json.loads(order["line_borne_json"] or "{}").items()}
        reservations = json.loads(order["campaign_refs_json"] or "[]")
        subsidy_plat = sum((parse_dec(r.get("subsidy_plat", "0"), "s") for r in reservations), ZERO)
        subsidy_agent = sum((parse_dec(r.get("subsidy_agent", "0"), "s") for r in reservations), ZERO)

        model = {
            "lines": json.loads(order["lines_json"] or "[]"),
            "delivery_pricing": json.loads(order["delivery_json"] or "{}"),
            "tax_charged": order["tax_charged"],
            "customer_paid": order["customer_paid"],
        }
        outcome = calc.settle_complete(model, rule, tier, prior_cum, line_borne,
                                       subsidy_plat, subsidy_agent)

        check_stage_fault("FAIL_MID_SETTLEMENT")
        entity_deltas = {
            merchant_id: outcome["deltas"]["merchant"],
            agent_id: outcome["deltas"]["agent"],
            rider_id: outcome["deltas"]["rider"],
        }
        has_cash = outcome["customer_cash"] != 0 or any(v != 0 for v in entity_deltas.values())
        refund_state = self._initial_refund_state(order, outcome, line_borne,
                                                  rule["currency_decimals"])
        conn.execute(
            """UPDATE orders SET status = 'COMPLETED', funds_stage = ?,
               rule_id_used = ?, settlement_currency = ?, currency_decimals = ?,
               settlement_delay_days = ?, splits_json = ?, tax_breakdown_json = ?,
               merchant_id_at = ?, agent_id_at = ?, gmv_net = ?, period = ?, completed_at = ?,
               rider_id = ?, plat_commission = ?, agent_commission = ?, effective_gmv = ?,
               refund_state_json = ?
               WHERE order_id = ?""",
            ("PENDING" if has_cash else "SETTLED", rule["rule_id"], rule["settlement_currency"],
             rule["currency_decimals"], rule["settlement_delay_days"],
             json.dumps(outcome["splits"], ensure_ascii=False),
             json.dumps(outcome["tax_breakdown"], ensure_ascii=False),
             merchant_id, agent_id, dec_str(outcome["gmv_net"]), month_of(completed_at),
             completed_at, rider_id,
             dec_str(outcome["com_plat"]), dec_str(outcome["com_agent"]), dec_str(outcome["gmv_net"]),
             json.dumps(refund_state, ensure_ascii=False), order["order_id"]),
        )
        ledger.append_entry(
            conn, order_id=order["order_id"], entry_type="SETTLEMENT",
            period=month_of(completed_at), currency=rule["settlement_currency"],
            merchant_id=merchant_id, agent_id=agent_id, rider_id=rider_id,
            deltas=outcome["deltas"], customer_cash=outcome["customer_cash"],
            occurred_at=completed_at, recorded_at=recorded_at,
            explanation="Order completion settlement",
        )
        ledger.stage_order_funds(conn, order["order_id"], rule["settlement_currency"],
                                 entity_deltas, recorded_at)
        result = {
            "ok": True, "order_id": order["order_id"], "duplicate": False,
            "status": "COMPLETED", "settlement_currency": rule["settlement_currency"],
            "splits": outcome["splits"],
        }
        self._drain_staged_refunds(conn, order["order_id"])
        return result

    def _apply_cancel(self, conn, order: dict, payload: dict) -> dict:
        stage = payload.get("stage")
        fault = payload.get("fault_party")
        cancelled_at = payload.get("cancelled_at")
        recorded_at = payload.get("recorded_at")

        rule, merchant_id, agent_id = self._effective_rule(conn, order, cancelled_at)
        rider_id = order["rider_id"]
        rider = self.org.rider_state_at(conn, rider_id, cancelled_at) if rider_id else None
        tier = rider["tier"] if rider else "STANDARD"
        prior_cum = self._prior_cum(conn, merchant_id, month_of(cancelled_at), order["order_id"])

        line_borne = {k: parse_dec(v, "borne") for k, v in json.loads(order["line_borne_json"] or "{}").items()}
        model = {
            "lines": json.loads(order["lines_json"] or "[]"),
            "delivery_pricing": json.loads(order["delivery_json"] or "{}"),
            "tax_charged": order["tax_charged"],
            "customer_paid": order["customer_paid"],
        }
        outcome = calc.settle_cancel(model, rule, tier, prior_cum, stage, fault, line_borne)

        # 预算真实消耗对齐：补贴仅对留存部分消耗；全额退券场景恢复单次券可用
        from coupon import refund_reservations
        reservations = json.loads(order["campaign_refs_json"] or "[]")
        factor = outcome.get("retain_factor", ZERO)
        goods_fully_refunded = not (fault == "CUSTOMER" and stage in ("PREPARING", "RIDER_PICKED_UP"))
        refund_reservations(conn, reservations, factor, goods_fully_refunded,
                            rule["currency_decimals"])

        check_stage_fault("FAIL_MID_SETTLEMENT")
        entity_deltas = {
            merchant_id: outcome["deltas"]["merchant"],
            agent_id: outcome["deltas"]["agent"],
            rider_id: outcome["deltas"]["rider"],
        }
        has_cash = outcome["customer_cash"] != 0 or any(v != 0 for v in entity_deltas.values())
        conn.execute(
            """UPDATE orders SET status = 'CANCELLED', funds_stage = ?,
               rule_id_used = ?, settlement_currency = ?, currency_decimals = ?,
               settlement_delay_days = ?, splits_json = ?, tax_breakdown_json = ?,
               merchant_id_at = ?, agent_id_at = ?, gmv_net = ?, period = ?,
               cancelled_at = ?, cancel_stage = ?, cancel_fault = ?,
               plat_commission = ?, agent_commission = ?, effective_gmv = ?
               WHERE order_id = ?""",
            ("PENDING" if has_cash else "SETTLED", rule["rule_id"], rule["settlement_currency"],
             rule["currency_decimals"], rule["settlement_delay_days"],
             json.dumps(outcome["splits"], ensure_ascii=False),
             json.dumps(outcome["tax_breakdown"], ensure_ascii=False),
             merchant_id, agent_id, dec_str(outcome["gmv_net"]), month_of(cancelled_at),
             cancelled_at, stage, fault,
             dec_str(outcome["com_plat"]), dec_str(outcome["com_agent"]), dec_str(outcome["gmv_net"]),
             order["order_id"]),
        )
        ledger.append_entry(
            conn, order_id=order["order_id"], entry_type="CANCELLATION",
            period=month_of(cancelled_at), currency=rule["settlement_currency"],
            merchant_id=merchant_id, agent_id=agent_id, rider_id=rider_id,
            deltas=outcome["deltas"], customer_cash=outcome["customer_cash"],
            occurred_at=cancelled_at, recorded_at=recorded_at,
            explanation=f"Order cancellation settlement (stage={stage}, fault={fault})",
        )
        ledger.stage_order_funds(conn, order["order_id"], rule["settlement_currency"],
                                 entity_deltas, recorded_at)
        # 取消后已不可能退款：暂存退款标记为终态驳回
        for row in conn.execute(
            "SELECT * FROM staged_events WHERE order_id = ? AND kind = 'REFUND'", (order["order_id"],)
        ).fetchall():
            staged = json.loads(row["payload_json"])
            rejected = {"ok": True, "refund_id": staged.get("refund_id"), "order_id": order["order_id"],
                        "duplicate": False, "status": "REJECTED"}
            if staged.get("event_id"):
                self._mark_processed(conn, staged["event_id"], "REFUND", order["order_id"], rejected,
                                     staged.get("recorded_at"))
            conn.execute("DELETE FROM staged_events WHERE seq = ?", (row["seq"],))
        return {
            "ok": True, "order_id": order["order_id"], "duplicate": False,
            "status": "CANCELLED", "splits": outcome["splits"],
        }

    @staticmethod
    def _initial_refund_state(order: dict, outcome: dict, line_borne: dict, decimals: int) -> dict:
        """完单时固化的退款基准：各分量原值 + 行级有效额（多次部分退款的轧差锚点）。"""
        detail = outcome.get("detail") or {}
        lines = json.loads(order["lines_json"] or "[]")
        lines_eff = {}
        for line in lines:
            lid = str(line.get("line_id"))
            gross = q(parse_dec(line.get("unit_price", "0"), "unit_price") * int(line.get("qty", 1) or 1),
                      decimals)
            borne = line_borne.get(lid, ZERO)
            lines_eff[lid] = dec_str(gross - borne)
        return {
            "goods_gross": dec_str(detail.get("goods_gross", ZERO)),
            "net_goods": dec_str(detail.get("net_goods", ZERO)),
            "tax": dec_str(detail.get("tax", ZERO)),
            "delivery_fee": dec_str(detail.get("delivery_fee", ZERO)),
            "rider_total": dec_str(detail.get("rider_total", ZERO)),
            "com_plat": dec_str(outcome.get("com_plat", ZERO)),
            "com_agent": dec_str(outcome.get("com_agent", ZERO)),
            "lines_eff": lines_eff,
            "lines_refunded": {},
            "refunded": {"goods": "0", "tax": "0", "delivery": "0", "com_plat": "0",
                         "com_agent": "0", "customer": "0", "rider": "0", "gmv": "0"},
        }

    def _drain_staged_refunds(self, conn, order_id: str) -> None:
        """完单落账后依序回冲暂存的售后退款（乱序汇合）。"""
        rows = conn.execute(
            "SELECT * FROM staged_events WHERE order_id = ? AND kind = 'REFUND' ORDER BY seq",
            (order_id,),
        ).fetchall()
        if not rows:
            return
        from refundservice import RefundService
        svc = RefundService(self.dbm, self)
        for row in rows:
            staged = json.loads(row["payload_json"])
            try:
                result = svc._apply(conn, self._load_order(conn, order_id), staged)
            except Exception:
                result = {"ok": True, "refund_id": staged.get("refund_id"), "order_id": order_id,
                          "duplicate": False, "status": "REJECTED"}
            if staged.get("event_id"):
                self._mark_processed(conn, staged["event_id"], "REFUND", order_id, result,
                                     staged.get("recorded_at"))
            conn.execute("DELETE FROM staged_events WHERE seq = ?", (row["seq"],))

    def _assert_order_visible(self, conn, order) -> None:
        """订单可见性：当前/下单时点归属链包含 actor（或骑手本人）即放行。"""
        from db import get_actor_id
        from errors import forbidden

        actor = get_actor_id()
        if actor == "HQ":
            return
        chains = [self.org.ancestor_chain(conn, order["store_id"])]
        if order["merchant_id_at"]:
            chains.append(self.org.ancestor_chain(conn, order["merchant_id_at"]))
        if all(actor not in c for c in chains) and actor != order["rider_id"]:
            raise forbidden()

    # ---------------- 辅助 ----------------
    def _prior_cum(self, conn, merchant_id: str | None, period: str | None, exclude_order: str) -> "Decimal":
        if not merchant_id or not period:
            return ZERO
        rows = conn.execute(
            """SELECT COALESCE(effective_gmv, gmv_net) AS gmv FROM orders
               WHERE merchant_id_at = ? AND period = ? AND order_id != ?
                 AND status IN ('COMPLETED', 'CANCELLED')""",
            (merchant_id, period, exclude_order),
        ).fetchall()
        return sum((parse_dec(r["gmv"] or "0", "gmv_net") for r in rows), ZERO)

    @staticmethod
    def _load_order(conn, order_id: str) -> dict | None:
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return dict(row) if row else None

    @classmethod
    def _refresh_status(cls, conn, result_body: dict) -> None:
        """事件重放时用订单当前状态覆盖存档状态（乱序汇合后状态可能已前移）。"""
        order = cls._load_order(conn, str(result_body.get("order_id") or ""))
        if order is not None:
            result_body["status"] = order["status"]

    @staticmethod
    def _processed(conn, event_id: str) -> dict | None:
        row = conn.execute(
            "SELECT result_json FROM processed_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        return json.loads(row["result_json"]) if row else None

    @staticmethod
    def _mark_processed(conn, event_id: str, kind: str, order_id, result: dict, recorded_at) -> None:
        conn.execute(
            """INSERT OR REPLACE INTO processed_events(event_id, kind, order_id, result_json, recorded_at)
               VALUES (?, ?, ?, ?, ?)""",
            (event_id, kind, order_id, json.dumps(result, ensure_ascii=False), recorded_at),
        )

    @staticmethod
    def _stage(conn, order_id: str, kind: str, payload: dict) -> None:
        conn.execute(
            """INSERT INTO staged_events(order_id, kind, payload_json, received_at)
               VALUES (?, ?, ?, ?)""",
            (order_id, kind, json.dumps(payload, ensure_ascii=False), payload.get("recorded_at")),
        )
