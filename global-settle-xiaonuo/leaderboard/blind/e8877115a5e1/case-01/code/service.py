# -*- coding: utf-8 -*-
"""清结算业务服务层。

每个用例都是「校验入参 → 命中规则/组织/协议 → 纯计算 → 记账 → 入资金池」的一次原子事务：
事务边界由 db.DatabaseManager.transaction() 保证，中途任何异常（含故障注入）
都会整体回滚，因此不存在写一半的订单、分录或被扣穿的活动预算。
"""
from __future__ import annotations

import functools
import json
from decimal import Decimal
from typing import Any

import audit
import campaigns
import contracts
import fx as fx_module
import ledger
import orders as order_repo
import org
import periods
import pricing
import refunds as refund_repo
import reports
import risk
import rules as rule_repo
import transfers
import withdrawals
from db import check_stage_fault, get_actor_id
from errors import ApiError, bad_request, conflict, forbidden, invalid_amount, not_found
from migrations import migrate
from money import ONE, ZERO, AmountError, fmt, multiply, parse_amount, quantize
from timeutil import TimeError, add_days, canon_str, now_iso, optional_canon, period_of

DEFAULT_CURRENCY = "EUR"
DEFAULT_DECIMALS = 2
LIFECYCLE_EVENTS = ("COMPLETE", "CANCEL")


def _endpoint(func):
    """把入参解析类错误统一映射为 400，避免脏请求把服务打成 500。"""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except ApiError:
            raise
        except AmountError as exc:
            raise invalid_amount(str(exc)) from exc
        except TimeError as exc:
            raise bad_request(str(exc)) from exc
        except (TypeError, ValueError, KeyError) as exc:
            raise bad_request(f"请求字段非法: {exc}") from exc

    return wrapper


def _str_field(payload: dict, key: str, required: bool = True, default: str | None = None) -> str | None:
    value = payload.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise bad_request(f"{key} 缺失")
        return default
    if isinstance(value, (dict, list, bool)):
        raise bad_request(f"{key} 类型非法")
    return str(value).strip()


def _require(payload: dict, key: str) -> Any:
    value = payload.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise bad_request(f"{key} 缺失")
    return value


def _node_of_type(conn, chain: list[str], node_type: str,
                  effective_at: str | None, knowledge_at: str | None) -> str | None:
    for node_id in chain:
        row = org.resolve_node(conn, node_id, effective_at, knowledge_at)
        if row is not None and row["node_type"] == node_type:
            return node_id
    return None


def _zero_splits(decimals: int) -> dict:
    zero = fmt(ZERO, decimals)
    return {
        "customer_paid": zero,
        "merchant_net": zero,
        "platform_net": zero,
        "agent_net": zero,
        "rider_net": zero,
        "tax_amount": zero,
    }


