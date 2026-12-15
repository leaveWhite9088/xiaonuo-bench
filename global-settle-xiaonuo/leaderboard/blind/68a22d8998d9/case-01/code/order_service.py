# -*- coding: utf-8 -*-
"""订单生命周期、分账入账、担保释放、账户余额与账本解释服务（Round 1 + Round 2）。"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import json
from typing import Any

import accounting as acct
from db import DatabaseManager
from fx_service import FxService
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
from promo_service import PromoService
from settle_math import (
    Financials,
    RuleView,
    SplitResult,
    commission_for_slice,
    compute_cancel_splits,
    compute_complete_splits,
    financial_from_dict,
    financial_to_dict,
    prepare_financials,
    view_rule,
)


SPLIT_KEYS = ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")
PLATFORM_ENTITY = acct.PLATFORM_ENTITY
TAX_ENTITY = acct.TAX_ENTITY


def _split_public(splits: SplitResult, decimals: int) -> dict[str, str]:
    return {
        "customer_paid": fmt_money(splits.customer_paid, decimals),
        "merchant_net": fmt_money(splits.merchant_net, decimals),
        "platform_net": fmt_money(splits.platform_net, decimals),
        "agent_net": fmt_money(splits.agent_net, decimals),
        "rider_net": fmt_money(splits.rider_net, decimals),
        "tax_amount": fmt_money(splits.tax_amount, decimals),
    }


def _breakdown_json(breakdown: dict[str, Decimal], decimals: int) -> dict[str, str]:
    return {k: fmt_money(v, decimals) for k, v in breakdown.items()}


def _zero_split_public(decimals: int) -> dict[str, str]:
    z = fmt_money(Decimal("0"), decimals)
    return {k: z for k in SPLIT_KEYS}


def _all_zero_splits(splits: SplitResult) -> bool:
    return all(getattr(splits, k) == 0 for k in
               ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"))


class OrderService:
    def __init__(self, db: DatabaseManager, org: OrgService, promo: PromoService,
                 fx: FxService | None = None) -> None:
        self.db = db
        self.org = org
        self.promo = promo
        self.fx = fx or FxService(db)
        self.pending_refund_processor = None

    # ------------------------------------------------------------------
    # 内部工具：账本 / 活动 / GMV
    # ------------------------------------------------------------------
    def _currency_decimals(self, conn, currency: str) -> int:
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency=? "
            "ORDER BY effective_from DESC LIMIT 1",
            (currency,),
        ).fetchone()
        if row is not None:
            return int(row["currency_decimals"])
        return 2

    def _insert_ledger(
        self,
        conn,
        order_id: str,
        splits: SplitResult,
        merchant_id: str | None,
        agent_id: str | None,
        rider_id: str | None,
        store_id: str | None,
        currency: str,
        decimals: int,
        occurred_at: str,
        recorded_at: str,
        explanation: str,
        entry_type: str = "SETTLEMENT",
        country: str | None = None,
    ) -> None:
        acct.insert_ledger_entry(
            conn,
            order_id=order_id,
            entry_type=entry_type,
            country=country,
            currency=currency,
            decimals=decimals,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id,
            store_id=store_id,
            merchant_delta=splits.merchant_net,
            platform_delta=splits.platform_net,
            agent_delta=splits.agent_net,
            rider_delta=splits.rider_net,
            tax_delta=splits.tax_amount,
            customer_cash_delta=splits.customer_paid,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            explanation=explanation,
            source_type="ORDER",
            source_id=order_id,
        )

    def _post_settlement_accounts(
        self,
        conn,
        order_id: str,
        splits: SplitResult,
        merchant_id: str | None,
        agent_id: str | None,
        rider_id: str | None,
        currency: str,
        decimals: int,
        occurred_at: str,
        recorded_at: str,
    ) -> None:
        parties = (
            ("merchant", merchant_id, splits.merchant_net),
            ("platform", PLATFORM_ENTITY, splits.platform_net),
            ("agent", agent_id, splits.agent_net),
            ("rider", rider_id, splits.rider_net),
            ("tax", TAX_ENTITY, splits.tax_amount),
        )
        import json as _json
        for role, entity_id, delta in parties:
            if delta == 0 or not entity_id:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO order_pending(order_id,role,entity_id,currency,decimals,amount) "
                "VALUES (?,?,?,?,?,?)",
                (order_id, role, entity_id, currency, decimals, fmt_money(delta, decimals)),
            )
            acct.adjust_account(
                conn, entity_id, currency, decimals, event_type="SETTLEMENT",
                pending_delta=delta, order_id=order_id,
                occurred_at=occurred_at, recorded_at=recorded_at,
            )

    def _monthly_completed_gmv(
        self, conn, merchant_id: str | None, period: str, currency: str,
        exclude_order_id: str | None = None, include_cancelled: bool = False,
    ) -> Decimal:
        if not merchant_id or not period:
            return Decimal("0")
        statuses = "('COMPLETED','CANCELLED')" if include_cancelled else "('COMPLETED')"
        sql = (
            f"SELECT order_id, net_goods_amount FROM orders WHERE merchant_id=? "
            f"AND status IN {statuses} AND period=? AND settlement_currency=?"
        )
        params: list[Any] = [merchant_id, period, currency]
        if exclude_order_id is not None:
            sql += " AND order_id<>?"
            params.append(exclude_order_id)
        rows = conn.execute(sql, params).fetchall()
        total = Decimal("0")
        for r in rows:
            if r["net_goods_amount"] is not None:
                total += parse_decimal(r["net_goods_amount"], "net_goods_amount", allow_negative=True)
        return total

    # ------------------------------------------------------------------
    # Round 2 老库在线兼容：为 Round 1 老订单补齐金融快照与佣金列
    # ------------------------------------------------------------------
    def backfill_legacy_data(self) -> None:
        with self.db.transaction() as conn:
            # 回填总账 store_id
            conn.execute(
                "UPDATE ledger_entries SET store_id=(SELECT store_id FROM orders "
                "WHERE orders.order_id=ledger_entries.order_id) "
                "WHERE (store_id IS NULL OR store_id='') AND order_id<>''"
            )
            rows = conn.execute(
                "SELECT * FROM orders WHERE financial_json IS NULL OR financial_json=''"
            ).fetchall()
            for row in rows:
                self._backfill_one_order(conn, row)

    def _backfill_one_order(self, conn, row) -> None:
        try:
            payload = json.loads(row["order_json"] or "{}")
        except Exception:
            return
        rule = None
        if row["rule_id"]:
            rule = self.org.get_rule_by_id(conn, row["rule_id"])
        if rule is None:
            at = row["ordered_at"] or row["recorded_at"] or now_iso()
            rr = self.org.find_active_rule_row(conn, row["country"], at)
            if rr is not None:
                rule = view_rule(rr)
        if rule is None:
            return
        fin = None
        try:
            fin = prepare_financials(payload, rule, [])
        except ApiError:
            try:
                p2 = dict(payload)
                p2["customer_paid"] = None
                fin = prepare_financials(p2, rule, [])
                splits = json.loads(row["splits_json"] or "{}")
                if splits.get("customer_paid"):
                    fin.customer_paid_expected = parse_decimal(
                        splits["customer_paid"], "customer_paid", allow_negative=True)
            except Exception:
                return
        except Exception:
            return
        decimals = int(row["currency_decimals"] or rule.currency_decimals)
        splits = json.loads(row["splits_json"] or "{}")
        tiers = rule.commission_tiers
        comm_p = Decimal("0")
        comm_a = Decimal("0")
        if row["status"] == "COMPLETED" and splits:
            delivery_fee = fin.delivery["customer_delivery_fee"]
            rider_net = parse_decimal(splits.get("rider_net", "0"), "rider_net", allow_negative=True)
            platform_net = parse_decimal(splits.get("platform_net", "0"), "platform_net", allow_negative=True)
            agent_net = parse_decimal(splits.get("agent_net", "0"), "agent_net", allow_negative=True)
            comm_p = platform_net - delivery_fee + rider_net + fin.platform_discount_total
            comm_a = agent_net + fin.agent_discount_total
            if comm_p < 0:
                comm_p = Decimal("0")
            if comm_a < 0:
                comm_a = Decimal("0")
        elif row["status"] == "CANCELLED":
            net_goods_stored = parse_decimal(
                row["net_goods_amount"] or "0", "net_goods_amount", allow_negative=True)
            if net_goods_stored != 0:
                comm_p, comm_a = commission_for_slice(
                    Decimal("0"), net_goods_stored, tiers, decimals)
        entry = conn.execute(
            "SELECT recorded_at FROM ledger_entries WHERE order_id=? ORDER BY entry_id ASC LIMIT 1",
            (row["order_id"],),
        ).fetchone()
        recorded_evt = entry["recorded_at"] if entry is not None else None
        conn.execute(
            "UPDATE orders SET financial_json=?, initial_splits_json=?, "
            "tax_breakdown_initial_json=?, gross_goods_amount=?, effective_gross_goods=?, "
            "discount_total=?, merchant_discount_total=?, platform_discount_total=?, "
            "agent_discount_total=?, commission_platform_current=?, commission_agent_current=?, "
            "commission_tiers_json=COALESCE(NULLIF(commission_tiers_json,''), ?), "
            "completed_recorded_at=COALESCE(completed_recorded_at, ?), "
            "cancelled_recorded_at=COALESCE(cancelled_recorded_at, ?) WHERE order_id=?",
            (
                json.dumps(financial_to_dict(fin), ensure_ascii=False),
                row["splits_json"] or row["initial_splits_json"],
                row["tax_breakdown_json"] or row["tax_breakdown_initial_json"],
                fmt_money(fin.gross_goods, decimals),
                fmt_money(fin.effective_gross_goods, decimals),
                fmt_money(fin.discount_total, decimals),
                fmt_money(fin.merchant_discount_total, decimals),
                fmt_money(fin.platform_discount_total, decimals),
                fmt_money(fin.agent_discount_total, decimals),
                fmt_money(comm_p, decimals),
                fmt_money(comm_a, decimals),
                json.dumps(tiers, ensure_ascii=False),
                recorded_evt or row["completed_at"] or row["business_at"],
                recorded_evt or row["cancelled_at"] or row["business_at"],
                row["order_id"],
            ),
        )

    # ------------------------------------------------------------------
    # #07 创建订单（Round 2 支持联合券、活动预算与专属协议）
    # ------------------------------------------------------------------
    def create_order(self, payload: dict) -> tuple[int, dict]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_BODY", "request body must be object")
        order_id = str(payload.get("order_id") or "").strip()
        event_id = str(payload.get("event_id") or "").strip()
        if not order_id or not event_id:
            raise ApiError(400, "INVALID_BODY", "event_id and order_id are required")
        country = str(payload.get("country") or "").strip().upper()
        store_id = str(payload.get("store_id") or "").strip()
        if not country or not store_id:
            raise ApiError(400, "INVALID_BODY", "country and store_id are required")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        ordered_at = norm_ts_or(payload.get("ordered_at"), recorded_at, "ordered_at")
        rider_id = payload.get("rider_id")
        if rider_id is not None:
            rider_id = str(rider_id).strip() or None
        channel = payload.get("channel")
        if channel is not None:
            channel = str(channel)
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT status FROM orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True, "order_id": order_id, "duplicate": True,
                    "status": existing["status"],
                }
            store = conn.execute(
                "SELECT node_id, parent_id FROM org_nodes WHERE node_id=?", (store_id,)
            ).fetchone()
            if store is None:
                raise ApiError(404, "STORE_NOT_FOUND", f"store {store_id} not found")
            status_now = self.org.store_status_at(conn, store_id, ordered_at)
            if status_now in ("PAUSED", "CLOSED"):
                raise ApiError(409, "STORE_NOT_ACTIVE", f"store status is {status_now}")

            rule_row = self.org.find_active_rule_row(conn, country, ordered_at)
            if rule_row is None:
                raise ApiError(400, "NO_ACTIVE_RULE", f"no active rule for {country}")
            rule = view_rule(rule_row)
            merchant_id, agent_id = self.org.store_attribution_at(conn, store_id, ordered_at)
            if merchant_id is None:
                merchant_id = store["parent_id"]
            if agent_id is None:
                _, agent_id = self.org.current_store_attribution(conn, store_id)
            contract_id, tiers, delay_days = self.promo.resolve_contract(
                conn, store_id, merchant_id, ordered_at, rule)
            # 跨境订单未显式传 fx_rate 时自动取不晚于下单日最新已记录中间牌价
            effective_payload = dict(payload)
            order_ccy = str(effective_payload.get("order_currency") or rule.settlement_currency).strip().upper()
            effective_payload["order_currency"] = order_ccy
            fx_raw = effective_payload.get("fx_rate")
            if order_ccy != rule.settlement_currency.upper() and (
                    fx_raw is None or str(fx_raw).strip() == ""):
                fx_val = self.fx.get_order_fx(
                    conn, order_ccy, rule.settlement_currency, ordered_at)
                if fx_val is None:
                    raise ApiError(400, "FX_RATE_NOT_FOUND",
                                   f"no fx rate for {order_ccy}/{rule.settlement_currency}")
                effective_payload["fx_rate"] = str(fx_val)
            # 先校验基础金额与商品原价，再解析联合券
            base_payload = dict(effective_payload)
            base_payload["customer_paid"] = None
            base_fin = prepare_financials(base_payload, rule, [])
            resolved = self.promo.resolve_coupons(
                conn, effective_payload, rule, ordered_at, base_fin.gross_goods,
                rule.settlement_currency, rule.currency_decimals,
            )
            fin = prepare_financials(effective_payload, rule, resolved)
            decimals = rule.currency_decimals
            attribution = {
                "store_id": store_id,
                "merchant_id_at_occurrence": merchant_id,
                "agent_id_at_occurrence": agent_id,
            }
            stored_payload = dict(effective_payload)
            stored_payload["ordered_at"] = ordered_at
            stored_payload["recorded_at"] = recorded_at
            tax_breakdown_initial = _breakdown_json(fin.tax_breakdown, decimals)
            conn.execute(
                "INSERT INTO orders(order_id,event_id,channel,country,store_id,merchant_id,"
                "agent_id,rider_id,period,order_currency,settlement_currency,"
                "currency_decimals,fx_rate,rule_id,contract_id,commission_tiers_json,"
                "status,funds_stage,order_json,financial_json,splits_json,initial_splits_json,"
                "tax_breakdown_json,tax_breakdown_initial_json,attribution_json,"
                "gross_goods_amount,effective_gross_goods,discount_total,"
                "merchant_discount_total,platform_discount_total,agent_discount_total,"
                "net_goods_amount,tax_amount,commission_platform_current,"
                "commission_agent_current,ordered_at,recorded_at,settlement_delay_days) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    order_id, event_id, channel, country, store_id, merchant_id, agent_id,
                    rider_id, None, fin.order_currency, fin.settlement_currency,
                    decimals, fin.fx_used_str, rule.rule_id, contract_id,
                    json.dumps(tiers, ensure_ascii=False), "CREATED", "NONE",
                    json.dumps(stored_payload, ensure_ascii=False, sort_keys=True),
                    json.dumps(financial_to_dict(fin), ensure_ascii=False),
                    None, None,
                    json.dumps(tax_breakdown_initial, ensure_ascii=False, sort_keys=True),
                    json.dumps(tax_breakdown_initial, ensure_ascii=False, sort_keys=True),
                    json.dumps(attribution, ensure_ascii=False, sort_keys=True),
                    fmt_money(fin.gross_goods, decimals),
                    fmt_money(fin.effective_gross_goods, decimals),
                    fmt_money(fin.discount_total, decimals),
                    fmt_money(fin.merchant_discount_total, decimals),
                    fmt_money(fin.platform_discount_total, decimals),
                    fmt_money(fin.agent_discount_total, decimals),
                    None, None, "0", "0", ordered_at, recorded_at, delay_days,
                ),
            )
            # 扣减活动预算并核销绑定券（不满足预算会抛 409 并整体回滚）
            self.promo.consume_campaigns(conn, order_id, resolved, recorded_at)
            maybe_inject_mid_fault()
            # 乱序先到的 complete / cancel 事件自动汇合
            pending_rows = conn.execute(
                "SELECT * FROM pending_events WHERE order_id=? AND processed=0 ORDER BY id ASC",
                (order_id,),
            ).fetchall()
            for pend in pending_rows:
                p_payload = json.loads(pend["payload_json"])
                try:
                    if pend["event_type"] == "complete":
                        st, resp = self._apply_complete(
                            conn, order_id, p_payload, pend["event_id"]
                        )
                    else:
                        st, resp = self._apply_cancel(
                            conn, order_id, p_payload, pend["event_id"]
                        )
                except ApiError as exc:
                    st, resp = exc.status, exc.to_dict()
                conn.execute(
                    "UPDATE pending_events SET processed=1, response_status=?, "
                    "response_json=? WHERE id=?",
                    (st, json.dumps(resp, ensure_ascii=False), pend["id"]),
                )
            final = conn.execute(
                "SELECT status FROM orders WHERE order_id=?", (order_id,)
            ).fetchone()
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": False,
                "status": final["status"],
            }

    # ------------------------------------------------------------------
    # 事件幂等辅助
    # ------------------------------------------------------------------
    def _find_event(self, conn, event_id: str):
        return conn.execute(
            "SELECT * FROM order_events WHERE event_id=?", (event_id,)
        ).fetchone()

    def _pending_event(self, conn, event_id: str):
        return conn.execute(
            "SELECT * FROM pending_events WHERE event_id=?", (event_id,)
        ).fetchone()

    def _record_event(self, conn, event_id: str, order_id: str, event_type: str,
                      status: int, response: dict, created_at: str) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO order_events(event_id,order_id,event_type,"
            "response_status,response_json,created_at) VALUES (?,?,?,?,?,?)",
            (event_id, order_id, event_type, status,
             json.dumps(response, ensure_ascii=False), created_at),
        )

    def _event_replay(self, row) -> tuple[int, dict]:
        resp = json.loads(row["response_json"])
        resp["duplicate"] = True
        return int(row["response_status"]), resp

    # ------------------------------------------------------------------
    # #08 完成订单
    # ------------------------------------------------------------------
    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_BODY", "request body must be object")
        event_id = str(payload.get("event_id") or "").strip()
        if not event_id:
            raise ApiError(400, "INVALID_BODY", "event_id is required")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        completed_at = norm_ts_or(payload.get("completed_at"), recorded_at, "completed_at")
        stored_payload = dict(payload)
        stored_payload["recorded_at"] = recorded_at
        stored_payload["completed_at"] = completed_at
        with self.db.transaction() as conn:
            ev = self._find_event(conn, event_id)
            if ev is not None:
                return self._event_replay(ev)
            order = conn.execute(
                "SELECT * FROM orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if order is None:
                pend = self._pending_event(conn, event_id)
                if pend is not None:
                    resp = json.loads(pend["response_json"]) if pend["response_json"] else {
                        "ok": True, "order_id": order_id, "duplicate": False,
                        "status": "PENDING_CREATE",
                    }
                    resp["duplicate"] = True
                    return int(pend["response_status"] or 202), resp
                resp = {
                    "ok": True, "order_id": order_id, "duplicate": False,
                    "status": "PENDING_CREATE",
                }
                conn.execute(
                    "INSERT INTO pending_events(event_id,order_id,event_type,payload_json,"
                    "received_at) VALUES (?,?,?,?,?)",
                    (event_id, order_id, "complete",
                     json.dumps(stored_payload, ensure_ascii=False, sort_keys=True), now_iso()),
                )
                return 202, resp
            if order["status"] == "COMPLETED":
                splits = json.loads(order["splits_json"] or "{}")
                resp = {
                    "ok": True, "order_id": order_id, "duplicate": True,
                    "status": "COMPLETED",
                    "settlement_currency": order["settlement_currency"],
                    "splits": splits,
                }
                self._record_event(conn, event_id, order_id, "complete", 200, resp, recorded_at)
                return 200, resp
            if order["status"] == "CANCELLED":
                raise ApiError(409, "ORDER_ALREADY_CANCELLED")
            status, resp = self._apply_complete(conn, order_id, stored_payload, event_id)
            return status, resp

    def _apply_complete(self, conn, order_id: str, payload: dict, event_id: str) -> tuple[int, dict]:
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        completed_at = norm_ts_or(payload.get("completed_at"), recorded_at, "completed_at")
        if order["status"] == "COMPLETED":
            splits = json.loads(order["splits_json"] or "{}")
            resp = {
                "ok": True, "order_id": order_id, "duplicate": True,
                "status": "COMPLETED",
                "settlement_currency": order["settlement_currency"],
                "splits": splits,
            }
            self._record_event(conn, event_id, order_id, "complete", 200, resp, recorded_at)
            return 200, resp
        if order["status"] == "CANCELLED":
            raise ApiError(409, "ORDER_ALREADY_CANCELLED")
        if not order["financial_json"]:
            self._backfill_one_order(conn, order)
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        fin = financial_from_dict(json.loads(order["financial_json"]))
        rule = self.org.get_rule_by_id(conn, order["rule_id"])
        tiers = json.loads(order["commission_tiers_json"] or "[]")
        if not tiers and rule is not None:
            tiers = rule.commission_tiers
        decimals = fin.currency_decimals
        rider_id = payload.get("rider_id") or order["rider_id"]
        tier = self.org.rider_tier_at(conn, rider_id, completed_at)
        period = period_of(completed_at)
        merchant_id = order["merchant_id"]
        agent_id = order["agent_id"]
        prior_gmv = self._monthly_completed_gmv(
            conn, merchant_id, period, order["settlement_currency"])
        splits = compute_complete_splits(fin, tiers, prior_gmv, tier)
        public_splits = _split_public(splits, decimals)
        has_money = not _all_zero_splits(splits)
        funds_stage = "PENDING" if has_money else "NONE"
        tax_breakdown_json = json.dumps(
            _breakdown_json(splits.tax_breakdown, decimals), ensure_ascii=False)
        conn.execute(
            "UPDATE orders SET status='COMPLETED', rider_id=?, funds_stage=?, splits_json=?, "
            "initial_splits_json=?, tax_breakdown_json=?, tax_breakdown_initial_json=?, "
            "net_goods_amount=?, tax_amount=?, completed_at=?, completed_recorded_at=?, "
            "business_at=?, period=?, commission_platform_current=?, "
            "commission_agent_current=? WHERE order_id=?",
            (
                rider_id, funds_stage, json.dumps(public_splits, ensure_ascii=False),
                json.dumps(public_splits, ensure_ascii=False), tax_breakdown_json,
                tax_breakdown_json,
                fmt_money(splits.net_goods, decimals), fmt_money(splits.tax_amount, decimals),
                completed_at, recorded_at, completed_at, period,
                fmt_money(splits.commission_platform, decimals),
                fmt_money(splits.commission_agent, decimals), order_id,
            ),
        )
        self._insert_ledger(
            conn, order_id, splits, merchant_id, agent_id, rider_id, order["store_id"],
            order["settlement_currency"], decimals, completed_at, recorded_at,
            "Order completion settlement", country=order["country"],
        )
        maybe_inject_mid_fault()
        self._post_settlement_accounts(
            conn, order_id, splits, merchant_id, agent_id, rider_id,
            order["settlement_currency"], decimals, completed_at, recorded_at,
        )
        resp = {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "COMPLETED",
            "settlement_currency": order["settlement_currency"],
            "splits": public_splits,
        }
        self._record_event(conn, event_id, order_id, "complete", 200, resp, recorded_at)
        if self.pending_refund_processor is not None:
            self.pending_refund_processor(conn, order_id)
        return 200, resp

    # ------------------------------------------------------------------
    # #09 取消订单
    # ------------------------------------------------------------------
    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_BODY", "request body must be object")
        event_id = str(payload.get("event_id") or "").strip()
        if not event_id:
            raise ApiError(400, "INVALID_BODY", "event_id is required")
        stage = str(payload.get("stage") or "").upper()
        fault_party = str(payload.get("fault_party") or "").upper()
        if stage not in {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}:
            raise ApiError(400, "INVALID_STAGE", f"unknown stage {stage}")
        if fault_party not in {"CUSTOMER", "MERCHANT", "PLATFORM"}:
            raise ApiError(400, "INVALID_FAULT_PARTY", f"unknown fault_party {fault_party}")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        cancelled_at = norm_ts_or(payload.get("cancelled_at"), recorded_at, "cancelled_at")
        stored_payload = dict(payload)
        stored_payload["recorded_at"] = recorded_at
        stored_payload["cancelled_at"] = cancelled_at
        with self.db.transaction() as conn:
            ev = self._find_event(conn, event_id)
            if ev is not None:
                return self._event_replay(ev)
            order = conn.execute(
                "SELECT * FROM orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if order is None:
                pend = self._pending_event(conn, event_id)
                if pend is not None:
                    resp = json.loads(pend["response_json"]) if pend["response_json"] else {
                        "ok": True, "order_id": order_id, "duplicate": False,
                        "status": "PENDING_CREATE",
                    }
                    resp["duplicate"] = True
                    return int(pend["response_status"] or 202), resp
                resp = {
                    "ok": True, "order_id": order_id, "duplicate": False,
                    "status": "PENDING_CREATE",
                }
                conn.execute(
                    "INSERT INTO pending_events(event_id,order_id,event_type,payload_json,"
                    "received_at) VALUES (?,?,?,?,?)",
                    (event_id, order_id, "cancel",
                     json.dumps(stored_payload, ensure_ascii=False, sort_keys=True), now_iso()),
                )
                return 202, resp
            if order["status"] == "COMPLETED":
                raise ApiError(409, "ORDER_ALREADY_COMPLETED")
            if order["status"] == "CANCELLED":
                splits = json.loads(order["splits_json"] or _zero_split_public(
                    int(order["currency_decimals"])))
                resp = {
                    "ok": True, "order_id": order_id, "duplicate": True,
                    "status": "CANCELLED",
                    "settlement_currency": order["settlement_currency"],
                    "splits": splits,
                }
                self._record_event(conn, event_id, order_id, "cancel", 200, resp, recorded_at)
                return 200, resp
            status, resp = self._apply_cancel(conn, order_id, stored_payload, event_id)
            return status, resp

    def _apply_cancel(self, conn, order_id: str, payload: dict, event_id: str) -> tuple[int, dict]:
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND")
        stage = str(payload.get("stage") or "").upper()
        fault_party = str(payload.get("fault_party") or "").upper()
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        cancelled_at = norm_ts_or(payload.get("cancelled_at"), recorded_at, "cancelled_at")
        if order["status"] == "COMPLETED":
            raise ApiError(409, "ORDER_ALREADY_COMPLETED")
        if order["status"] == "CANCELLED":
            splits = json.loads(order["splits_json"] or _zero_split_public(
                int(order["currency_decimals"])))
            resp = {
                "ok": True, "order_id": order_id, "duplicate": True,
                "status": "CANCELLED",
                "settlement_currency": order["settlement_currency"],
                "splits": splits,
            }
            self._record_event(conn, event_id, order_id, "cancel", 200, resp, recorded_at)
            return 200, resp
        if not order["financial_json"]:
            self._backfill_one_order(conn, order)
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        fin = financial_from_dict(json.loads(order["financial_json"]))
        rule = self.org.get_rule_by_id(conn, order["rule_id"])
        tiers = json.loads(order["commission_tiers_json"] or "[]")
        if not tiers and rule is not None:
            tiers = rule.commission_tiers
        decimals = fin.currency_decimals
        merchant_id = order["merchant_id"]
        agent_id = order["agent_id"]
        rider_id = order["rider_id"]
        period = period_of(cancelled_at)
        prior_gmv = self._monthly_completed_gmv(
            conn, merchant_id, period, order["settlement_currency"])
        tier = self.org.rider_tier_at(conn, rider_id, cancelled_at)
        splits = compute_cancel_splits(fin, tiers, prior_gmv, tier, stage, fault_party)
        public_splits = _split_public(splits, decimals)
        has_money = not _all_zero_splits(splits)
        funds_stage = "PENDING" if has_money else "NONE"
        tax_breakdown_json = json.dumps(
            _breakdown_json(splits.tax_breakdown, decimals), ensure_ascii=False)
        conn.execute(
            "UPDATE orders SET status='CANCELLED', funds_stage=?, splits_json=?, "
            "initial_splits_json=?, tax_breakdown_json=?, tax_breakdown_initial_json=?, "
            "net_goods_amount=?, tax_amount=?, cancelled_at=?, cancelled_recorded_at=?, "
            "business_at=?, period=?, commission_platform_current=?, "
            "commission_agent_current=? WHERE order_id=?",
            (
                funds_stage, json.dumps(public_splits, ensure_ascii=False),
                json.dumps(public_splits, ensure_ascii=False), tax_breakdown_json,
                tax_breakdown_json,
                fmt_money(splits.net_goods, decimals), fmt_money(splits.tax_amount, decimals),
                cancelled_at, recorded_at, cancelled_at, period,
                fmt_money(splits.commission_platform, decimals),
                fmt_money(splits.commission_agent, decimals), order_id,
            ),
        )
        self._insert_ledger(
            conn, order_id, splits, merchant_id, agent_id, rider_id, order["store_id"],
            order["settlement_currency"], decimals, cancelled_at, recorded_at,
            "Order cancellation settlement", country=order["country"],
        )
        maybe_inject_mid_fault()
        self._post_settlement_accounts(
            conn, order_id, splits, merchant_id, agent_id, rider_id,
            order["settlement_currency"], decimals, cancelled_at, recorded_at,
        )
        # 全额无责取消（五方全 0）：退回单次券与活动预算
        if _all_zero_splits(splits) and splits.customer_paid == 0:
            self.promo.reverse_campaign_usage(conn, order_id, recorded_at)
        resp = {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "CANCELLED",
            "settlement_currency": order["settlement_currency"],
            "splits": public_splits,
        }
        self._record_event(conn, event_id, order_id, "cancel", 200, resp, recorded_at)
        return 200, resp

    # ------------------------------------------------------------------
    # #10 担保期满释放（含穿仓欠款自动优先冲抵）
    # ------------------------------------------------------------------
    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        release_id = str(payload.get("release_id") or "").strip()
        if not release_id:
            raise ApiError(400, "INVALID_BODY", "release_id is required")
        country = str(payload.get("country") or "").strip().upper()
        if not country:
            raise ApiError(400, "INVALID_BODY", "country is required")
        release_until = norm_ts(payload.get("release_until"), "release_until")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        until_dt = parse_ts(release_until)
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT response_json FROM releases WHERE release_id=?", (release_id,)
            ).fetchone()
            if existing is not None:
                return 200, json.loads(existing["response_json"])
            rows = conn.execute(
                "SELECT * FROM orders WHERE country=? AND funds_stage='PENDING' "
                "AND status IN ('COMPLETED','CANCELLED') ORDER BY business_at ASC, order_id ASC",
                (country,),
            ).fetchall()
            count = 0
            touched_entities: dict[tuple[str, str], int] = {}
            for order in rows:
                business_at = order["business_at"]
                if not business_at:
                    continue
                due_dt = parse_ts(business_at) + timedelta(
                    days=int(order["settlement_delay_days"] or 0)
                )
                if due_dt > until_dt:
                    continue
                decimals = int(order["currency_decimals"])
                currency = order["settlement_currency"]
                for role in ("merchant", "platform", "agent", "rider", "tax"):
                    entity = acct.role_entity(order, role)
                    if entity:
                        touched_entities[(entity, currency)] = decimals
                acct.transfer_order_pending_to_settled(
                    conn, order, event_type="RELEASE", release_id=release_id,
                    occurred_at=recorded_at, recorded_at=recorded_at,
                )
                conn.execute(
                    "UPDATE orders SET funds_stage='RELEASED' WHERE order_id=?",
                    (order["order_id"],),
                )
                count += 1
                maybe_inject_mid_fault()
            # 释放新结算款后，自动优先冲抵欠款
            for (entity_id, currency), decimals in touched_entities.items():
                acct.auto_offset_debt(
                    conn, entity_id, currency, decimals, event_type="DEBT_OFFSET",
                    release_id=release_id, occurred_at=recorded_at, recorded_at=recorded_at,
                )
            response = {
                "ok": True,
                "release_id": release_id,
                "released_orders_count": count,
            }
            conn.execute(
                "INSERT INTO releases(release_id,country,release_until,recorded_at,"
                "released_orders_count,response_json) VALUES (?,?,?,?,?,?)",
                (release_id, country, release_until, recorded_at, count,
                 json.dumps(response, ensure_ascii=False)),
            )
        return 200, response

    # ------------------------------------------------------------------
    # #11 账户余额
    # ------------------------------------------------------------------
    def _entity_exists(self, conn, entity_id: str) -> bool:
        if entity_id in (PLATFORM_ENTITY, TAX_ENTITY):
            return True
        if conn.execute("SELECT 1 FROM org_nodes WHERE node_id=?", (entity_id,)).fetchone():
            return True
        if conn.execute("SELECT 1 FROM riders WHERE rider_id=?", (entity_id,)).fetchone():
            return True
        return False

    def get_account_balance(self, entity_id: str, query: dict[str, str],
                            actor_id: str | None) -> tuple[int, dict]:
        currency = str(query.get("currency") or "").strip().upper()
        as_of_raw = query.get("as_of")
        as_of_norm = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            if not self._entity_exists(conn, entity_id):
                raise ApiError(404, "NOT_FOUND", f"entity {entity_id} not found")
            if not self.org.can_access_entity(conn, actor_id, entity_id):
                raise ApiError(403, "FORBIDDEN")
            if not currency:
                row0 = conn.execute(
                    "SELECT currency FROM accounts WHERE entity_id=? ORDER BY currency LIMIT 1",
                    (entity_id,),
                ).fetchone()
                currency = row0["currency"] if row0 is not None else "EUR"
            decimals = self._currency_decimals(conn, currency)
            if as_of_norm is None:
                dec = acct.get_account_values(conn, entity_id, currency)
            else:
                rows = conn.execute(
                    "SELECT * FROM account_events WHERE entity_id=? AND currency=? "
                    "AND recorded_at <= ? ORDER BY id ASC",
                    (entity_id, currency, as_of_norm),
                ).fetchall()
                dec = {
                    "pending_balance": Decimal("0"),
                    "settled_balance": Decimal("0"),
                    "frozen_balance": Decimal("0"),
                    "debt_balance": Decimal("0"),
                    "withdrawn_total": Decimal("0"),
                    "pending_withdrawal": Decimal("0"),
                }
                mapping = {
                    "pending_balance": "pending_delta",
                    "settled_balance": "settled_delta",
                    "frozen_balance": "frozen_delta",
                    "debt_balance": "debt_delta",
                    "withdrawn_total": "withdrawn_delta",
                    "pending_withdrawal": "pending_withdrawal_delta",
                }
                for r in rows:
                    for k, col in mapping.items():
                        dec[k] += parse_decimal(r[col], col, allow_negative=True)
                for k in dec:
                    dec[k] = quantize(dec[k], decimals)
            available = acct.available_of(dec)
            return 200, {
                "ok": True,
                "entity_id": entity_id,
                "currency": currency,
                "as_of": as_of_raw if as_of_raw else None,
                "pending_balance": fmt_money(dec["pending_balance"], decimals),
                "settled_balance": fmt_money(dec["settled_balance"], decimals),
                "frozen_balance": fmt_money(dec["frozen_balance"], decimals),
                "debt_balance": fmt_money(dec["debt_balance"], decimals),
                "withdrawn_total": fmt_money(dec["withdrawn_total"], decimals),
                "pending_withdrawal": fmt_money(dec["pending_withdrawal"], decimals),
                "available_balance": fmt_money(available, decimals),
            }

    # ------------------------------------------------------------------
    # #12 订单解释
    # ------------------------------------------------------------------
    def explain_order(self, order_id: str, query: dict[str, str],
                      actor_id: str | None) -> tuple[int, dict]:
        as_of_raw = query.get("as_of")
        as_of_norm = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            order = conn.execute(
                "SELECT * FROM orders WHERE order_id=?", (order_id,)
            ).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND")
            actor = (actor_id or "HQ").strip() or "HQ"
            allowed = self.org.is_ancestor_or_self(conn, actor, order["store_id"])
            if not allowed and order["rider_id"] and actor == order["rider_id"]:
                allowed = True
            if not allowed:
                raise ApiError(403, "FORBIDDEN")

            decimals = int(order["currency_decimals"])
            attribution_stored = json.loads(order["attribution_json"] or "{}")
            cur_merchant, cur_agent = self.org.current_store_attribution(conn, order["store_id"])
            attribution = {
                "store_id": order["store_id"],
                "merchant_id_at_occurrence": attribution_stored.get(
                    "merchant_id_at_occurrence", order["merchant_id"]),
                "agent_id_at_occurrence": attribution_stored.get(
                    "agent_id_at_occurrence", order["agent_id"]),
                "current_merchant_id": cur_merchant or attribution_stored.get(
                    "merchant_id_at_occurrence", order["merchant_id"]),
                "current_agent_id": cur_agent or attribution_stored.get(
                    "agent_id_at_occurrence", order["agent_id"]),
            }
            if order["splits_json"]:
                net_splits = json.loads(order["splits_json"])
            else:
                net_splits = _zero_split_public(decimals)
            tax_breakdown = json.loads(order["tax_breakdown_json"] or "{}")

            funds_stage = order["funds_stage"]
            if as_of_norm is not None and funds_stage == "RELEASED":
                rel = conn.execute(
                    "SELECT MIN(recorded_at) AS first_rel FROM account_events "
                    "WHERE order_id=? AND event_type='RELEASE'",
                    (order_id,),
                ).fetchone()
                if rel is not None and rel["first_rel"] and rel["first_rel"] > as_of_norm:
                    funds_stage = "PENDING"

            if as_of_norm is not None:
                led_rows = conn.execute(
                    "SELECT * FROM ledger_entries WHERE order_id=? AND recorded_at <= ? "
                    "ORDER BY entry_id ASC",
                    (order_id, as_of_norm),
                ).fetchall()
            else:
                led_rows = conn.execute(
                    "SELECT * FROM ledger_entries WHERE order_id=? ORDER BY entry_id ASC",
                    (order_id,),
                ).fetchall()
            ledger = []
            for r in led_rows:
                ledger.append({
                    "entry_id": f"LE_{int(r['entry_id']):04d}",
                    "order_id": r["order_id"],
                    "entry_type": r["entry_type"],
                    "period": r["period"],
                    "currency": r["currency"],
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "rider_id": r["rider_id"],
                    "merchant_delta": r["merchant_delta"],
                    "platform_delta": r["platform_delta"],
                    "agent_delta": r["agent_delta"],
                    "rider_delta": r["rider_delta"],
                    "tax_delta": r["tax_delta"],
                    "customer_cash_delta": r["customer_cash_delta"],
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                    "explanation": r["explanation"],
                })
            return 200, {
                "ok": True,
                "order_id": order_id,
                "status": order["status"],
                "funds_stage": funds_stage,
                "as_of": as_of_raw if as_of_raw else None,
                "settlement_currency": order["settlement_currency"],
                "fx_rate_used": order["fx_rate"] or "1.0000",
                "rule_id_used": order["rule_id"],
                "attribution": attribution,
                "tax_breakdown": tax_breakdown,
                "net_splits": net_splits,
                "ledger_entries": ledger,
            }
