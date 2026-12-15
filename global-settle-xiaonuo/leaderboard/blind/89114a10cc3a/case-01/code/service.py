# -*- coding: utf-8 -*-
"""业务服务门面：组织/规则/订单/分账/资金池 12 个 Round-1 接口的编排实现。

事务纪律：每个写接口一个 BEGIN IMMEDIATE 原子事务，多步写入中途任何异常
（含 X-Fault-After-Writes / X-Fault-Inject 注入）整体 ROLLBACK 并返回 500。
金额算术全部走 Decimal（money.py），SQLite 仅持久化定点字符串。
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from common import ApiError, PLATFORM_ENTITY, json_dumps, json_loads, now_iso
from db import DatabaseManager, check_stage_fault, get_fault_stage
from money import MoneyError, allocate_proportional, iso_z, parse_iso, parse_money, period_of, q, qd
from repository import Repository
from settlement import (cancellation_split, completion_split, compute_lines,
                        marginal_commission, normalize_coupons)
from service_r2 import R2Features
from service_r3 import R3Features

NODE_TYPES = ("HQ", "AGENT", "MERCHANT", "STORE")
RIDER_TIERS = ("STANDARD", "GOLD", "NEWBIE")
STORE_STATUSES = ("ACTIVE", "PAUSED", "CLOSED")
TAX_MODES = ("INCLUSIVE", "EXCLUSIVE")
CANCEL_STAGES = ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP")
FAULT_PARTIES = ("CUSTOMER", "MERCHANT", "PLATFORM")


class SettlementApplication(R2Features, R3Features):
    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.repo = Repository(db_manager)
        self.init_schema()

    # -------------------- schema --------------------
    def init_schema(self) -> None:
        """幂等建表 + 在线平滑迁移（绝不删表清空已有线上数据）。"""
        self.repo.init_schema()

    def reset(self) -> dict:
        self.db.reset_database()
        self.repo.init_schema()
        return {"ok": True, "reset": True}

    # =====================================================================
    # #01 组织节点注册与变更
    # =====================================================================
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        node_id = payload.get("node_id")
        node_type = payload.get("node_type")
        if not node_id or node_type not in NODE_TYPES:
            raise ApiError(400, "INVALID_REQUEST", detail="node_id/node_type 非法")
        if node_type != "HQ" and not payload.get("parent_id"):
            raise ApiError(400, "INVALID_REQUEST", detail="非 HQ 节点必须提供 parent_id")
        try:
            effective_from = parse_iso(payload.get("effective_from"))
            recorded_at = parse_iso(payload.get("recorded_at")) or parse_iso(payload.get("effective_from"))
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        if effective_from is None:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 effective_from")

        change_id = payload.get("change_id") or f"ORG_{node_id}"
        event_key = f"org_upsert:{change_id}"
        response = {
            "ok": True,
            "node_id": node_id,
            "node_type": node_type,
            "parent_id": payload.get("parent_id"),
            "effective_from": payload.get("effective_from"),
        }
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, event_key)
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}
            self.repo.insert_org_version(conn, {
                "node_id": node_id,
                "node_type": node_type,
                "parent_id": payload.get("parent_id"),
                "country": payload.get("country"),
                "effective_from": payload.get("effective_from"),
                "recorded_at": iso_z(recorded_at),
                "metadata": payload.get("metadata"),
                "change_id": change_id,
            })
            self.repo.record_event(conn, event_key, "org_upsert", response, now_iso())
        return 200, response

    # =====================================================================
    # #02 组织子树查询
    # =====================================================================
    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = parse_iso(query.get("as_of"))
        as_of_iso = iso_z(as_of) if as_of else None
        with self.db.transaction(immediate=False) as conn:
            snapshot = self.repo.get_org_snapshot(conn, as_of_iso)
            if org_id not in snapshot:
                raise ApiError(404, "NOT_FOUND", detail=f"组织节点不存在: {org_id}")
            actor = self._actor()
            if not self.repo.can_view(snapshot, actor, org_id):
                raise ApiError(403, "FORBIDDEN")
            children = sorted(
                (nid for nid, row in snapshot.items() if row.get("parent_id") == org_id),
            )

            def node_view(nid: str) -> dict:
                row = snapshot[nid]
                kids = sorted(k for k, r in snapshot.items() if r.get("parent_id") == nid)
                return {
                    "node_id": nid,
                    "node_type": row["node_type"],
                    "parent_id": row.get("parent_id"),
                    "country": row.get("country"),
                    "children": [node_view(k) for k in kids],
                }

            descendants = [n for n in self.repo.subtree(snapshot, org_id) if n != org_id]
            body = {
                "ok": True,
                "org_id": org_id,
                "node_type": snapshot[org_id]["node_type"],
                "descendant_ids": descendants,
                "children": [node_view(k) for k in children],
            }
            if as_of_iso:
                body["as_of"] = query.get("as_of")
        return 200, body

    # =====================================================================
    # #03 门店营业状态变更
    # =====================================================================
    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        status = payload.get("status")
        if status not in STORE_STATUSES:
            raise ApiError(400, "INVALID_REQUEST", detail=f"非法门店状态 {status!r}")
        event_id = payload.get("event_id") or f"ST_EVT_{store_id}:{status}:{payload.get('effective_from')}"
        try:
            effective_from = parse_iso(payload.get("effective_from"))
            recorded_at = parse_iso(payload.get("recorded_at")) or parse_iso(payload.get("effective_from"))
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        if effective_from is None:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 effective_from")

        response = {"ok": True, "store_id": store_id, "status": status}
        with self.db.transaction() as conn:
            if self.repo.store_status_event_exists(conn, event_id):
                return 200, response
            self.repo.insert_store_status(
                conn, event_id, store_id, status, payload.get("reason"),
                iso_z(effective_from), iso_z(recorded_at or effective_from),
            )
        return 200, response

    # =====================================================================
    # #04 骑手档案注册与更新
    # =====================================================================
    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        rider_id = payload.get("rider_id")
        agent_id = payload.get("agent_id")
        if not rider_id or not agent_id:
            raise ApiError(400, "INVALID_REQUEST", detail="rider_id/agent_id 必填")
        tier = payload.get("tier") or "STANDARD"
        if tier not in RIDER_TIERS:
            raise ApiError(400, "INVALID_REQUEST", detail=f"非法骑手档位 {tier!r}")
        try:
            effective_from = parse_iso(payload.get("effective_from"))
            recorded_at = parse_iso(payload.get("recorded_at")) or parse_iso(payload.get("effective_from"))
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        response = {"ok": True, "rider_id": rider_id, "agent_id": agent_id, "tier": tier}
        with self.db.transaction() as conn:
            self.repo.upsert_rider(
                conn, rider_id, agent_id, payload.get("country"), tier,
                iso_z(effective_from) if effective_from else None,
                iso_z(recorded_at) if recorded_at else None,
            )
        return 200, response

    # =====================================================================
    # #05 国家清结算规则发布
    # =====================================================================
    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        rule_id = payload.get("rule_id")
        country = payload.get("country")
        if not rule_id or not country:
            raise ApiError(400, "INVALID_REQUEST", detail="rule_id/country 必填")
        tax_mode = payload.get("tax_mode")
        if tax_mode not in TAX_MODES:
            raise ApiError(400, "INVALID_REQUEST", detail=f"非法税制 {tax_mode!r}")
        try:
            decimals = int(payload.get("currency_decimals", 2))
            default_rate = payload.get("default_tax_rate", payload.get("tax_rate", "0"))
            cat_rates = {k: str(v) for k, v in (payload.get("category_tax_rates") or {}).items()}
            delay_days = int(payload.get("settlement_delay_days", 0))
            for k, v in cat_rates.items():
                parse_money(v, f"category_tax_rates.{k}")
            parse_money(default_rate, "default_tax_rate")
        except (ValueError, MoneyError) as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        rule = {
            "rule_id": rule_id,
            "country": country,
            "settlement_currency": payload.get("settlement_currency", ""),
            "currency_decimals": decimals,
            "effective_from": payload.get("effective_from") or now_iso(),
            "effective_to": payload.get("effective_to"),
            "published_at": payload.get("published_at") or payload.get("effective_from") or now_iso(),
            "tax_mode": tax_mode,
            "default_tax_rate": str(default_rate),
            "category_tax_rates": cat_rates,
            "settlement_delay_days": delay_days,
            "commission_tiers": payload.get("commission_tiers") or [],
            "annual_rebate_tiers": payload.get("annual_rebate_tiers") or [],
            "ext_config": payload.get("ext_config") or {},
        }
        with self.db.transaction() as conn:
            self.repo.upsert_rule(conn, rule)
        return 200, {"ok": True, "rule_id": rule_id}

    # =====================================================================
    # #06 查询当前命中规则
    # =====================================================================
    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        country = query.get("country")
        if not country:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 country 参数")
        at = parse_iso(query.get("at")) or parse_iso(query.get("as_of"))
        if at is None:
            from datetime import datetime, timezone
            at = datetime.now(timezone.utc)
        with self.db.transaction(immediate=False) as conn:
            row = self.repo.active_rule(conn, country, iso_z(at))
            if row is None:
                raise ApiError(404, "NOT_FOUND", detail=f"{country} 在该时点无生效规则")
            rule = self.repo.rule_from_row(row)
        return 200, {
            "ok": True,
            "rule_id": rule["rule_id"],
            "country": rule["country"],
            "settlement_currency": rule["settlement_currency"],
            "currency_decimals": rule["currency_decimals"],
            "tax_mode": rule["tax_mode"],
        }

    # =====================================================================
    # #07 创建订单（含乱序暂存汇合）
    # =====================================================================
    def create_order(self, payload: dict) -> tuple[int, dict]:
        order_id = payload.get("order_id")
        event_id = payload.get("event_id")
        if not order_id or not event_id:
            raise ApiError(400, "INVALID_REQUEST", detail="order_id/event_id 必填")
        try:
            ordered_at = parse_iso(payload.get("ordered_at"))
            recorded_at = parse_iso(payload.get("recorded_at")) or ordered_at
            parse_money(payload.get("customer_paid"), "customer_paid")
            if not isinstance(payload.get("lines"), list) or not payload.get("lines"):
                raise ApiError(400, "INVALID_AMOUNT", detail="订单必须包含商品行")
            if payload.get("delivery_pricing") is not None and not isinstance(payload.get("delivery_pricing"), dict):
                raise ApiError(400, "INVALID_REQUEST", detail="delivery_pricing 结构非法")
        except MoneyError as e:
            raise ApiError(400, "INVALID_AMOUNT", detail=str(e))
        if ordered_at is None:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 ordered_at")

        event_key = f"order_create:{event_id}"
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, event_key)
            if prev is not None:
                return 200, {**json_loads(prev["response_json"]), "duplicate": True}

            existing = self.repo.get_order(conn, order_id)
            if existing is not None:
                # 同单号重复推送：幂等返回现状，不再重复结算
                response = {"ok": True, "order_id": order_id, "duplicate": True,
                            "status": existing["status"]}
                self.repo.record_event(conn, event_key, "order_create", response, now_iso())
                return 200, response

            # 组织链校验：STORE → MERCHANT → AGENT
            snapshot = self.repo.get_org_snapshot(conn)
            store_row = snapshot.get(payload.get("store_id") or "")
            if store_row is None or store_row["node_type"] != "STORE":
                raise ApiError(404, "NOT_FOUND", detail=f"门店不存在: {payload.get('store_id')}")
            chain = self._org_chain(snapshot, payload["store_id"])
            if chain is None:
                raise ApiError(400, "INVALID_REQUEST", detail="门店组织链不完整（缺 MERCHANT/AGENT 上级）")

            # 营业状态拦截：PAUSED/CLOSED 且下单时刻在状态生效之后 → 拒单
            status_at = self.repo.store_status_at(conn, payload["store_id"], iso_z(ordered_at))
            if status_at in ("PAUSED", "CLOSED"):
                latest = self.repo.store_status_effective_from(conn, payload["store_id"], iso_z(ordered_at))
                if latest is None or iso_z(ordered_at) >= latest:
                    raise ApiError(409, "STORE_NOT_ACCEPTING",
                                   detail=f"门店当前状态 {status_at}，拒接新订单")

            # 联合营销券：展开绑定券、校验活动窗口/门槛/预算，并在事务内原子扣减预算
            normalized, consumed = self._prepare_coupons(conn, payload, iso_z(ordered_at))
            # 跨境订单汇率锁定：未显式传入时自动取不晚于下单日期的最新中间牌价
            locked_fx = None
            rule_row = self.repo.active_rule(conn, payload.get("country") or "", iso_z(ordered_at))
            if rule_row is not None:
                _rule = self.repo.rule_from_row(rule_row)
                if payload.get("order_currency") and _rule["settlement_currency"] \
                        and payload["order_currency"] != _rule["settlement_currency"] \
                        and payload.get("fx_rate") in (None, ""):
                    locked_fx = self._resolve_fx_for_order(
                        conn, payload["order_currency"], _rule["settlement_currency"],
                        iso_z(ordered_at))
            # 落库副本剥离 Decimal 比例元组（JSON 只存定点字符串）
            normalized_store = [{k: v for k, v in c.items() if k != "_ratios"} for c in normalized]
            payload = {**payload, "_normalized_coupons": normalized_store}
            if locked_fx is not None:
                payload = {**payload, "_locked_fx": str(locked_fx)}

            self.repo.insert_order(conn, {
                "order_id": order_id,
                "channel": payload.get("channel"),
                "country": payload.get("country"),
                "store_id": payload.get("store_id"),
                "rider_id": payload.get("rider_id"),
                "order_currency": payload.get("order_currency"),
                "payload_json": json_dumps(payload),
                "status": "CREATED",
                "ordered_at": iso_z(ordered_at),
                "recorded_at": iso_z(recorded_at or ordered_at),
                "campaign_consumed_json": json_dumps(consumed),
            })

            # 乱序汇合：处理先到的 complete/cancel 暂存事件
            final_status = self._drain_pending_events(conn, order_id)

            response = {"ok": True, "order_id": order_id, "duplicate": False,
                        "status": final_status or "CREATED"}
            self.repo.record_event(conn, event_key, "order_create", response, now_iso())
        return 200, response

    # =====================================================================
    # #08 完单履约结算
    # =====================================================================
    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = payload.get("event_id")
        if not event_id:
            raise ApiError(400, "INVALID_REQUEST", detail="event_id 必填")
        try:
            completed_at = parse_iso(payload.get("completed_at"))
            recorded_at = parse_iso(payload.get("recorded_at")) or completed_at
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        if completed_at is None:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 completed_at")

        event_key = f"order_complete:{event_id}"
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, event_key)
            if prev is not None:
                body = json_loads(prev["response_json"])
                body.setdefault("duplicate", True)
                body["duplicate"] = True
                status = 200 if body.get("status") == "COMPLETED" else \
                    (200 if body.get("status") == "PENDING_CREATE" else 200)
                return status, body

            order = self.repo.get_order(conn, order_id)
            if order is None:
                # 乱序暂存：complete 先于 create 到达
                self.repo.stage_order_event(conn, order_id, "COMPLETE", event_id, payload, iso_z(completed_at))
                resp = {"ok": True, "order_id": order_id, "duplicate": False,
                        "status": "PENDING_CREATE"}
                self.repo.record_event(conn, event_key, "order_complete", resp, now_iso())
                return 202, resp

            if order["status"] == "CANCELLED":
                raise ApiError(409, "ORDER_ALREADY_CANCELLED",
                               detail="订单已取消，不可再完单")
            if order["status"] == "COMPLETED":
                resp = {"ok": True, "order_id": order_id, "duplicate": True,
                        "status": "COMPLETED", "settlement_currency": order["settle_currency"],
                        "splits": json_loads(order["splits_json"] or "{}")}
                self.repo.record_event(conn, event_key, "order_complete", resp, now_iso())
                return 200, resp

            resp = self._settle_completion(conn, order, payload, iso_z(completed_at),
                                           iso_z(recorded_at or completed_at))
            self.repo.record_event(conn, event_key, "order_complete", resp, now_iso())
            # 完单落账后自动依序回冲乱序暂存的售后退款
            self._drain_pending_events(conn, order_id)
            return 200, resp

    # =====================================================================
    # #09 取消与违约餐损结算
    # =====================================================================
    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        stage = payload.get("stage")
        fault_party = payload.get("fault_party")
        if stage not in CANCEL_STAGES:
            raise ApiError(400, "INVALID_REQUEST", detail=f"非法取消阶段 {stage!r}")
        if fault_party not in FAULT_PARTIES:
            raise ApiError(400, "INVALID_REQUEST", detail=f"非法责任方 {fault_party!r}")
        event_id = payload.get("event_id")
        if not event_id:
            raise ApiError(400, "INVALID_REQUEST", detail="event_id 必填")
        try:
            cancelled_at = parse_iso(payload.get("cancelled_at"))
            recorded_at = parse_iso(payload.get("recorded_at")) or cancelled_at
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        if cancelled_at is None:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 cancelled_at")

        event_key = f"order_cancel:{event_id}"
        with self.db.transaction() as conn:
            prev = self.repo.get_processed_event(conn, event_key)
            if prev is not None:
                body = json_loads(prev["response_json"])
                body["duplicate"] = True
                return 200 if body.get("status") == "CANCELLED" else \
                    (200 if body.get("status") == "PENDING_CREATE" else 200), body

            order = self.repo.get_order(conn, order_id)
            if order is None:
                self.repo.stage_order_event(conn, order_id, "CANCEL", event_id, payload, iso_z(cancelled_at))
                resp = {"ok": True, "order_id": order_id, "duplicate": False,
                        "status": "PENDING_CREATE"}
                self.repo.record_event(conn, event_key, "order_cancel", resp, now_iso())
                return 202, resp

            if order["status"] == "COMPLETED":
                raise ApiError(409, "ORDER_ALREADY_COMPLETED",
                               detail="已完单订单不可再取消")
            if order["status"] == "CANCELLED":
                resp = {"ok": True, "order_id": order_id, "duplicate": True,
                        "status": "CANCELLED", "splits": json_loads(order["splits_json"] or "{}")}
                self.repo.record_event(conn, event_key, "order_cancel", resp, now_iso())
                return 200, resp

            resp = self._settle_cancellation(conn, order, payload, iso_z(cancelled_at),
                                             iso_z(recorded_at or cancelled_at), stage, fault_party)
            self.repo.record_event(conn, event_key, "order_cancel", resp, now_iso())
            return 200, resp

    # =====================================================================
    # #10 担保期满资金释放
    # =====================================================================
    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        release_id = payload.get("release_id")
        country = payload.get("country")
        if not release_id or not country:
            raise ApiError(400, "INVALID_REQUEST", detail="release_id/country 必填")
        try:
            release_until = parse_iso(payload.get("release_until"))
            recorded_at = parse_iso(payload.get("recorded_at")) or release_until
        except MoneyError as e:
            raise ApiError(400, "INVALID_REQUEST", detail=str(e))
        if release_until is None:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 release_until")
        until_iso = iso_z(release_until)

        with self.db.transaction() as conn:
            prev = self.repo.get_release(conn, release_id)
            if prev is not None:
                return 200, {"ok": True, "release_id": release_id,
                             "released_orders_count": int(prev["released_orders_count"])}

            released = 0
            for order in self.repo.release_candidates(conn, country, until_iso):
                entries = self.repo.ledger_for_order(conn, order["order_id"])
                if not entries:
                    continue
                e = entries[-1]
                ccy = e["currency"]
                for field, entity in (
                    ("merchant_delta", e["merchant_id"]),
                    ("agent_delta", e["agent_id"]),
                    ("rider_delta", e["rider_id"]),
                    ("platform_delta", PLATFORM_ENTITY),
                ):
                    val = parse_money(e[field] or "0")
                    if entity and val > 0:
                        self.repo.move_pending_to_settled(conn, entity, ccy, str(val))
                # R2：释放入账后自动优先冲抵该商家穿仓欠款
                self._auto_offset_debt(conn, e["merchant_id"], ccy)
                self.repo.update_order_settlement(conn, order["order_id"], {
                    "funds_stage": "RELEASED", "released": 1,
                })
                released += 1

            self.repo.record_release(conn, release_id, country, until_iso,
                                     iso_z(recorded_at or release_until), released)
        return 200, {"ok": True, "release_id": release_id, "released_orders_count": released}

    # =====================================================================
    # #11 实体多资金池账户查询
    # =====================================================================
    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        currency = query.get("currency")
        if not currency:
            raise ApiError(400, "INVALID_REQUEST", detail="缺少 currency 参数")
        with self.db.transaction(immediate=False) as conn:
            snapshot = self.repo.get_org_snapshot(conn)
            if not self._can_view_entity(conn, snapshot, self._actor(), entity_id):
                raise ApiError(403, "FORBIDDEN")
            row = self.repo.get_account(conn, entity_id, currency)
        pending = parse_money(row["pending_balance"] or "0") if row else Decimal("0")
        settled = parse_money(row["settled_balance"] or "0") if row else Decimal("0")
        debt = parse_money(row["debt_balance"] or "0") if row else Decimal("0")
        withdrawn = parse_money(row["withdrawn_total"] or "0") if row else Decimal("0")
        pend_wdr = parse_money(row["pending_withdrawal"] or "0") if row else Decimal("0")
        # 可用余额 = 已结余 − 冻结 − 穿仓欠款（提现在途为独立过渡科目，受理时已划走 settled）
        frozen = parse_money(row["frozen_balance"] or "0") if row else Decimal("0")
        available = max(Decimal("0"), settled - frozen - debt)
        available = qd(available, _decimals_of(currency))
        body = {
            "ok": True,
            "entity_id": entity_id,
            "currency": currency,
            "as_of": query.get("as_of"),
            "pending_balance": str(pending),
            "settled_balance": str(settled),
            "frozen_balance": str(parse_money(row["frozen_balance"] or "0") if row else Decimal("0")),
            "debt_balance": str(debt),
            "withdrawn_total": str(withdrawn),
            "pending_withdrawal": str(pend_wdr),
            "available_balance": str(available),
        }
        return 200, body

    # =====================================================================
    # #12 单笔订单拆解与账本解释
    # =====================================================================
    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.db.transaction(immediate=False) as conn:
            order = self.repo.get_order(conn, order_id)
            if order is None:
                raise ApiError(404, "NOT_FOUND", detail=f"订单不存在: {order_id}")
            snapshot = self.repo.get_org_snapshot(conn)
            if not self._can_view_order(conn, snapshot, self._actor(), order):
                raise ApiError(403, "FORBIDDEN")
            chain = self._org_chain(snapshot, order["store_id"]) or (None, None)
            entries = self.repo.ledger_for_order(conn, order_id)
            splits = json_loads(order["splits_json"] or "{}")
            breakdown = json_loads(order["tax_breakdown_json"] or "{}")
            currency = order["settle_currency"] or order["order_currency"]

        merchant_now, agent_now = chain
        net_splits = {
            "customer_paid": splits.get("customer_paid", "0"),
            "merchant_net": splits.get("merchant_net", "0"),
            "platform_net": splits.get("platform_net", "0"),
            "agent_net": splits.get("agent_net", "0"),
            "rider_net": splits.get("rider_net", "0"),
            "tax_amount": splits.get("tax_amount", "0"),
        }
        ledger_entries = []
        for e in entries:
            ledger_entries.append({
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
            })
        body = {
            "ok": True,
            "order_id": order_id,
            "status": order["status"],
            "funds_stage": order["funds_stage"],
            "as_of": query.get("as_of"),
            "settlement_currency": currency,
            "fx_rate_used": order["fx_rate_used"] or "1.0000",
            "rule_id_used": order["rule_id_used"],
            "attribution": {
                "store_id": order["store_id"],
                "merchant_id_at_occurrence": order["merchant_id"] or merchant_now,
                "agent_id_at_occurrence": order["agent_id"] or agent_now,
                "current_merchant_id": merchant_now,
                "current_agent_id": agent_now,
            },
            "tax_breakdown": breakdown,
            "net_splits": net_splits,
            "ledger_entries": ledger_entries,
        }
        return 200, body

    # =====================================================================
    # 内部：结算核心
    # =====================================================================
    def _settle_completion(self, conn, order, complete_payload: dict,
                           completed_at: str, recorded_at: str) -> dict:
        create_payload = json_loads(order["payload_json"])
        rule_row = self.repo.active_rule(conn, order["country"], completed_at)
        if rule_row is None:
            raise ApiError(404, "RULE_NOT_FOUND",
                           detail=f"{order['country']} 在完单时点无生效规则")
        rule = self.repo.rule_from_row(rule_row)
        decimals = rule["currency_decimals"]

        snapshot = self.repo.get_org_snapshot(conn)
        chain = self._org_chain(snapshot, order["store_id"])
        if chain is None:
            raise ApiError(400, "ORG_CHAIN_INCOMPLETE", detail="门店组织链不完整")
        merchant_id, agent_id = chain

        fx_raw = create_payload.get("fx_rate")
        if fx_raw in (None, "") and create_payload.get("_locked_fx"):
            fx_raw = create_payload.get("_locked_fx")
        fx = parse_money(fx_raw) if fx_raw not in (None, "") else Decimal("1")
        if fx <= 0:
            raise ApiError(400, "INVALID_AMOUNT", detail="fx_rate 必须为正数")

        rider_id = order["rider_id"]
        tier = "STANDARD"
        if rider_id:
            r = self.repo.get_rider(conn, rider_id)
            if r is not None:
                tier = r["tier"]

        customer_paid = qd(parse_money(create_payload.get("customer_paid"), "customer_paid") * fx, decimals)
        natural_period = period_of(parse_iso(completed_at))
        ledger_period = self._route_period(conn, order["country"], natural_period,
                                           completed_at, recorded_at)
        coupons = create_payload.get("_normalized_coupons") or []
        lines_info = compute_lines(create_payload, rule, fx, coupons=coupons)

        prior_gmv = parse_money(self.repo.prior_month_net_gmv(
            conn, merchant_id, natural_period, completed_at))

        tiers, delay_override = self._resolve_commission(
            conn, rule, order["store_id"], merchant_id, completed_at)
        splits, effective_gmv, pc_pure, ac_pure = completion_split(
            lines_info, prior_gmv, tiers, tier, rule.get("ext_config"), customer_paid,
        )

        # 中途故障注入点（事务内抛出即整体回滚）
        stage = get_fault_stage()
        if stage:
            check_stage_fault(stage)

        occurred = parse_iso(completed_at)
        delay = delay_override if delay_override is not None else int(rule["settlement_delay_days"])
        release_due = iso_z(occurred + timedelta(days=delay)) if occurred else None

        self.repo.insert_ledger_entry(conn, {
            "order_id": order["order_id"],
            "entry_type": "SETTLEMENT",
            "period": ledger_period,
            "currency": rule["settlement_currency"],
            "country": order["country"],
            "merchant_id": merchant_id,
            "agent_id": agent_id,
            "rider_id": rider_id,
            "merchant_delta": splits["merchant_net"],
            "platform_delta": splits["platform_net"],
            "agent_delta": splits["agent_net"],
            "rider_delta": splits["rider_net"],
            "tax_delta": splits["tax_amount"],
            "customer_cash_delta": splits["customer_paid"],
            "occurred_at": completed_at,
            "recorded_at": recorded_at,
            "explanation": "Order completion settlement",
        })
        self.repo.insert_commission_record(conn, {
            "order_id": order["order_id"], "merchant_id": merchant_id, "period": ledger_period,
            "currency": rule["settlement_currency"],
            "platform_commission": str(pc_pure), "agent_commission": str(ac_pure),
            "kind": "SETTLE", "occurred_at": completed_at, "recorded_at": recorded_at,
        })
        # 正向分成入担保池；负向（赔付）记债务
        self._apply_account_deltas(conn, splits, rule["settlement_currency"],
                                   merchant_id, agent_id, rider_id)
        self.repo.update_order_settlement(conn, order["order_id"], {
            "status": "COMPLETED",
            "completed_at": completed_at,
            "settle_at": completed_at,
            "settle_currency": rule["settlement_currency"],
            "fx_rate_used": q(fx, 4),
            "rule_id_used": rule["rule_id"],
            "period": natural_period,
            "funds_stage": "PENDING",
            "release_due": release_due,
            "goods_charged": str(lines_info["goods_charged"]),
            "goods_net": str(lines_info["goods_net"]),
            "tax_amount": splits["tax_amount"],
            "delivery_fee": str(lines_info["delivery_fee"]),
            "merchant_id": merchant_id,
            "agent_id": agent_id,
            "splits_json": json_dumps(splits),
            "tax_breakdown_json": json_dumps(lines_info["tax_breakdown"]),
            "effective_gmv": str(effective_gmv),
            "pooled_amount": splits["merchant_net"] if parse_money(splits["merchant_net"]) > 0 else "0",
        })
        return {
            "ok": True,
            "order_id": order["order_id"],
            "duplicate": False,
            "status": "COMPLETED",
            "settlement_currency": rule["settlement_currency"],
            "splits": splits,
        }

    def _settle_cancellation(self, conn, order, cancel_payload: dict,
                             cancelled_at: str, recorded_at: str,
                             stage: str, fault_party: str) -> dict:
        create_payload = json_loads(order["payload_json"])
        rule_row = self.repo.active_rule(conn, order["country"], cancelled_at)
        if rule_row is None:
            raise ApiError(404, "RULE_NOT_FOUND",
                           detail=f"{order['country']} 在取消时点无生效规则")
        rule = self.repo.rule_from_row(rule_row)
        decimals = rule["currency_decimals"]

        snapshot = self.repo.get_org_snapshot(conn)
        # 取消结清归属：CLEAN_CUTOFF 保持发生时商家；ASSUME_LIABILITIES 过户后事件归新商家
        merchant_id, agent_id = self._merchant_for_new_event(conn, order, cancelled_at)
        if merchant_id is None:
            chain = self._org_chain(snapshot, order["store_id"])
            if chain is None:
                raise ApiError(400, "ORG_CHAIN_INCOMPLETE", detail="门店组织链不完整")
            merchant_id, agent_id = chain

        fx_raw = create_payload.get("fx_rate")
        if fx_raw in (None, "") and create_payload.get("_locked_fx"):
            fx_raw = create_payload.get("_locked_fx")
        fx = parse_money(fx_raw) if fx_raw not in (None, "") else Decimal("1")
        rider_id = order["rider_id"]
        tier = "STANDARD"
        if rider_id:
            r = self.repo.get_rider(conn, rider_id)
            if r is not None:
                tier = r["tier"]

        lines_info = compute_lines(create_payload, rule, fx,
                                   coupons=create_payload.get("_normalized_coupons") or [])
        natural_period = period_of(parse_iso(cancelled_at))
        ledger_period = self._route_period(conn, order["country"], natural_period,
                                           cancelled_at, recorded_at)
        prior_gmv = parse_money(self.repo.prior_month_net_gmv(
            conn, merchant_id, natural_period, cancelled_at))

        tiers, _delay_override = self._resolve_commission(
            conn, rule, order["store_id"], merchant_id, cancelled_at)
        cust_paid = qd(parse_money(create_payload.get("customer_paid"), "customer_paid") * fx, decimals)
        splits, customer_cash, pc_pure, ac_pure = cancellation_split(
            lines_info, prior_gmv, tiers, tier, rule.get("ext_config"), stage, fault_party, cust_paid,
        )

        stage_fault = get_fault_stage()
        if stage_fault:
            check_stage_fault(stage_fault)

        occurred = parse_iso(cancelled_at)
        delay = int(rule["settlement_delay_days"])
        release_due = iso_z(occurred + timedelta(days=delay)) if occurred else None
        has_cash = parse_money(customer_cash if isinstance(customer_cash, str) else str(customer_cash)) != 0

        if fault_party == "PLATFORM":
            exp = "Platform-fault cancellation: full refund to customer"
        elif fault_party == "MERCHANT":
            exp = ("Merchant-fault cancellation with rider compensation"
                   if stage == "RIDER_PICKED_UP" else "Merchant-fault cancellation: full refund")
        elif stage == "BEFORE_ACCEPT":
            exp = "Customer cancellation before acceptance: full refund"
        elif stage == "PREPARING":
            exp = "Customer cancellation while preparing: 30% food-loss retained"
        else:
            exp = "Customer cancellation after pickup: 50% retained + full delivery fee"

        self.repo.insert_ledger_entry(conn, {
            "order_id": order["order_id"],
            "entry_type": "CANCEL_SETTLEMENT",
            "period": ledger_period,
            "currency": rule["settlement_currency"],
            "country": order["country"],
            "merchant_id": merchant_id,
            "agent_id": agent_id,
            "rider_id": rider_id,
            "merchant_delta": splits["merchant_net"],
            "platform_delta": splits["platform_net"],
            "agent_delta": splits["agent_net"],
            "rider_delta": splits["rider_net"],
            "tax_delta": splits["tax_amount"],
            "customer_cash_delta": splits["customer_paid"],
            "occurred_at": cancelled_at,
            "recorded_at": recorded_at,
            "explanation": exp,
        })
        self.repo.insert_commission_record(conn, {
            "order_id": order["order_id"], "merchant_id": merchant_id, "period": ledger_period,
            "currency": rule["settlement_currency"],
            "platform_commission": str(pc_pure), "agent_commission": str(ac_pure),
            "kind": "CANCEL_SETTLE", "occurred_at": cancelled_at, "recorded_at": recorded_at,
        })
        # BEFORE_ACCEPT 全额无责取消：退还活动预算并恢复单次券
        if stage == "BEFORE_ACCEPT" and parse_money(splits["customer_paid"]) == 0:
            self._restore_campaign_on_cancel(conn, order["order_id"])
        self._apply_account_deltas(conn, splits, rule["settlement_currency"],
                                   merchant_id, agent_id, rider_id)
        self.repo.update_order_settlement(conn, order["order_id"], {
            "status": "CANCELLED",
            "cancelled_at": cancelled_at,
            "settle_at": cancelled_at,
            "settle_currency": rule["settlement_currency"],
            "fx_rate_used": q(fx, 4),
            "rule_id_used": rule["rule_id"],
            "period": natural_period,
            "funds_stage": "PENDING" if has_cash else "RELEASED",
            "release_due": release_due if has_cash else None,
            "released": 0 if has_cash else 1,
            "goods_charged": str(lines_info["goods_charged"]),
            "tax_amount": splits["tax_amount"],
            "delivery_fee": str(lines_info["delivery_fee"]),
            "merchant_id": merchant_id,
            "agent_id": agent_id,
            "splits_json": json_dumps(splits),
            "tax_breakdown_json": json_dumps(lines_info["tax_breakdown"]),
            "pooled_amount": splits["merchant_net"] if parse_money(splits["merchant_net"]) > 0 else "0",
        })
        return {
            "ok": True,
            "order_id": order["order_id"],
            "duplicate": False,
            "status": "CANCELLED",
            "splits": splits,
        }

    def _apply_account_deltas(self, conn, splits: dict, currency: str,
                              merchant_id: str | None, agent_id: str | None,
                              rider_id: str | None) -> None:
        for entity, field in (
            (merchant_id, "merchant_net"),
            (agent_id, "agent_net"),
            (rider_id, "rider_net"),
            (PLATFORM_ENTITY, "platform_net"),
        ):
            if not entity:
                continue
            val = parse_money(splits.get(field, "0"))
            if val > 0:
                self.repo.credit_pending(conn, entity, currency, str(val))
            elif val < 0:
                if entity == merchant_id:
                    self.repo.debit_merchant_with_pool(conn, entity, currency, str(-val))
                else:
                    self.repo.debit_debt(conn, entity, currency, str(-val))

    def _drain_pending_events(self, conn, order_id: str) -> str | None:
        """create 到达后汇合乱序暂存事件；返回最终订单状态。"""
        final_status = None
        for ev in self.repo.pop_pending_events(conn, order_id):
            payload = json_loads(ev["payload_json"])
            event_key = f"order_{ev['action'].lower()}:{ev['event_id']}"
            try:
                if ev["action"] == "COMPLETE":
                    resp = self._settle_completion(conn, self.repo.get_order(conn, order_id), payload,
                                                   ev["recorded_at"], now_iso())
                    self.repo.update_event_response(conn, event_key, resp)
                    final_status = "COMPLETED"
                elif ev["action"] == "REFUND":
                    order_row = self.repo.get_order(conn, order_id)
                    if order_row is None or order_row["status"] != "COMPLETED":
                        continue  # 退款须待完单落账后回冲，保持暂存
                    resp = self._apply_refund(conn, order_row, payload)
                    self.repo.update_event_response(conn, event_key, resp)
                else:
                    payload_stage = payload.get("stage")
                    payload_fault = payload.get("fault_party")
                    if payload_stage not in CANCEL_STAGES or payload_fault not in FAULT_PARTIES:
                        continue
                    resp = self._settle_cancellation(conn, self.repo.get_order(conn, order_id), payload,
                                                     ev["recorded_at"], now_iso(),
                                                     payload_stage, payload_fault)
                    self.repo.update_event_response(conn, event_key, resp)
                    final_status = "CANCELLED"
            except ApiError:
                pass  # 暂存事件与后续状态冲突（如已取消再完单）时丢弃，不阻断 create
            self.repo.mark_pending_processed(conn, int(ev["seq"]))
        return final_status

    # =====================================================================
    # 内部：联合营销券展开、活动校验与预算原子扣减
    # =====================================================================
    def _prepare_coupons(self, conn, payload: dict, ordered_at_iso: str) -> tuple[list[dict], list[dict]]:
        """返回 (展开后的券列表, 活动预算消耗明细)；预算不足当场 409 拒单，绝不扣穿。"""
        raw = payload.get("coupons") or []
        if not raw:
            return [], []

        def lookup(cid):
            row = self.repo.get_coupon(conn, cid) if cid else None
            return dict(row) if row is not None else None

        def camp_lookup(campaign_id):
            row = self.repo.get_campaign(conn, campaign_id) if campaign_id else None
            return dict(row) if row is not None else None

        coupons = normalize_coupons(raw, lookup, camp_lookup)
        goods_total = None
        by_campaign: dict[str, dict] = {}
        for c in coupons:
            cid, camp_id = c.get("coupon_id"), c.get("campaign_id")
            if cid:
                row = self.repo.get_coupon(conn, cid)
                if row is not None:
                    if row["status"] == "USED":
                        raise ApiError(409, "COUPON_ALREADY_USED",
                                       detail=f"券 {cid} 已被核销（单次核销券）")
                    exp = row["expires_at"]
                    if exp and ordered_at_iso > exp:
                        raise ApiError(409, "COUPON_EXPIRED", detail=f"券 {cid} 已过期")
            camp = self.repo.get_campaign(conn, camp_id) if camp_id else None
            if camp is not None:
                if camp["effective_from"] and ordered_at_iso < camp["effective_from"]:
                    raise ApiError(409, "CAMPAIGN_NOT_EFFECTIVE",
                                   detail=f"活动 {camp_id} 未开始")
                if camp["effective_to"] and ordered_at_iso > camp["effective_to"]:
                    raise ApiError(409, "CAMPAIGN_NOT_EFFECTIVE",
                                   detail=f"活动 {camp_id} 已结束")
                if camp["min_order_amount"]:
                    if goods_total is None:
                        goods_total = sum(
                            (parse_money(ln.get("unit_price", "0"), "line.unit_price")
                             * parse_money(ln.get("qty", 0), "line.qty")
                             for ln in payload.get("lines") or []), Decimal("0"))
                    if goods_total < parse_money(camp["min_order_amount"]):
                        raise ApiError(409, "CAMPAIGN_MIN_ORDER_NOT_MET",
                                       detail=f"订单未达活动 {camp_id} 最低金额门槛")
                disc = parse_money(c["discount_amount"])
                p, a, _m = c["_ratios"]
                acc = by_campaign.setdefault(camp_id, {"pa": Decimal("0"), "row": camp})
                acc["pa"] += qd(disc * (p + a), 2)

        for camp_id, acc in by_campaign.items():
            camp = acc["row"]
            remaining = parse_money(camp["budget_cap"]) - parse_money(camp["budget_used"] or "0")
            if acc["pa"] > remaining:
                raise ApiError(409, "CAMPAIGN_BUDGET_EXCEEDED",
                               detail=f"活动 {camp_id} 剩余预算不足，拒绝下单")
        for camp_id, acc in by_campaign.items():
            self.repo.consume_campaign_budget(conn, camp_id, str(acc["pa"]), +1, +1)
        for c in coupons:
            if c.get("coupon_id"):
                row = self.repo.get_coupon(conn, c["coupon_id"])
                if row is not None:
                    self.repo.set_coupon_status(conn, c["coupon_id"], "USED", payload.get("order_id"))
        consumed = [{"campaign_id": cid, "pa_amount": q(acc["pa"], 2)}
                    for cid, acc in by_campaign.items()]
        return coupons, consumed

    def _restore_campaign_on_cancel(self, conn, order_id: str) -> None:
        """BEFORE_ACCEPT 全额无责取消：退还活动预算并把单次核销券恢复为可用。"""
        order = self.repo.get_order(conn, order_id)
        if order is None:
            return
        for item in json_loads(order["campaign_consumed_json"] or "[]"):
            camp_id = item.get("campaign_id")
            pa = item.get("pa_amount", "0")
            if camp_id:
                self.repo.consume_campaign_budget(conn, camp_id, pa, -1, -1)
        for row in conn.execute(
            "SELECT coupon_id FROM coupons WHERE used_order_id=?", (order_id,)
        ).fetchall():
            self.repo.set_coupon_status(conn, row["coupon_id"], "ISSUED", None)

    def _resolve_commission(self, conn, rule: dict, store_id: str | None,
                            merchant_id: str | None, at_iso: str) -> tuple[list[dict], int | None]:
        """专属协议优先级：门店协议 > 商家协议 > 国家通用规则。返回 (tiers, delay_override)。"""
        for tid in (store_id, merchant_id):
            if not tid:
                continue
            row = self.repo.active_contract(conn, tid, at_iso)
            if row is not None:
                tiers = json_loads(row["commission_tiers_json"] or "[]")
                delay = row["settlement_delay_days"]
                return (tiers if tiers else rule["commission_tiers"],
                        int(delay) if delay is not None else None)
        return rule["commission_tiers"], None

    def _auto_offset_debt(self, conn, merchant_id: str | None, currency: str) -> None:
        """释放/结转入账后自动优先冲抵该商家穿仓欠款。"""
        if not merchant_id:
            return
        row = self.repo.get_account(conn, merchant_id, currency)
        if row is None:
            return
        debt = parse_money(row["debt_balance"] or "0")
        settled = parse_money(row["settled_balance"] or "0")
        frozen = parse_money(row["frozen_balance"] or "0")
        available = max(Decimal("0"), settled - frozen)
        if debt > 0 and available > 0:
            self.repo.clawback_settle(conn, merchant_id, currency, str(min(debt, available)))

    # =====================================================================
    # 内部：组织链与权限
    # =====================================================================
    @staticmethod
    def _org_chain(snapshot: dict, store_id: str | None) -> tuple[str, str] | None:
        """STORE → MERCHANT → AGENT 归属链解析。"""
        store = snapshot.get(store_id or "")
        if store is None:
            return None
        merchant = snapshot.get(store.get("parent_id") or "") if store.get("parent_id") else None
        if merchant is None or merchant["node_type"] != "MERCHANT":
            return None
        agent = snapshot.get(merchant.get("parent_id") or "") if merchant.get("parent_id") else None
        if agent is None or agent["node_type"] != "AGENT":
            return None
        return merchant["node_id"], agent["node_id"]

    def _actor(self) -> str:
        from db import get_actor_id
        return get_actor_id()

    def _can_view_entity(self, conn, snapshot: dict, actor: str, entity_id: str) -> bool:
        if actor == "HQ" or actor == entity_id:
            return True
        if entity_id in snapshot:
            return self.repo.can_view(snapshot, actor, entity_id)
        rider = self.repo.get_rider(conn, entity_id)
        if rider is not None:
            return actor in self.repo.ancestors_of(snapshot, rider["agent_id"])
        return False

    def _can_view_order(self, conn, snapshot: dict, actor: str, order) -> bool:
        if actor == "HQ":
            return True
        if order["store_id"] and order["store_id"] in snapshot:
            if actor in self.repo.ancestors_of(snapshot, order["store_id"]):
                return True
        rider_id = order["rider_id"]
        if rider_id:
            if actor == rider_id:
                return True
            rider = self.repo.get_rider(conn, rider_id)
            if rider is not None and rider["agent_id"] in snapshot:
                if actor in self.repo.ancestors_of(snapshot, rider["agent_id"]):
                    return True
        return False


def _decimals_of(currency: str) -> int:
    """按币种推断小数位（JPY 等零位币种输出整数）。"""
    if currency in ("JPY", "KRW", "VND", "CLP", "ISK"):
        return 0
    return 2