class SettlementService:
    """对外门面：HTTP 层只做路由与序列化，业务全部在这里。"""

    def __init__(self, db_manager) -> None:
        self.db = db_manager
        self.init_schema()

    # ------------------------------------------------------------------ 基础设施
    def init_schema(self) -> None:
        """启动时做在线平滑升级：只补表补列，绝不删表清空已有数据。"""
        with self.db.transaction() as conn:
            migrate(conn)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    def _decimals_for(self, conn, currency: str) -> int:
        row = conn.execute(
            """SELECT currency_decimals FROM rules WHERE settlement_currency = ?
               ORDER BY effective_from DESC, id DESC LIMIT 1""",
            (currency,),
        ).fetchone()
        return int(row["currency_decimals"]) if row is not None else DEFAULT_DECIMALS

    def _rule_for_order(self, conn, order):
        row = rule_repo.get_by_id(conn, order["rule_id"])
        if row is None:
            row = rule_repo.resolve(conn, order["country"], order["occurred_at"] or order["ordered_at"], None)
        if row is None:
            raise not_found("订单所属国家规则已不可用", "RULE_NOT_FOUND")
        return rule_repo.to_view(row)

    # ------------------------------------------------------------------ #01 组织节点
    @_endpoint
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_effective_from"] = canon_str(_require(payload, "effective_from"), "effective_from")
        payload["_recorded_at"] = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            body = org.upsert_node(conn, payload)
        return 200, body

    # ------------------------------------------------------------------ #02 组织子树
    @_endpoint
    def get_org_tree(self, org_id: str, query: dict) -> tuple[int, dict]:
        as_of = optional_canon(query.get("as_of"), "as_of")
        with self.db.transaction(immediate=False) as conn:
            chain = org.parent_chain(conn, org_id, as_of, as_of)
            if chain is None:
                raise not_found(f"组织节点不存在: {org_id}")
            actor = get_actor_id()
            if actor != "HQ" and actor not in chain:
                raise forbidden()
            tree = org.build_tree(conn, org_id, as_of)
            if tree is None:
                raise not_found(f"组织节点不存在: {org_id}")
        return 200, tree

    # ------------------------------------------------------------------ #03 门店状态
    @_endpoint
    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_effective_from"] = canon_str(_require(payload, "effective_from"), "effective_from")
        payload["_recorded_at"] = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            body = org.record_store_status(conn, store_id, payload)
        return 200, body

    # ------------------------------------------------------------------ #04 骑手档案
    @_endpoint
    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_effective_from"] = canon_str(_require(payload, "effective_from"), "effective_from")
        payload["_recorded_at"] = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            body = org.upsert_rider(conn, payload)
        return 200, body

    # ------------------------------------------------------------------ #05 规则发布
    @_endpoint
    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_effective_from"] = canon_str(_require(payload, "effective_from"), "effective_from")
        payload["_effective_to"] = optional_canon(payload.get("effective_to"), "effective_to")
        payload["_published_at"] = (
            optional_canon(payload.get("published_at"), "published_at") or payload["_effective_from"]
        )
        with self.db.transaction() as conn:
            body = rule_repo.publish(conn, payload)
        return 200, body

    # ------------------------------------------------------------------ #06 命中规则
    @_endpoint
    def get_active_rule(self, query: dict) -> tuple[int, dict]:
        country = _str_field(query, "country")
        at = optional_canon(query.get("at"), "at") or now_iso()
        as_of = optional_canon(query.get("as_of"), "as_of")
        with self.db.transaction(immediate=False) as conn:
            row = rule_repo.resolve(conn, country.upper(), at, as_of)
            if row is None:
                raise not_found(f"国家 {country} 在 {at} 无命中规则", "RULE_NOT_FOUND")
            body = {
                "ok": True,
                "rule_id": row["rule_id"],
                "country": row["country"],
                "settlement_currency": row["settlement_currency"],
                "currency_decimals": int(row["currency_decimals"]),
                "tax_mode": row["tax_mode"],
            }
        return 200, body

    # ------------------------------------------------------------------ #07 创建订单
    @_endpoint
    def create_order(self, payload: dict) -> tuple[int, dict]:
        order_id = _str_field(payload, "order_id")
        event_id = _str_field(payload, "event_id", required=False)
        country = _str_field(payload, "country").upper()
        store_id = _str_field(payload, "store_id")
        rider_id = _str_field(payload, "rider_id", required=False)
        ordered_at = canon_str(_require(payload, "ordered_at"), "ordered_at")
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        lines = payload.get("lines") or []
        if not isinstance(lines, list):
            raise bad_request("lines 必须是数组")
        delivery = payload.get("delivery_pricing") or {}
        if not isinstance(delivery, dict):
            raise bad_request("delivery_pricing 必须是对象")
        raw_coupons = payload.get("coupons") or []
        if not isinstance(raw_coupons, list):
            raise bad_request("coupons 必须是数组")
        fx_raw = payload.get("fx_rate")
        order_currency = (payload.get("order_currency") or "").strip().upper()
        order_customer_paid = parse_amount(payload.get("customer_paid"), "customer_paid")
        tax_charged = payload.get("tax_charged")

        with self.db.transaction() as conn:
            existing = order_repo.find(conn, order_id)
            if existing is not None or order_repo.event_seen(conn, event_id):
                status = existing["status"] if existing is not None else "CREATED"
                return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": status}

            rule_row = rule_repo.resolve(conn, country, ordered_at, recorded_at)
            if rule_row is None:
                # 规则可能晚于订单入账才发布：放宽知晓时点兜底一次
                rule_row = rule_repo.resolve(conn, country, ordered_at, None)
            if rule_row is None:
                raise not_found(f"国家 {country} 在 {ordered_at} 无可用清结算规则", "RULE_NOT_FOUND")
            rule = rule_repo.to_view(rule_row)

            # 跨境订单：未显式传 fx_rate 时按不晚于下单日的最新中间牌价锁定折算
            if fx_raw is not None and str(fx_raw).strip() != "":
                fx = parse_amount(fx_raw, "fx_rate")
            else:
                fx = ONE
                if order_currency and order_currency != rule.settlement_currency:
                    locked = fx_module.conversion_rate(
                        conn, order_currency, rule.settlement_currency,
                        ordered_at[:10], recorded_at,
                    )
                    if locked is None:
                        raise conflict(
                            f"未配置 {order_currency}/{rule.settlement_currency} 在 "
                            f"{ordered_at[:10]} 的牌价，无法锁定结算汇率",
                            "FX_RATE_NOT_FOUND",
                        )
                    fx = locked
            if fx <= ZERO:
                raise invalid_amount("fx_rate 必须为正")

            store_status = org.resolve_store_status(conn, store_id, ordered_at, recorded_at)
            if store_status != "ACTIVE":
                raise conflict(
                    f"门店 {store_id} 在 {ordered_at} 状态为 {store_status}，不可接新单",
                    "STORE_NOT_ACCEPTING",
                )

            chain = org.parent_chain(conn, store_id, ordered_at, recorded_at) or []
            merchant_id = _node_of_type(conn, chain, "MERCHANT", ordered_at, recorded_at)
            agent_id = _node_of_type(conn, chain, "AGENT", ordered_at, recorded_at)
            rider_row = org.resolve_rider(conn, rider_id, ordered_at, recorded_at) if rider_id else None
            tier = rider_row["tier"] if rider_row is not None else "STANDARD"

            customer_paid = (
                quantize(multiply(order_customer_paid, fx), rule.decimals)
                if fx != ONE else quantize(order_customer_paid, rule.decimals)
            )

            # 券解析 + 预算扣减：校验与扣减在同一写事务内，高并发抢单也不会把预算扣穿
            goods_gross = pricing.line_gross_total(lines, rule, fx)
            specs = campaigns.resolve_coupons(
                conn, raw_coupons, ordered_at, rule.settlement_currency, goods_gross, rule.decimals
            )
            # 金额合法性必须在下单时就拒绝（负数/非数字/数量非正），不能拖到结算才暴露
            pricing.compute_financials(lines, delivery, rule, fx, tax_charged, tier, specs)
            campaigns.consume(conn, order_id, specs, recorded_at, rule.decimals)

            order_repo.insert(conn, {
                "order_id": order_id,
                "event_id": event_id,
                "channel": payload.get("channel"),
                "country": country,
                "store_id": store_id,
                "rider_id": rider_id,
                "order_currency": order_currency or rule.settlement_currency,
                "settlement_currency": rule.settlement_currency,
                "fx_rate": str(fx),
                "customer_paid": str(customer_paid),
                "order_customer_paid": str(order_customer_paid),
                "lines_json": json.dumps(lines, ensure_ascii=False),
                "coupons_json": json.dumps(refund_repo.specs_to_json(specs), ensure_ascii=False),
                "delivery_json": json.dumps(delivery, ensure_ascii=False),
                "tax_charged": None if tax_charged is None else str(tax_charged),
                "ordered_at": ordered_at,
                "recorded_at": recorded_at,
                "status": "CREATED",
                "rule_id": rule.rule_id,
                "merchant_id": merchant_id,
                "agent_id": agent_id,
                "rider_agent_id": rider_row["agent_id"] if rider_row is not None else None,
                "funds_stage": "NONE",
            })
            check_stage_fault("FAIL_MID_CREATE")
            order_repo.mark_event(conn, event_id, "orders/create", order_id, recorded_at)

            body = {"ok": True, "order_id": order_id, "duplicate": False, "status": "CREATED"}
            for staged in order_repo.take_staged(conn, order_id, LIFECYCLE_EVENTS):
                order = order_repo.find(conn, order_id)
                if order is None or order["status"] != "CREATED":
                    continue
                staged_payload = order_repo.staged_payload(staged)
                staged_recorded = (
                    optional_canon(staged_payload.get("recorded_at"), "recorded_at")
                    or staged["recorded_at"] or recorded_at
                )
                try:
                    merged = self._settle(conn, order, staged["event_type"], staged_payload, staged_recorded)
                except ApiError:
                    continue  # 与已结算状态冲突的迟到事件直接丢弃
                order_repo.mark_event(conn, staged["event_id"], "orders/staged", order_id, staged_recorded)
                body["status"] = merged["status"]
            return 200, body

    # ------------------------------------------------------------------ #08/#09 完单与取消
    @_endpoint
    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self._lifecycle(order_id, payload, "COMPLETE")

    @_endpoint
    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self._lifecycle(order_id, payload, "CANCEL")

    def _lifecycle(self, order_id: str, payload: dict, event_type: str) -> tuple[int, dict]:
        is_complete = event_type == "COMPLETE"
        event_id = _str_field(payload, "event_id", required=False)
        time_field = "completed_at" if is_complete else "cancelled_at"
        canon_str(_require(payload, time_field), time_field)
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        if not is_complete:
            stage = _str_field(payload, "stage").upper()
            fault_party = _str_field(payload, "fault_party").upper()
            if stage not in pricing.CANCEL_STAGES:
                raise bad_request(f"stage 非法: {stage!r}")
            if fault_party not in pricing.FAULT_PARTIES:
                raise bad_request(f"fault_party 非法: {fault_party!r}")

        with self.db.transaction() as conn:
            order = order_repo.find(conn, order_id)
            if order is None:
                if event_id and order_repo.event_seen(conn, event_id):
                    return 202, {"ok": True, "order_id": order_id, "duplicate": True,
                                 "status": "PENDING_CREATE"}
                # 乱序：complete/cancel 先于 create 到达，先暂存不丢单
                order_repo.stage_event(conn, order_id, event_type, payload, recorded_at)
                order_repo.mark_event(conn, event_id, f"orders/{event_type.lower()}", order_id, recorded_at)
                return 202, {"ok": True, "order_id": order_id, "duplicate": False,
                             "status": "PENDING_CREATE"}

            if order["status"] == "COMPLETED":
                if is_complete:
                    return 200, {**self._settled_body(order), "duplicate": True}
                raise conflict("订单已完单，不可再取消", "ORDER_ALREADY_COMPLETED")
            if order["status"] == "CANCELLED":
                if not is_complete:
                    return 200, {**self._settled_body(order), "duplicate": True}
                raise conflict("订单已取消，不可再完单", "ORDER_ALREADY_CANCELLED")

            body = self._settle(conn, order, event_type, payload, recorded_at)
            order_repo.mark_event(conn, event_id, f"orders/{event_type.lower()}", order_id, recorded_at)
            return 200, {**body, "duplicate": False}

    def _settled_body(self, order) -> dict:
        return {
            "ok": True,
            "order_id": order["order_id"],
            "status": order["status"],
            "settlement_currency": order["settlement_currency"],
            "splits": json.loads(order["splits_json"] or "{}"),
        }

    def _settle(self, conn, order, event_type: str, payload: dict, recorded_at: str) -> dict:
        """结算主链路：算钱 → 落订单状态 → 记五方分录 → 实体资金池入账 → 汇合暂存退款。"""
        is_complete = event_type == "COMPLETE"
        time_field = "completed_at" if is_complete else "cancelled_at"
        occurred_at = canon_str(_require(payload, time_field), time_field)

        rule = self._rule_for_order(conn, order)
        decimals = rule.decimals
        currency = rule.settlement_currency
        period = period_of(occurred_at)

        # 专属协议优先：门店协议 > 商家协议 > 国家规则
        tiers, delay_days, contract_id = contracts.resolve_terms(
            conn, rule, order["store_id"], order["merchant_id"],
            order["ordered_at"], order["recorded_at"],
        )

        rider_id = _str_field(payload, "rider_id", required=False) or order["rider_id"]
        rider_row = org.resolve_rider(conn, rider_id, occurred_at, recorded_at) if rider_id else None
        tier = rider_row["tier"] if rider_row is not None else "STANDARD"

        lines = json.loads(order["lines_json"] or "[]")
        delivery = json.loads(order["delivery_json"] or "{}")
        fx = parse_amount(order["fx_rate"] or "1", "fx_rate")
        coupons = refund_repo.coupon_specs_from_json(json.loads(order["coupons_json"] or "[]"))
        fin = pricing.compute_financials(lines, delivery, rule, fx, order["tax_charged"], tier, coupons)

        prior_gmv = ledger.merchant_gmv(conn, order["merchant_id"], period, currency)
        if is_complete:
            split = pricing.split_completion(
                fin, parse_amount(order["customer_paid"], "customer_paid"), prior_gmv, tiers
            )
            entry_type = "SETTLEMENT"
            explanation = "Order completion settlement"
            new_status = "COMPLETED"
        else:
            split = pricing.split_cancellation(
                fin,
                _str_field(payload, "stage"),
                _str_field(payload, "fault_party"),
                prior_gmv,
                tiers,
            )
            entry_type = "CANCELLATION"
            explanation = "Order cancellation settlement"
            new_status = "CANCELLED"

        splits = split.to_dict(decimals)
        order_repo.update_fields(conn, order["order_id"], {
            "status": new_status,
            "period": period,
            "occurred_at": occurred_at,
            "settled_recorded_at": recorded_at,
            "rider_id": rider_id,
            "rider_tier": tier,
            "contract_id": contract_id,
            "rider_agent_id": rider_row["agent_id"] if rider_row is not None else order["rider_agent_id"],
            "goods_gross": str(fin.goods_gross),
            "goods_net": str(fin.goods_net),
            "tax_amount": str(fin.tax_total),
            "delivery_fee": str(fin.customer_delivery_fee),
            "tax_breakdown_json": json.dumps(
                {k: fmt(v, decimals) for k, v in split.tax_breakdown.items()}, ensure_ascii=False
            ),
            "splits_json": json.dumps(splits, ensure_ascii=False),
            "detail_json": json.dumps(split.detail, ensure_ascii=False, default=str),
            "cancel_stage": None if is_complete else (payload.get("stage") or "").upper() or None,
            "cancel_fault": None if is_complete else (payload.get("fault_party") or "").upper() or None,
            "due_date": add_days(occurred_at, delay_days),
            "funds_stage": "PENDING",
        })
        check_stage_fault("FAIL_MID_SETTLEMENT")

        entry_id = ledger.post_entry(
            conn,
            order_id=order["order_id"],
            entry_type=entry_type,
            period=period,
            currency=currency,
            merchant_id=order["merchant_id"],
            agent_id=order["agent_id"],
            rider_id=rider_id,
            merchant_delta=split.merchant_net,
            platform_delta=split.platform_net,
            agent_delta=split.agent_net,
            rider_delta=split.rider_net,
            tax_delta=split.tax_amount,
            customer_cash_delta=split.customer_paid,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            explanation=explanation,
        )
        check_stage_fault("FAIL_AFTER_LEDGER")

        for entity_id, delta in (
            (order["merchant_id"], split.merchant_net),
            (order["agent_id"], split.agent_net),
            (rider_id, split.rider_net),
        ):
            ledger.apply_entity_delta(
                conn, entity_id, currency, delta, order["order_id"], entry_id, occurred_at, recorded_at
            )

        if is_complete:
            ledger.add_merchant_gmv(conn, order["merchant_id"], period, currency, fin.goods_net, recorded_at)
        elif split.detail.get("scenario") == "CANCEL_FULL_REFUND":
            # 全额无责取消：券退回可用状态，活动预算同步退还
            campaigns.refund_usage(conn, order["order_id"], recorded_at)

        # 没有任何在途资金（全额退款 / 纯债务冲抵）时无需等待释放
        has_pending = conn.execute(
            """SELECT 1 FROM pending_allocations
               WHERE order_id = ? AND released = 0 AND amount != '0' LIMIT 1""",
            (order["order_id"],),
        ).fetchone() is not None
        if not has_pending:
            order_repo.update_fields(conn, order["order_id"], {"funds_stage": "RELEASED"})

        if is_complete:
            self._apply_staged_refunds(conn, order["order_id"], rule, recorded_at)

        return {
            "ok": True,
            "order_id": order["order_id"],
            "status": new_status,
            "settlement_currency": currency,
            "splits": splits,
        }

    def _apply_staged_refunds(self, conn, order_id: str, rule, fallback_recorded: str) -> None:
        """完单落账后，依序回冲早于完单到达的暂存退款。"""
        for staged in order_repo.take_staged(conn, order_id, ["REFUND"]):
            order = order_repo.find(conn, order_id)
            if order is None or order["status"] != "COMPLETED":
                return
            payload = order_repo.staged_payload(staged)
            recorded = (
                optional_canon(payload.get("recorded_at"), "recorded_at")
                or staged["recorded_at"] or fallback_recorded
            )
            try:
                payload["_refunded_at"] = canon_str(
                    payload.get("refunded_at") or recorded, "refunded_at"
                )
                refund_repo.apply_refund(
                    conn, order, payload, recorded, rule, rule.decimals, rule.settlement_currency
                )
            except ApiError:
                continue  # 超退等与已结算状态冲突的迟到退款直接丢弃

    # ------------------------------------------------------------------ #10 担保释放
    @_endpoint
    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        release_id = _str_field(payload, "release_id")
        country = _str_field(payload, "country").upper()
        release_until = canon_str(_require(payload, "release_until"), "release_until")
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()

        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT released_count FROM releases WHERE release_id = ?", (release_id,)
            ).fetchone()
            if row is not None:
                return 200, {"ok": True, "release_id": release_id,
                             "released_orders_count": int(row["released_count"])}

            count = 0
            for due in ledger.pending_orders_due(conn, country, release_until):
                if ledger.release_order(conn, due["order_id"], release_until, recorded_at):
                    count += 1
                check_stage_fault("FAIL_MID_RELEASE")

            conn.execute(
                """INSERT INTO releases (release_id, country, release_until, recorded_at, released_count)
                   VALUES (?, ?, ?, ?, ?)""",
                (release_id, country, release_until, recorded_at, count),
            )
        return 200, {"ok": True, "release_id": release_id, "released_orders_count": count}

    # ------------------------------------------------------------------ #11 资金池余额
    @_endpoint
    def get_account_balance(self, entity_id: str, query: dict) -> tuple[int, dict]:
        as_of = optional_canon(query.get("as_of"), "as_of")
        currency = _str_field(query, "currency", required=False)
        with self.db.transaction(immediate=False) as conn:
            allowed = org.visibility_chain(conn, entity_id, as_of)
            if allowed is None:
                raise not_found(f"实体不存在: {entity_id}")
            actor = get_actor_id()
            if actor != "HQ" and actor not in allowed:
                raise forbidden()
            currency = (currency or self._guess_currency(conn, entity_id)).upper()
            decimals = self._decimals_for(conn, currency)
            body = ledger.account_balance(conn, entity_id, currency, decimals, as_of)
        return 200, body

    def _guess_currency(self, conn, entity_id: str) -> str:
        row = conn.execute(
            "SELECT currency FROM accounts WHERE entity_id = ? ORDER BY updated_at DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if row is not None:
            return row["currency"]
        node = org.resolve_node(conn, entity_id)
        country = node["country"] if node is not None else None
        if country is None:
            rider = org.resolve_rider(conn, entity_id)
            country = rider["country"] if rider is not None else None
        if country:
            rule_row = rule_repo.resolve(conn, country, now_iso(), None)
            if rule_row is not None:
                return rule_row["settlement_currency"]
        return DEFAULT_CURRENCY

    # ------------------------------------------------------------------ #12 订单拆解
    @_endpoint
    def explain_order(self, order_id: str, query: dict) -> tuple[int, dict]:
        as_of = optional_canon(query.get("as_of"), "as_of")
        with self.db.transaction(immediate=False) as conn:
            order = order_repo.find(conn, order_id)
            if order is None:
                raise not_found(f"订单不存在: {order_id}", "ORDER_NOT_FOUND")
            self._authorize_order(conn, order, as_of)

            rule_row = rule_repo.get_by_id(conn, order["rule_id"])
            decimals = int(rule_row["currency_decimals"]) if rule_row is not None else DEFAULT_DECIMALS
            currency = order["settlement_currency"] or (
                rule_row["settlement_currency"] if rule_row is not None else DEFAULT_CURRENCY
            )
            splits = (
                json.loads(order["splits_json"]) if order["splits_json"] else _zero_splits(decimals)
            )
            chain = org.parent_chain(conn, order["store_id"], as_of, as_of) or []
            body = {
                "ok": True,
                "order_id": order_id,
                "status": order["status"],
                "funds_stage": order["funds_stage"],
                "as_of": as_of,
                "settlement_currency": currency,
                "fx_rate_used": fmt(parse_amount(order["fx_rate"] or "1", "fx_rate"), 4),
                "rule_id_used": order["rule_id"],
                "attribution": {
                    "store_id": order["store_id"],
                    "merchant_id_at_occurrence": order["merchant_id"],
                    "agent_id_at_occurrence": order["agent_id"],
                    "current_merchant_id": _node_of_type(conn, chain, "MERCHANT", as_of, as_of),
                    "current_agent_id": _node_of_type(conn, chain, "AGENT", as_of, as_of),
                },
                "tax_breakdown": json.loads(order["tax_breakdown_json"] or "{}"),
                "net_splits": splits,
                "ledger_entries": [
                    ledger.entry_to_dict(row, decimals)
                    for row in ledger.entries_for_order(conn, order_id, as_of)
                ],
            }
        return 200, body

    def _authorize_order(self, conn, order, as_of: str | None) -> None:
        """订单可见性：门店上级链、承运骑手及其代理可看，其余一律 403。"""
        actor = get_actor_id()
        if actor == "HQ":
            return
        allowed: set[str] = set()
        chain = org.parent_chain(conn, order["store_id"], as_of, as_of)
        if chain:
            allowed.update(chain)
        rider_id = order["rider_id"]
        if rider_id:
            allowed.add(rider_id)
            rider = org.resolve_rider(conn, rider_id, as_of, as_of)
            if rider is not None and rider["agent_id"]:
                agent_chain = org.parent_chain(conn, rider["agent_id"], as_of, as_of)
                if agent_chain:
                    allowed.update(agent_chain)
        if actor not in allowed:
            raise forbidden()

    def _authorize_entity(self, conn, entity_id: str, as_of: str | None) -> None:
        allowed = org.visibility_chain(conn, entity_id, as_of)
        if allowed is None:
            raise not_found(f"实体不存在: {entity_id}")
        actor = get_actor_id()
        if actor != "HQ" and actor not in allowed:
            raise forbidden()

    # ------------------------------------------------------------------ #13 营销活动池
    @_endpoint
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_effective_from"] = canon_str(_require(payload, "effective_from"), "effective_from")
        payload["_effective_to"] = optional_canon(payload.get("effective_to"), "effective_to")
        payload["_recorded_at"] = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            decimals = self._decimals_for(conn, (payload.get("currency") or DEFAULT_CURRENCY).upper())
            body = campaigns.upsert_campaign(conn, payload, decimals)
        return 200, body

    # ------------------------------------------------------------------ #14 活动预算状态
    @_endpoint
    def get_campaign(self, campaign_id: str, query: dict) -> tuple[int, dict]:
        as_of = optional_canon(query.get("as_of"), "as_of")
        with self.db.transaction(immediate=False) as conn:
            row = campaigns.get_campaign(conn, campaign_id)
            if row is None:
                raise not_found(f"营销活动不存在: {campaign_id}", "CAMPAIGN_NOT_FOUND")
            decimals = self._decimals_for(conn, row["currency"] or DEFAULT_CURRENCY)
            body = campaigns.campaign_status(conn, campaign_id, as_of, decimals)
        return 200, body

    # ------------------------------------------------------------------ #15 发放绑定券
    @_endpoint
    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_expires_at"] = optional_canon(payload.get("expires_at"), "expires_at")
        payload["_recorded_at"] = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            body = campaigns.bind_coupon(conn, payload)
        return 200, body

    # ------------------------------------------------------------------ #16 专属协议覆盖
    @_endpoint
    def override_contract(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_effective_from"] = canon_str(_require(payload, "effective_from"), "effective_from")
        payload["_effective_to"] = optional_canon(payload.get("effective_to"), "effective_to")
        payload["_recorded_at"] = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            body = contracts.upsert(conn, payload)
        return 200, body

    # ------------------------------------------------------------------ #17 售后退款
    @_endpoint
    def create_refund(self, order_id: str, payload: dict) -> tuple[int, dict]:
        refund_id = _str_field(payload, "refund_id")
        event_id = _str_field(payload, "event_id", required=False)
        reason = _str_field(payload, "reason").upper()
        if reason not in refund_repo.REFUND_REASONS:
            raise bad_request(f"reason 非法: {reason!r}")
        payload = dict(payload)
        payload["_refunded_at"] = canon_str(_require(payload, "refunded_at"), "refunded_at")
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()

        with self.db.transaction() as conn:
            order = order_repo.find(conn, order_id)
            if order is None or order["status"] != "COMPLETED":
                if order is not None and order["status"] == "CANCELLED":
                    raise conflict("订单已取消，不可退款", "ORDER_CANCELLED")
                if event_id and order_repo.event_seen(conn, event_id):
                    return 202, {"ok": True, "refund_id": refund_id, "order_id": order_id,
                                 "duplicate": True, "status": "PENDING_ORDER"}
                # 乱序：退款早于建单/完单到达，先暂存，完单落账后自动依序回冲
                order_repo.stage_event(conn, order_id, "REFUND", payload, recorded_at)
                order_repo.mark_event(conn, event_id, "orders/refunds", order_id, recorded_at)
                return 202, {"ok": True, "refund_id": refund_id, "order_id": order_id,
                             "duplicate": False, "status": "PENDING_ORDER"}

            rule = self._rule_for_order(conn, order)
            body = refund_repo.apply_refund(
                conn, order, payload, recorded_at, rule, rule.decimals, rule.settlement_currency
            )
            order_repo.mark_event(conn, event_id, "orders/refunds", order_id, recorded_at)
        return 200, body

    # ------------------------------------------------------------------ #18 退款列表
    @_endpoint
    def list_refunds(self, order_id: str, query: dict) -> tuple[int, dict]:
        as_of = optional_canon(query.get("as_of"), "as_of")
        with self.db.transaction(immediate=False) as conn:
            order = order_repo.find(conn, order_id)
            if order is None:
                raise not_found(f"订单不存在: {order_id}", "ORDER_NOT_FOUND")
            self._authorize_order(conn, order, as_of)
            rule_row = rule_repo.get_by_id(conn, order["rule_id"])
            decimals = int(rule_row["currency_decimals"]) if rule_row is not None else DEFAULT_DECIMALS
            body = refund_repo.list_refunds(conn, order_id, as_of, decimals)
        return 200, body

    # ------------------------------------------------------------------ #19 追加骑手补贴
    @_endpoint
    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_occurred_at"] = canon_str(_require(payload, "occurred_at"), "occurred_at")
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            order = order_repo.find(conn, order_id)
            if order is None:
                raise not_found(f"订单不存在: {order_id}", "ORDER_NOT_FOUND")
            if order["status"] != "COMPLETED":
                raise conflict("仅已完单订单可追加骑手补贴", "ORDER_NOT_COMPLETED")
            rule = self._rule_for_order(conn, order)
            body = refund_repo.apply_delivery_adjustment(
                conn, order, payload, recorded_at, rule.decimals, rule.settlement_currency
            )
        return 200, body

    # ------------------------------------------------------------------ #20 立案冻结
    @_endpoint
    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_opened_at"] = canon_str(_require(payload, "opened_at"), "opened_at")
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            decimals = self._decimals_for(conn, (payload.get("currency") or DEFAULT_CURRENCY).upper())
            body = risk.open_dispute(conn, payload, recorded_at, decimals)
        return 200, body

    # ------------------------------------------------------------------ #21 仲裁结案
    @_endpoint
    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_occurred_at"] = canon_str(_require(payload, "occurred_at"), "occurred_at")
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT currency FROM disputes WHERE dispute_id = ?", (dispute_id,)
            ).fetchone()
            if row is None:
                raise not_found(f"争议不存在: {dispute_id}", "DISPUTE_NOT_FOUND")
            decimals = self._decimals_for(conn, row["currency"] or DEFAULT_CURRENCY)
            body = risk.resolve_dispute(conn, dispute_id, payload, recorded_at, decimals)
        return 200, body

    # ------------------------------------------------------------------ #22 争议详情
    @_endpoint
    def get_dispute(self, dispute_id: str, query: dict) -> tuple[int, dict]:
        as_of = optional_canon(query.get("as_of"), "as_of")
        with self.db.transaction(immediate=False) as conn:
            row = conn.execute(
                "SELECT merchant_id, currency FROM disputes WHERE dispute_id = ?", (dispute_id,)
            ).fetchone()
            if row is None:
                raise not_found(f"争议不存在: {dispute_id}", "DISPUTE_NOT_FOUND")
            self._authorize_entity(conn, row["merchant_id"], as_of)
            decimals = self._decimals_for(conn, row["currency"] or DEFAULT_CURRENCY)
            body = risk.get_dispute(conn, dispute_id, as_of, decimals)
        return 200, body

    # ------------------------------------------------------------------ #23 增值服务费
    @_endpoint
    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_occurred_at"] = canon_str(_require(payload, "occurred_at"), "occurred_at")
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            decimals = self._decimals_for(conn, (payload.get("currency") or DEFAULT_CURRENCY).upper())
            body = risk.charge_value_added(conn, payload, recorded_at, decimals)
        return 200, body

    # ------------------------------------------------------------------ #24 欠款追偿
    @_endpoint
    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            decimals = self._decimals_for(conn, (payload.get("currency") or DEFAULT_CURRENCY).upper())
            body = risk.clawback(conn, payload, recorded_at, decimals)
        return 200, body

    # ------------------------------------------------------------------ #25 月度阶梯清算
    @_endpoint
    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_settled_at"] = canon_str(_require(payload, "settled_at"), "settled_at")
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            body = periods.settle_brackets(
                conn, payload, recorded_at, lambda ccy: self._decimals_for(conn, ccy)
            )
        return 200, body

    # ------------------------------------------------------------------ #26 组织账本
    @_endpoint
    def get_org_ledger(self, org_id: str, query: dict) -> tuple[int, dict]:
        as_of = optional_canon(query.get("as_of"), "as_of")
        query = dict(query)
        query["_as_of"] = as_of
        with self.db.transaction(immediate=False) as conn:
            chain = org.parent_chain(conn, org_id, as_of, as_of)
            if chain is None:
                raise not_found(f"组织节点不存在: {org_id}")
            actor = get_actor_id()
            if actor != "HQ" and actor not in chain:
                raise forbidden()
            body = reports.org_ledger(conn, org_id, query, lambda ccy: self._decimals_for(conn, ccy))
        return 200, body

    # ------------------------------------------------------------------ #27 骑手对账单
    @_endpoint
    def get_rider_statement(self, rider_id: str, query: dict) -> tuple[int, dict]:
        as_of = optional_canon(query.get("as_of"), "as_of")
        query = dict(query)
        query["_as_of"] = as_of
        with self.db.transaction(immediate=False) as conn:
            self._authorize_entity(conn, rider_id, as_of)
            body = reports.rider_statement(conn, rider_id, query, lambda ccy: self._decimals_for(conn, ccy))
        return 200, body

    # ------------------------------------------------------------------ #29 汇率牌价
    @_endpoint
    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        raw_date = (payload.get("effective_date") or "").strip()
        if not raw_date:
            raise bad_request("effective_date 缺失")
        payload["_effective_date"] = raw_date[:10]
        payload["_recorded_at"] = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            body = fx_module.upsert_rate(conn, payload)
        return 200, body

    # ------------------------------------------------------------------ #30 汇率报价
    @_endpoint
    def get_fx_quote(self, query: dict) -> tuple[int, dict]:
        base = _str_field(query, "base")
        quote_ccy = _str_field(query, "quote")
        date = (_str_field(query, "date") or now_iso())[:10]
        as_of = optional_canon(query.get("as_of"), "as_of")
        with self.db.transaction(immediate=False) as conn:
            body = fx_module.quote(conn, base, quote_ccy, date, as_of)
        return 200, body

    # ------------------------------------------------------------------ #31 门店过户
    @_endpoint
    def transfer_store(self, store_id: str, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_effective_from"] = canon_str(_require(payload, "effective_from"), "effective_from")
        payload["_recorded_at"] = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            body = transfers.transfer_store(conn, store_id, payload)
        return 200, body

    # ------------------------------------------------------------------ #32 提现申请
    @_endpoint
    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_requested_at"] = canon_str(_require(payload, "requested_at"), "requested_at")
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            body = withdrawals.request_withdrawal(
                conn, payload, recorded_at, lambda ccy: self._decimals_for(conn, ccy)
            )
        return 200, body

    # ------------------------------------------------------------------ #33 银行水单对账
    @_endpoint
    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        for statement in payload.get("statements") or []:
            if isinstance(statement, dict):
                statement["_paid_at"] = canon_str(
                    statement.get("paid_at") or recorded_at, "paid_at"
                )
        with self.db.transaction() as conn:
            body = withdrawals.import_statements(
                conn, payload, recorded_at, lambda ccy: self._decimals_for(conn, ccy)
            )
        return 200, body

    # ------------------------------------------------------------------ #34 银行退汇
    @_endpoint
    def bank_return(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_returned_at"] = canon_str(_require(payload, "returned_at"), "returned_at")
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            body = withdrawals.bank_return(
                conn, payload, recorded_at, lambda ccy: self._decimals_for(conn, ccy)
            )
        return 200, body

    # ------------------------------------------------------------------ #35 期间关账
    @_endpoint
    def close_period(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_closed_at"] = canon_str(_require(payload, "closed_at"), "closed_at")
        with self.db.transaction() as conn:
            body = periods.close_period(conn, payload)
        return 200, body

    # ------------------------------------------------------------------ #36 期间状态
    @_endpoint
    def get_period_status(self, query: dict) -> tuple[int, dict]:
        country = _str_field(query, "country")
        as_of = optional_canon(query.get("as_of"), "as_of")
        with self.db.transaction(immediate=False) as conn:
            body = periods.period_status(conn, country, as_of)
        return 200, body

    # ------------------------------------------------------------------ #37 年度返点重算
    @_endpoint
    def recalculate_rebates(self, payload: dict) -> tuple[int, dict]:
        payload = dict(payload)
        payload["_recalculated_at"] = canon_str(
            _require(payload, "recalculated_at"), "recalculated_at"
        )
        recorded_at = optional_canon(payload.get("recorded_at"), "recorded_at") or now_iso()
        with self.db.transaction() as conn:
            body = periods.recalculate_rebates(
                conn, payload, recorded_at, lambda ccy: self._decimals_for(conn, ccy)
            )
        return 200, body

    # ------------------------------------------------------------------ #38 审计快照
    @_endpoint
    def audit_snapshot(self, query: dict) -> tuple[int, dict]:
        actor = get_actor_id()
        if actor != "HQ":
            raise forbidden("审计快照仅限总部调用")
        as_of = optional_canon(query.get("as_of"), "as_of")
        with self.db.transaction(immediate=False) as conn:
            body = audit.snapshot(conn, as_of, lambda ccy: self._decimals_for(conn, ccy))
        return 200, body

    # ------------------------------------------------------------------ #28 税票预览
    @_endpoint
    def get_invoice_preview(self, merchant_id: str, query: dict) -> tuple[int, dict]:
        as_of = optional_canon(query.get("as_of"), "as_of")
        query = dict(query)
        query["_as_of"] = as_of
        with self.db.transaction(immediate=False) as conn:
            self._authorize_entity(conn, merchant_id, as_of)
            body = reports.invoice_preview(
                conn, merchant_id, query, lambda ccy: self._decimals_for(conn, ccy)
            )
        return 200, body
