# -*- coding: utf-8 -*-
"""多国清结算核心业务引擎（Round 1 实现，后续轮次在此基础上增量演进）。

模块职责：
- 组织树 / 门店状态 / 骑手档案 / 国家规则；
- 订单创建、完单分账、中途取消餐损裁定、T+N 担保释放、账户多资金池、账本解释；
- 全程 Decimal 金额、五方守恒、事件幂等与乱序暂存、事务原子性。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re

from db import DatabaseManager, check_stage_fault, get_actor_id
from money import ZERO, fmt, quantize, to_decimal
import billing

PLATFORM_ENTITY = "PLATFORM"
TAX_PREFIX = "TAX_"

NODE_TYPES = ("HQ", "AGENT", "MERCHANT", "STORE")
STORE_STATUSES = ("ACTIVE", "PAUSED", "CLOSED")
RIDER_TIERS = ("STANDARD", "GOLD", "NEWBIE")
CANCEL_STAGES = ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP")
FAULT_PARTIES = ("CUSTOMER", "MERCHANT", "PLATFORM")

_SPLIT_KEYS = ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")


# ----------------------------------------------------------------------------
# 通用小工具
# ----------------------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_ts(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _month_of(value):
    dt = parse_ts(value)
    if dt is None:
        return None
    return f"{dt.year:04d}-{dt.month:02d}"


def _next_month(period: str) -> str:
    year, month = period.split("-")[:2]
    year, month = int(year), int(month)
    month += 1
    if month > 12:
        month = 1
        year += 1
    return f"{year:04d}-{month:02d}"


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _loads(value, default=None):
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _zero_breakdown(categories) -> dict:
    return {cat: fmt(ZERO, 2) for cat in categories}


# ----------------------------------------------------------------------------
# 计税 / 计费纯函数
# ----------------------------------------------------------------------------
def _category_rate(rule: dict, category: str) -> Decimal:
    rates = _loads(rule.get("category_tax_rates"), {}) or {}
    raw = rates.get(category)
    if raw is None:
        raw = rule.get("default_tax_rate")
    return to_decimal(raw, ZERO)


def compute_tax(lines, rule: dict, tax_charged, fx: Decimal, decimals: int):
    """返回 (税额, 不含税商品净额, 分类税额明细, 商品总额)。

    INCLUSIVE：单价已含品类税，按 rate/(1+rate) 剥离。
    EXCLUSIVE：单价未含税，按行计税；若显式给出 tax_charged 则以其为权威税额并按比例分摊明细。
    """
    tax_mode = rule.get("tax_mode")
    breakdown: dict[str, Decimal] = {}
    tax_total = ZERO
    net_goods = ZERO
    goods_gross = ZERO
    for line in lines:
        category = line.get("category")
        rate = _category_rate(rule, category)
        amount = quantize(to_decimal(line.get("unit_price"), ZERO) * to_decimal(line.get("qty"), ZERO) * fx, decimals)
        goods_gross += amount
        if tax_mode == "INCLUSIVE":
            tax_line = quantize(amount * rate / (Decimal(1) + rate), decimals)
            net_line = amount - tax_line
        else:
            tax_line = quantize(amount * rate, decimals)
            net_line = amount
        breakdown[category] = breakdown.get(category, ZERO) + tax_line
        tax_total += tax_line
        net_goods += net_line
    if tax_mode != "INCLUSIVE" and tax_charged is not None:
        charged = quantize(to_decimal(tax_charged, ZERO) * fx, decimals)
        if tax_total != ZERO:
            scale = charged / tax_total
            new_breakdown: dict[str, Decimal] = {}
            acc = ZERO
            items = list(breakdown.items())
            for idx, (cat, val) in enumerate(items):
                if idx == len(items) - 1:
                    new_breakdown[cat] = charged - acc
                else:
                    part = quantize(val * scale, decimals)
                    new_breakdown[cat] = part
                    acc += part
            breakdown = new_breakdown
        tax_total = charged
        net_goods = goods_gross
    return tax_total, net_goods, {k: fmt(v, decimals) for k, v in breakdown.items()}, goods_gross


def compute_retained_tax(lines, rule: dict, ratio: Decimal, fx: Decimal, decimals: int):
    """取消时按留存比例计算留存商品的税额与净额。"""
    tax_mode = rule.get("tax_mode")
    breakdown: dict[str, Decimal] = {}
    tax_total = ZERO
    net_total = ZERO
    for line in lines:
        category = line.get("category")
        rate = _category_rate(rule, category)
        amount = quantize(to_decimal(line.get("unit_price"), ZERO) * to_decimal(line.get("qty"), ZERO) * fx, decimals)
        retained = quantize(amount * ratio, decimals)
        if tax_mode == "INCLUSIVE":
            tax_line = quantize(retained * rate / (Decimal(1) + rate), decimals)
            net_line = retained - tax_line
        else:
            tax_line = quantize(retained * rate, decimals)
            net_line = retained
        breakdown[category] = breakdown.get(category, ZERO) + tax_line
        tax_total += tax_line
        net_total += net_line
    return tax_total, net_total, {k: fmt(v, decimals) for k, v in breakdown.items()}


def match_tier(tiers, gmv: Decimal):
    """按 [min_gmv, max_gmv) 匹配阶梯档位（max_gmv 为空表示无上界）。"""
    if not tiers:
        return None
    normalized = sorted(tiers, key=lambda t: to_decimal(t.get("min_gmv"), ZERO))
    for tier in normalized:
        low = to_decimal(tier.get("min_gmv"), ZERO)
        raw_high = tier.get("max_gmv")
        high = None if raw_high is None else to_decimal(raw_high, None)
        if gmv >= low and (high is None or gmv < high):
            return tier
    return None


class SettlementEngine:
    """清结算业务引擎。"""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # 基础设施
    # ------------------------------------------------------------------
    @contextmanager
    def _read(self):
        conn = self.db.connect()
        try:
            yield conn
        finally:
            conn.close()

    def _node(self, conn, node_id):
        if not node_id:
            return None
        return conn.execute("SELECT * FROM org_nodes WHERE node_id=?", (node_id,)).fetchone()

    def _is_allowed(self, conn, actor: str, node_id: str) -> bool:
        """上级（含自身）可查看下级；下级查上级 / 同级 / 跨分支一律拒绝。"""
        if not node_id:
            return False
        if actor == node_id:
            return True
        current = node_id
        seen: set[str] = set()
        while current and current not in seen:
            seen.add(current)
            row = self._node(conn, current)
            if row is None:
                return False
            parent = row["parent_id"]
            if parent == actor:
                return True
            current = parent
        return False

    def _can_view_entity(self, conn, actor: str, entity_id: str) -> bool:
        if entity_id == PLATFORM_ENTITY or (entity_id or "").startswith(TAX_PREFIX):
            return actor == "HQ" or actor == entity_id
        return self._is_allowed(conn, actor, entity_id)

    def _annotate(self, conn, store_id: str) -> tuple[str | None, str | None]:
        """自门店向上找出商户与区域代理。"""
        merchant = None
        agent = None
        current = store_id
        seen: set[str] = set()
        while current and current not in seen:
            seen.add(current)
            row = self._node(conn, current)
            if row is None:
                break
            if row["node_type"] == "MERCHANT" and merchant is None:
                merchant = row["node_id"]
            elif row["node_type"] == "AGENT" and agent is None:
                agent = row["node_id"]
            current = row["parent_id"]
        return merchant, agent

    @staticmethod
    def _as_dict(row):
        return None if row is None else dict(row)

    def _rule_by_id(self, conn, rule_id):
        if not rule_id:
            return None
        return self._as_dict(conn.execute("SELECT * FROM rules WHERE rule_id=?", (rule_id,)).fetchone())

    def _find_rule(self, conn, country: str, at: str):
        if not country:
            return None
        target = parse_ts(at) or datetime.now(timezone.utc)
        rows = conn.execute(
            "SELECT * FROM rules WHERE country=? ORDER BY effective_from DESC", (country,)
        ).fetchall()
        for row in rows:
            effective_from = parse_ts(row["effective_from"])
            if effective_from is not None and effective_from > target:
                continue
            effective_to = parse_ts(row["effective_to"])
            if effective_to is not None and target >= effective_to:
                continue
            return self._as_dict(row)
        return None

    def _rider_tier(self, conn, rider_id: str) -> str:
        row = conn.execute("SELECT tier FROM riders WHERE rider_id=?", (rider_id,)).fetchone()
        return row["tier"] if row else "STANDARD"

    def _rider_total(self, conn, rider_id: str, dp: dict, rule: dict, fx: Decimal, decimals: int):
        base = quantize(to_decimal(dp.get("rider_base_fee"), ZERO) * fx, decimals)
        distance = quantize(to_decimal(dp.get("distance_surcharge"), ZERO) * fx, decimals)
        weather = quantize(to_decimal(dp.get("weather_surcharge"), ZERO) * fx, decimals)
        night = quantize(to_decimal(dp.get("night_surcharge"), ZERO) * fx, decimals)
        ext = _loads(rule.get("ext_config"), {}) or {}
        bonus_rate = to_decimal(ext.get("gold_rider_bonus_rate"), Decimal("0.10"))
        gold = quantize(base * bonus_rate, decimals) if self._rider_tier(conn, rider_id) == "GOLD" else ZERO
        total = quantize(base + distance + weather + night + gold, decimals)
        return total, gold

    def _monthly_net_gmv(self, conn, merchant_id: str | None, month: str | None) -> Decimal:
        if not merchant_id or not month:
            return ZERO
        rows = conn.execute(
            "SELECT net_goods FROM orders WHERE merchant_id=? AND period_month=? AND status='COMPLETED'",
            (merchant_id, month),
        ).fetchall()
        total = ZERO
        for row in rows:
            total += to_decimal(row["net_goods"], ZERO)
        return total

    def _decimals_for_currency(self, conn, currency: str) -> int:
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency=? ORDER BY effective_from DESC LIMIT 1",
            (currency,),
        ).fetchone()
        if row and row["currency_decimals"] is not None:
            return int(row["currency_decimals"])
        return 2

    def _route_period(self, conn, country: str | None, natural_period, recorded_at):
        """跨期自动寻址：自然归属月已关账时，顺延到 max(自然月, 记录月) 起首个未关账月。"""
        if not country or not natural_period:
            return natural_period
        record_month = (recorded_at or _now_iso())[:7]
        candidate = natural_period if natural_period > record_month else record_month
        for _ in range(2400):
            row = conn.execute("SELECT 1 FROM closed_periods WHERE country=? AND period=?", (country, candidate)).fetchone()
            if row is None:
                return candidate
            candidate = _next_month(candidate)
        return candidate

    def _find_fx_rate(self, conn, base: str, quote: str, date: str):
        return conn.execute(
            "SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? AND effective_date<=? "
            "ORDER BY effective_date DESC, id DESC LIMIT 1", (base, quote, date)
        ).fetchone()

    def _responsible_merchant(self, conn, order: dict, occurred_at):
        """ASSUME_LIABILITIES 过户后（事件时间 >= effective_from）责任归新商家；否则归发生时商家。"""
        row = conn.execute(
            "SELECT * FROM store_transfers WHERE store_id=? AND effective_from<=? ORDER BY effective_from DESC LIMIT 1",
            (order["store_id"], occurred_at or _now_iso()),
        ).fetchone()
        if row is not None and row["transfer_mode"] == "ASSUME_LIABILITIES":
            return row["new_merchant_id"], row["new_agent_id"] or order["agent_id"]
        return order["merchant_id"], order["agent_id"]

    def _entity_country(self, conn, entity_id: str | None) -> str | None:
        if not entity_id:
            return None
        node = self._node(conn, entity_id)
        if node is not None and node["country"]:
            return node["country"]
        rider = conn.execute("SELECT country FROM riders WHERE rider_id=?", (entity_id,)).fetchone()
        return rider["country"] if rider else None

    # ------------------------------------------------------------------
    # 事件幂等 / 乱序暂存
    # ------------------------------------------------------------------
    def _record_event(self, conn, event_id, order_id, event_type, payload, status, result) -> None:
        if not event_id:
            return
        conn.execute(
            "INSERT OR REPLACE INTO order_events(event_id, order_id, event_type, payload, status, result, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (event_id, order_id, event_type, _dumps(payload or {}), status, _dumps(result), _now_iso()),
        )

    def _stash_event(self, conn, event_id, order_id, event_type, payload, result) -> None:
        if not event_id:
            return
        conn.execute(
            "INSERT OR IGNORE INTO pending_events(event_id, order_id, event_type, payload, created_at) VALUES(?,?,?,?,?)",
            (event_id, order_id, event_type, _dumps(payload or {}), _now_iso()),
        )
        self._record_event(conn, event_id, order_id, event_type, payload, "PENDING_CREATE", result)

    def _duplicate_result(self, conn, event_id) -> dict | None:
        if not event_id:
            return None
        row = conn.execute("SELECT * FROM order_events WHERE event_id=?", (event_id,)).fetchone()
        if row is None:
            return None
        result = _loads(row["result"], {}) or {}
        result["duplicate"] = True
        return result

    def _drain_pending(self, conn, order_id: str):
        """create 到达后自动汇合此前乱序暂存的 complete / cancel 事件。"""
        rows = conn.execute("SELECT * FROM pending_events WHERE order_id=? ORDER BY id", (order_id,)).fetchall()
        final_status = None
        for row in rows:
            payload = _loads(row["payload"], {}) or {}
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                continue
            if order["status"] == "CREATED":
                if row["event_type"] == "COMPLETE":
                    result = self._apply_complete(conn, order, payload, event_id=row["event_id"])
                elif row["event_type"] == "CANCEL":
                    result = self._apply_cancel(conn, order, payload, event_id=row["event_id"])
                elif row["event_type"] == "REFUND":
                    # 退款需等完单后由 _apply_complete 依序回冲，这里保留暂存
                    continue
                else:
                    result = {"ok": False, "error": "UNKNOWN_EVENT"}
            else:
                result = {"ok": True, "order_id": order_id, "duplicate": True, "status": order["status"]}
            conn.execute(
                "UPDATE order_events SET status=?, result=? WHERE event_id=?",
                (result.get("status", "UNKNOWN"), _dumps(result), row["event_id"]),
            )
            conn.execute("DELETE FROM pending_events WHERE id=?", (row["id"],))
            final_status = result.get("status")
        return final_status

    # ------------------------------------------------------------------
    # 结算落账
    # ------------------------------------------------------------------
    def _record_settlement(self, conn, order: dict, entry_type: str, occurrence_at: str, recorded_at: str,
                           splits: dict, breakdown: dict, net_goods: Decimal, rule: dict,
                           components: dict | None = None) -> None:
        decimals = int(order["currency_decimals"])
        terms = _loads(order["terms"], {}) or {}
        delay_days = int(terms.get("settlement_delay_days", rule.get("settlement_delay_days", 0)) or 0)
        zero = all(to_decimal(splits.get(k), ZERO) == ZERO for k in _SPLIT_KEYS)
        funds_stage = "RELEASED" if zero else "PENDING"
        released_at = occurrence_at if zero else None
        comp = components or {}
        conn.execute(
            "INSERT OR REPLACE INTO settlements(order_id, event_id, entry_type, country, currency, currency_decimals, "
            "rule_id, occurrence_at, recorded_at, delay_days, customer_paid, merchant_id, agent_id, rider_id, "
            "merchant_net, platform_net, agent_net, rider_net, tax_amount, tax_breakdown, net_goods, store_id, components, "
            "funds_stage, released_at, splits, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                order["order_id"], order["event_id"], entry_type, order["country"], order["settlement_currency"],
                decimals, order["rule_id"], occurrence_at, recorded_at, delay_days,
                splits.get("customer_paid"), order["merchant_id"], order["agent_id"], order["rider_id"],
                splits.get("merchant_net"), splits.get("platform_net"), splits.get("agent_net"),
                splits.get("rider_net"), splits.get("tax_amount"), _dumps(breakdown), fmt(net_goods, decimals),
                order["store_id"], _dumps(comp), funds_stage, released_at, _dumps(splits), _now_iso(),
            ),
        )
        self._insert_ledger(
            conn, entry_type=entry_type, order_id=order["order_id"], period=_month_of(occurrence_at),
            currency=order["settlement_currency"], country=order["country"], merchant_id=order["merchant_id"],
            agent_id=order["agent_id"], rider_id=order["rider_id"], merchant_delta=splits.get("merchant_net"),
            platform_delta=splits.get("platform_net"), agent_delta=splits.get("agent_net"),
            rider_delta=splits.get("rider_net"), tax_delta=splits.get("tax_amount"),
            customer_cash_delta=splits.get("customer_paid"), occurred_at=occurrence_at, recorded_at=recorded_at,
            explanation="Order completion settlement" if entry_type == "SETTLEMENT" else "Order cancellation settlement",
            funds_stage=funds_stage, released_at=released_at,
        )

    def _insert_ledger(self, conn, entry_type: str, order_id: str | None, period: str | None, currency: str | None,
                       country: str | None, merchant_id: str | None, agent_id: str | None, rider_id: str | None,
                       merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                       occurred_at: str, recorded_at: str, explanation: str,
                       funds_stage: str = "PENDING", released_at: str | None = None,
                       release_id: str | None = None) -> str:
        """通用总账写入：所有资金动作都必须落总账，便于审计与余额汇总。"""
        if country and period:
            period = self._route_period(conn, country, period, recorded_at)
        cursor = conn.execute(
            "INSERT INTO ledger_entries(order_id, entry_type, period, currency, country, merchant_id, agent_id, rider_id, "
            "merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta, occurred_at, "
            "recorded_at, explanation, funds_stage, released_at, release_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                order_id, entry_type, period, currency, country, merchant_id, agent_id, rider_id,
                None if merchant_delta is None else str(merchant_delta),
                None if platform_delta is None else str(platform_delta),
                None if agent_delta is None else str(agent_delta),
                None if rider_delta is None else str(rider_delta),
                None if tax_delta is None else str(tax_delta),
                None if customer_cash_delta is None else str(customer_cash_delta),
                occurred_at, recorded_at, explanation, funds_stage, released_at, release_id,
            ),
        )
        entry_id = f"LE_{cursor.lastrowid:04d}"
        conn.execute("UPDATE ledger_entries SET entry_id=? WHERE id=?", (entry_id, cursor.lastrowid))
        return entry_id

    def _resolve_terms(self, conn, store_id: str | None, merchant_id: str | None, at: str, rule: dict):
        """协议优先级：门店协议 > 商家协议 > 国家规则。返回 (tiers, delay_days, source)。"""
        target = parse_ts(at)
        for target_type, target_id in (("STORE", store_id), ("MERCHANT", merchant_id)):
            if not target_id:
                continue
            rows = conn.execute(
                "SELECT * FROM contracts WHERE target_type=? AND target_id=? ORDER BY effective_from DESC",
                (target_type, target_id),
            ).fetchall()
            for row in rows:
                effective_from = parse_ts(row["effective_from"])
                if effective_from is not None and target is not None and effective_from > target:
                    continue
                effective_to = parse_ts(row["effective_to"])
                if effective_to is not None and target is not None and target >= effective_to:
                    continue
                tiers = _loads(row["commission_tiers"], []) or []
                return tiers, int(row["settlement_delay_days"] or 0), target_type
        return _loads(rule.get("commission_tiers"), []) or [], int(rule.get("settlement_delay_days", 0) or 0), "RULE"

    # ------------------------------------------------------------------
    # #01 组织节点注册与变更
    # ------------------------------------------------------------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        node_id = payload.get("node_id")
        node_type = payload.get("node_type")
        if not node_id or node_type not in NODE_TYPES:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "node_id/node_type 非法"}
        parent_id = payload.get("parent_id")
        if node_type == "HQ":
            parent_id = None
        effective_from = payload.get("effective_from") or _now_iso()
        recorded_at = payload.get("recorded_at") or _now_iso()
        metadata = payload.get("metadata")
        if isinstance(metadata, str):
            metadata_text = metadata
        else:
            metadata_text = _dumps(metadata or {})
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO org_nodes(node_id, node_type, parent_id, country, effective_from, recorded_at, metadata, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(node_id) DO UPDATE SET node_type=excluded.node_type, "
                "parent_id=excluded.parent_id, country=excluded.country, effective_from=excluded.effective_from, "
                "recorded_at=excluded.recorded_at, metadata=excluded.metadata, updated_at=excluded.updated_at",
                (node_id, node_type, parent_id, payload.get("country"), effective_from, recorded_at, metadata_text, _now_iso(), _now_iso()),
            )
        return 200, {"ok": True, "node_id": node_id, "node_type": node_type, "parent_id": parent_id, "effective_from": effective_from}

    # ------------------------------------------------------------------
    # #02 组织子树查询
    # ------------------------------------------------------------------
    def _build_tree(self, conn, node_id: str, as_of, descendants: list[str]) -> dict | None:
        row = self._node(conn, node_id)
        if row is None:
            return None
        if as_of:
            effective = parse_ts(row["effective_from"])
            target = parse_ts(as_of)
            if effective is not None and target is not None and effective > target:
                return None
        children = []
        child_rows = conn.execute("SELECT * FROM org_nodes WHERE parent_id=? ORDER BY node_id", (node_id,)).fetchall()
        for child in child_rows:
            subtree = self._build_tree(conn, child["node_id"], as_of, descendants)
            if subtree is not None:
                children.append(subtree)
                descendants.append(child["node_id"])
        return {
            "node_id": row["node_id"],
            "node_type": row["node_type"],
            "parent_id": row["parent_id"],
            "country": row["country"],
            "children": children,
        }

    def get_org_tree(self, org_id: str, query: dict) -> tuple[int, dict]:
        actor = get_actor_id()
        as_of = query.get("as_of")
        with self._read() as conn:
            node = self._node(conn, org_id)
            if node is None:
                return 404, {"ok": False, "error": "NOT_FOUND"}
            if not self._is_allowed(conn, actor, org_id):
                return 403, {"ok": False, "error": "FORBIDDEN"}
            descendants: list[str] = []
            children = self._build_tree(conn, org_id, as_of, descendants)
        return 200, {
            "ok": True,
            "org_id": org_id,
            "node_type": node["node_type"],
            "descendant_ids": descendants,
            "children": children.get("children", []) if children else [],
        }

    # ------------------------------------------------------------------
    # #03 门店营业状态变更
    # ------------------------------------------------------------------
    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        status = payload.get("status")
        if status not in STORE_STATUSES:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "status 非法"}
        event_id = payload.get("event_id")
        effective_from = payload.get("effective_from") or _now_iso()
        recorded_at = payload.get("recorded_at") or _now_iso()
        with self.db.transaction() as conn:
            duplicate = self._duplicate_result(conn, event_id)
            if duplicate is not None:
                return 200, duplicate
            node = self._node(conn, store_id)
            if node is None:
                return 404, {"ok": False, "error": "STORE_NOT_FOUND"}
            conn.execute(
                "INSERT INTO store_status(store_id, status, reason, effective_from, recorded_at, updated_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(store_id) DO UPDATE SET status=excluded.status, reason=excluded.reason, "
                "effective_from=excluded.effective_from, recorded_at=excluded.recorded_at, updated_at=excluded.updated_at",
                (store_id, status, payload.get("reason"), effective_from, recorded_at, _now_iso()),
            )
            result = {"ok": True, "store_id": store_id, "status": status}
            self._record_event(conn, event_id, store_id, "STORE_STATUS", payload, status, result)
        return 200, result

    # ------------------------------------------------------------------
    # #04 骑手档案注册与更新
    # ------------------------------------------------------------------
    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        rider_id = payload.get("rider_id")
        tier = payload.get("tier") or "STANDARD"
        if not rider_id or tier not in RIDER_TIERS:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "rider_id/tier 非法"}
        effective_from = payload.get("effective_from") or _now_iso()
        recorded_at = payload.get("recorded_at") or _now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO riders(rider_id, agent_id, country, tier, effective_from, recorded_at, updated_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(rider_id) DO UPDATE SET agent_id=excluded.agent_id, country=excluded.country, tier=excluded.tier, "
                "effective_from=excluded.effective_from, recorded_at=excluded.recorded_at, updated_at=excluded.updated_at",
                (rider_id, payload.get("agent_id"), payload.get("country"), tier, effective_from, recorded_at, _now_iso()),
            )
        return 200, {"ok": True, "rider_id": rider_id, "agent_id": payload.get("agent_id"), "tier": tier}

    # ------------------------------------------------------------------
    # #05 国家清结算规则发布
    # ------------------------------------------------------------------
    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        rule_id = payload.get("rule_id")
        country = payload.get("country")
        if not rule_id or not country:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "rule_id/country 非法"}
        tax_mode = payload.get("tax_mode")
        if tax_mode not in ("INCLUSIVE", "EXCLUSIVE"):
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "tax_mode 非法"}
        default_rate = payload.get("default_tax_rate")
        if default_rate is None and payload.get("tax_rate") is not None:
            default_rate = payload.get("tax_rate")
        if default_rate is None:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 default_tax_rate/tax_rate"}
        decimals = payload.get("currency_decimals")
        if decimals is None:
            decimals = 2
        category_rates = payload.get("category_tax_rates") or {}
        tiers = payload.get("commission_tiers") or []
        rebates = payload.get("annual_rebate_tiers") or []
        ext = payload.get("ext_config") or {}
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO rules(rule_id, country, settlement_currency, currency_decimals, effective_from, effective_to, "
                "published_at, tax_mode, default_tax_rate, category_tax_rates, settlement_delay_days, commission_tiers, "
                "annual_rebate_tiers, ext_config, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rule_id, country, payload.get("settlement_currency"), int(decimals), payload.get("effective_from") or _now_iso(),
                 payload.get("effective_to"), payload.get("published_at") or _now_iso(), tax_mode, str(default_rate),
                 _dumps(category_rates), int(payload.get("settlement_delay_days", 0) or 0), _dumps(tiers), _dumps(rebates),
                 _dumps(ext), _now_iso()),
            )
        return 200, {"ok": True, "rule_id": rule_id}

    # ------------------------------------------------------------------
    # #06 查询当前命中规则
    # ------------------------------------------------------------------
    def get_active_rule(self, query: dict) -> tuple[int, dict]:
        country = query.get("country")
        if not country:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 country"}
        at = query.get("at") or query.get("as_of")
        with self._read() as conn:
            rule = self._find_rule(conn, country, at or _now_iso())
            if rule is None:
                return 404, {"ok": False, "error": "RULE_NOT_FOUND", "country": country}
            return 200, {
                "ok": True,
                "rule_id": rule["rule_id"],
                "country": rule["country"],
                "settlement_currency": rule["settlement_currency"],
                "currency_decimals": int(rule["currency_decimals"]),
                "tax_mode": rule["tax_mode"],
            }

    # ------------------------------------------------------------------
    # #07 创建订单
    # ------------------------------------------------------------------
    def _validate_order_payload(self, payload: dict) -> tuple[str | None, str]:
        lines = payload.get("lines")
        if not isinstance(lines, list) or not lines:
            return None, "lines 非法"
        for line in lines:
            if not isinstance(line, dict):
                return None, "line 非法"
            unit_price = to_decimal(line.get("unit_price"), None)
            qty = line.get("qty")
            if unit_price is None or unit_price < ZERO:
                return None, "unit_price 非法"
            if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
                return None, "qty 非法"
            if line.get("category") is None:
                return None, "category 缺失"
        dp = payload.get("delivery_pricing") or {}
        if not isinstance(dp, dict):
            return None, "delivery_pricing 非法"
        for key in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
            value = to_decimal(dp.get(key), ZERO)
            if value < ZERO:
                return None, f"{key} 非法"
        customer_paid = to_decimal(payload.get("customer_paid"), None)
        if customer_paid is None or customer_paid < ZERO:
            return None, "customer_paid 非法"
        return dp, None

    def _consume_coupons(self, conn, payload: dict, lines, decimals: int, fx: Decimal, goods_gross: Decimal, at: str):
        """核销优惠券：校验状态/有效期/预算/最低额，占用预算并标记单次核销。

        返回错误 (status, dict) 或上下文 dict。
        """
        raw = payload.get("coupons") or []
        ctx = {"items": [], "total": ZERO, "platform": ZERO, "agent": ZERO, "merchant": ZERO,
               "by_line": {}, "campaign_ids": []}
        if not raw:
            return ctx
        t = parse_ts(at)
        for coupon in raw:
            if not isinstance(coupon, dict):
                return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "coupon 非法"}
            coupon_id = coupon.get("coupon_id")
            if not coupon_id:
                return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 coupon_id"}
            row = conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)).fetchone()
            if row is not None:
                if row["status"] != "ISSUED":
                    return 409, {"ok": False, "error": "COUPON_NOT_USABLE", "detail": row["status"]}
                expires = parse_ts(row["expires_at"])
                if expires is not None and t is not None and t > expires:
                    return 409, {"ok": False, "error": "COUPON_EXPIRED"}
                campaign_id = row["campaign_id"]
                discount = to_decimal(row["discount_amount"], ZERO)
                camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
                if camp is None:
                    return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
                p_ratio = to_decimal(camp["platform_ratio"], ZERO)
                a_ratio = to_decimal(camp["agent_ratio"], ZERO)
                m_ratio = to_decimal(camp["merchant_ratio"], ZERO)
                allowed = _loads(camp["allowed_categories"], []) or []
            else:
                campaign_id = coupon.get("campaign_id")
                camp = None
                if campaign_id:
                    camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
                if camp is None:
                    return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
                discount = to_decimal(coupon.get("discount_amount"), ZERO)
                p_ratio = to_decimal(coupon.get("platform_ratio"), camp["platform_ratio"])
                a_ratio = to_decimal(coupon.get("agent_ratio"), camp["agent_ratio"])
                m_ratio = to_decimal(coupon.get("merchant_ratio"), camp["merchant_ratio"])
                allowed = _loads(camp["allowed_categories"], []) or []
            if abs((p_ratio + a_ratio + m_ratio) - Decimal(1)) > Decimal("0.0001"):
                return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "券出资比例合计必须为 1"}
            effective_from = parse_ts(camp["effective_from"])
            effective_to = parse_ts(camp["effective_to"])
            if effective_from is not None and t is not None and t < effective_from:
                return 409, {"ok": False, "error": "CAMPAIGN_NOT_STARTED"}
            if effective_to is not None and t is not None and t > effective_to:
                return 409, {"ok": False, "error": "CAMPAIGN_ENDED"}
            if goods_gross < to_decimal(camp["min_order_amount"], ZERO):
                return 409, {"ok": False, "error": "MIN_ORDER_NOT_MET"}
            p_amt = quantize(discount * p_ratio, decimals)
            a_amt = quantize(discount * a_ratio, decimals)
            m_amt = quantize(discount - p_amt - a_amt, decimals)
            budget_cap = to_decimal(camp["budget_cap"], ZERO)
            budget_used = to_decimal(camp["budget_used"], ZERO)
            if budget_cap > 0 and budget_used + p_amt + a_amt > budget_cap:
                return 409, {"ok": False, "error": "CAMPAIGN_BUDGET_EXHAUSTED"}
            conn.execute(
                "UPDATE campaigns SET budget_used=?, orders_count=orders_count+1, updated_at=? WHERE campaign_id=?",
                (fmt(budget_used + p_amt + a_amt, decimals), _now_iso(), campaign_id),
            )
            conn.execute(
                "UPDATE coupons SET status='USED', used_at=?, order_id=? WHERE coupon_id=?",
                (at, payload.get("order_id"), coupon_id),
            )
            weights = {}
            for line in lines:
                amount = quantize(to_decimal(line.get("unit_price"), ZERO) * to_decimal(line.get("qty"), ZERO) * fx, decimals)
                if amount <= 0:
                    continue
                if allowed and line.get("category") not in allowed:
                    continue
                weights[line.get("line_id")] = amount
            if m_amt > 0:
                if not weights:
                    return 409, {"ok": False, "error": "COUPON_CATEGORY_MISMATCH"}
                parts = billing.allocate_by_weight(weights, m_amt, decimals)
                for line_id, value in parts.items():
                    ctx["by_line"][line_id] = ctx["by_line"].get(line_id, ZERO) + value
            ctx["items"].append({"coupon_id": coupon_id, "campaign_id": campaign_id,
                                "discount_amount": fmt(discount, decimals),
                                "platform_ratio": str(p_ratio), "agent_ratio": str(a_ratio),
                                "merchant_ratio": str(m_ratio)})
            ctx["total"] += discount
            ctx["platform"] += p_amt
            ctx["agent"] += a_amt
            ctx["merchant"] += m_amt
            if campaign_id not in ctx["campaign_ids"]:
                ctx["campaign_ids"].append(campaign_id)
        return ctx

    def create_order(self, payload: dict) -> tuple[int, dict]:
        order_id = payload.get("order_id")
        event_id = payload.get("event_id")
        if not order_id:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 order_id"}
        dp, error = self._validate_order_payload(payload)
        if error:
            return 400, {"ok": False, "error": "BAD_AMOUNT", "detail": error}
        store_id = payload.get("store_id")
        with self.db.transaction() as conn:
            duplicate = self._duplicate_result(conn, event_id)
            if duplicate is not None:
                return 200, duplicate
            existing = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if existing is not None:
                result = {"ok": True, "order_id": order_id, "duplicate": True, "status": existing["status"]}
                self._record_event(conn, event_id, order_id, "CREATE", payload, existing["status"], result)
                return 200, result

            store = self._node(conn, store_id)
            if store is None:
                return 404, {"ok": False, "error": "STORE_NOT_FOUND"}
            if store["node_type"] != "STORE":
                return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "store_id 非门店"}
            status_row = conn.execute("SELECT * FROM store_status WHERE store_id=?", (store_id,)).fetchone()
            store_status = status_row["status"] if status_row else "ACTIVE"
            if store_status != "ACTIVE":
                return 409, {"ok": False, "error": "STORE_NOT_ACTIVE", "status": store_status}

            country = payload.get("country") or store["country"]
            ordered_at = payload.get("ordered_at") or _now_iso()
            rule = self._find_rule(conn, country, ordered_at)
            if rule is None:
                return 400, {"ok": False, "error": "NO_ACTIVE_RULE", "country": country}

            decimals = int(rule["currency_decimals"])
            order_currency = payload.get("order_currency") or rule["settlement_currency"]
            fx_raw = to_decimal(payload.get("fx_rate"), None)
            if fx_raw is not None and fx_raw > ZERO:
                fx = fx_raw
            elif order_currency != rule["settlement_currency"]:
                rate_row = self._find_fx_rate(conn, order_currency, rule["settlement_currency"], ordered_at[:10])
                if rate_row is None:
                    return 409, {"ok": False, "error": "FX_RATE_NOT_FOUND",
                                    "detail": f"{order_currency}->{rule['settlement_currency']} 无可用牌价"}
                fx = to_decimal(rate_row["rate"], None)
                if fx is None or fx <= ZERO:
                    return 409, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
            else:
                fx = Decimal(1)
            merchant_id, agent_id = self._annotate(conn, store_id)
            tiers, delay_days, terms_source = self._resolve_terms(conn, store_id, merchant_id, ordered_at, rule)

            lines = payload.get("lines")
            goods_gross = ZERO
            for line in lines:
                goods_gross += quantize(to_decimal(line.get("unit_price"), ZERO) * to_decimal(line.get("qty"), ZERO) * fx, decimals)

            coupon_ctx = self._consume_coupons(conn, payload, lines, decimals, fx, goods_gross, ordered_at)
            if isinstance(coupon_ctx, tuple):
                return coupon_ctx

            tax, net_goods, breakdown, _goods, effective_gross = billing.compute_tax_ex(
                lines, rule, coupon_ctx["by_line"], payload.get("tax_charged"), fx, decimals)
            tax_charged_value = payload.get("tax_charged")
            conn.execute(
                "INSERT INTO orders(order_id, event_id, channel, country, store_id, rider_id, merchant_id, agent_id, "
                "order_currency, settlement_currency, currency_decimals, rule_id, tax_mode, lines, tax_charged, coupons, "
                "delivery_pricing, customer_paid, fx_rate, ordered_at, recorded_at, status, net_goods, tax_amount, "
                "period_month, terms, goods_gross, coupon_discount, coupon_platform_share, coupon_agent_share, "
                "coupon_merchant_share, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    order_id, event_id, payload.get("channel"), country, store_id, payload.get("rider_id"), merchant_id, agent_id,
                    payload.get("order_currency") or rule["settlement_currency"], rule["settlement_currency"], decimals,
                    rule["rule_id"], rule["tax_mode"], _dumps(lines),
                    None if tax_charged_value is None else str(tax_charged_value), _dumps(coupon_ctx["items"]),
                    _dumps(dp), str(payload.get("customer_paid")), str(fx), ordered_at,
                    payload.get("recorded_at") or _now_iso(), "CREATED", fmt(net_goods, decimals), fmt(tax, decimals),
                    None, _dumps({"tiers": tiers, "settlement_delay_days": delay_days, "source": terms_source,
                                  "coupon_line_discounts": {k: fmt(v, decimals) for k, v in coupon_ctx["by_line"].items()}}),
                    fmt(goods_gross, decimals), fmt(coupon_ctx["total"], decimals),
                    fmt(coupon_ctx["platform"], decimals), fmt(coupon_ctx["agent"], decimals),
                    fmt(coupon_ctx["merchant"], decimals), _now_iso(), _now_iso(),
                ),
            )
            check_stage_fault("FAIL_MID_CREATE")
            result = {"ok": True, "order_id": order_id, "duplicate": False, "status": "CREATED"}
            self._record_event(conn, event_id, order_id, "CREATE", payload, "CREATED", result)
            final_status = self._drain_pending(conn, order_id)
            if final_status:
                result["status"] = final_status
        return 200, result

    # ------------------------------------------------------------------
    # #08 完单履约结算
    # ------------------------------------------------------------------
    def _apply_complete(self, conn, order: dict, payload: dict, event_id=None) -> dict:
        rule = self._rule_by_id(conn, order["rule_id"])
        if rule is None:
            raise ValueError(f"规则缺失: {order['rule_id']}")
        decimals = int(order["currency_decimals"])
        lines = _loads(order["lines"], []) or []
        dp = _loads(order["delivery_pricing"], {}) or {}
        fx = to_decimal(order["fx_rate"], Decimal(1)) or Decimal(1)
        terms = _loads(order["terms"], {}) or {}
        tiers = terms.get("tiers") or _loads(rule.get("commission_tiers"), []) or []
        by_line = terms.get("coupon_line_discounts") or {}
        tax, net_goods, breakdown, goods_gross, effective_gross = billing.compute_tax_ex(
            lines, rule, by_line, order["tax_charged"], fx, decimals)
        completed_at = payload.get("completed_at") or _now_iso()
        recorded_at = payload.get("recorded_at") or _now_iso()
        period_month = _month_of(completed_at)
        prior_gmv = self._monthly_net_gmv(conn, order["merchant_id"], period_month)
        ext = _loads(rule.get("ext_config"), {}) or {}
        if ext.get("commission_base_mode") == "GROSS_EX_TAX":
            _t, gross_net, _b, _g = compute_tax(lines, rule, order["tax_charged"], fx, decimals)
            commission_base = gross_net
        else:
            commission_base = net_goods
        raw_platform, raw_agent = billing.progressive_commission_segment(tiers, prior_gmv, commission_base)
        platform_commission = quantize(raw_platform, decimals)
        agent_commission = quantize(raw_agent, decimals)
        conn.execute(
            "UPDATE orders SET status='COMPLETED', net_goods=?, tax_amount=?, period_month=?, goods_gross=?, "
            "platform_commission=?, agent_commission=?, commission_platform=?, commission_agent=?, updated_at=? WHERE order_id=?",
            (fmt(net_goods, decimals), fmt(tax, decimals), period_month, fmt(goods_gross, decimals),
             fmt(platform_commission, decimals), fmt(agent_commission, decimals),
             fmt(platform_commission, decimals), fmt(agent_commission, decimals), _now_iso(), order["order_id"]),
        )
        check_stage_fault("FAIL_MID_SETTLEMENT")
        rider_total, gold = self._rider_total(conn, order["rider_id"], dp, rule, fx, decimals)
        delivery_fee = quantize(to_decimal(dp.get("customer_delivery_fee"), ZERO) * fx, decimals)
        rider_subsidy = max(ZERO, rider_total - delivery_fee)
        platform_net = platform_commission - rider_subsidy
        customer_paid = quantize(to_decimal(order["customer_paid"], ZERO) * fx, decimals)
        merchant_net = customer_paid - tax - platform_net - agent_commission - rider_total
        coupon_discount = to_decimal(order["coupon_discount"], ZERO)
        coupon_platform = to_decimal(order["coupon_platform_share"], ZERO)
        coupon_agent = to_decimal(order["coupon_agent_share"], ZERO)
        coupon_merchant = to_decimal(order["coupon_merchant_share"], ZERO)
        platform_net = platform_net - coupon_platform
        agent_net = agent_commission - coupon_agent
        merchant_net = customer_paid - tax - platform_net - agent_net - rider_total
        splits = {
            "customer_paid": fmt(customer_paid, decimals),
            "merchant_net": fmt(merchant_net, decimals),
            "platform_net": fmt(platform_net, decimals),
            "agent_net": fmt(agent_net, decimals),
            "rider_net": fmt(rider_total, decimals),
            "tax_amount": fmt(tax, decimals),
        }
        components = {
            "net_goods": fmt(net_goods, decimals), "goods_gross": fmt(goods_gross, decimals),
            "effective_gross": fmt(effective_gross, decimals), "tax": fmt(tax, decimals),
            "platform_commission": fmt(platform_commission, decimals),
            "agent_commission": fmt(agent_commission, decimals),
            "platform_net": fmt(platform_net, decimals), "agent_net": fmt(agent_net, decimals),
            "rider_net": fmt(rider_total, decimals), "rider_base": fmt(to_decimal(dp.get("rider_base_fee"), ZERO) * fx, decimals),
            "delivery_fee": fmt(delivery_fee, decimals), "rider_subsidy": fmt(rider_subsidy, decimals),
            "customer_paid": fmt(customer_paid, decimals), "tax_mode": rule.get("tax_mode"),
            "coupon_discount": fmt(coupon_discount, decimals),
            "coupon_platform_share": fmt(coupon_platform, decimals),
            "coupon_agent_share": fmt(coupon_agent, decimals),
            "coupon_merchant_share": fmt(coupon_merchant, decimals),
            "tiers_source": terms.get("source", "RULE"),
        }
        self._record_settlement(conn, order, "SETTLEMENT", completed_at, recorded_at, splits, breakdown, net_goods, rule, components=components)
        growth = getattr(self, "growth", None)
        if growth is not None:
            growth.drain_pending_refunds(conn, order["order_id"])
        result = {
            "ok": True,
            "order_id": order["order_id"],
            "duplicate": False,
            "status": "COMPLETED",
            "settlement_currency": order["settlement_currency"],
            "splits": splits,
        }
        self._record_event(conn, event_id, order["order_id"], "COMPLETE", payload, "COMPLETED", result)
        return result

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = payload.get("event_id")
        with self.db.transaction() as conn:
            duplicate = self._duplicate_result(conn, event_id)
            if duplicate is not None:
                return 200, duplicate
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                result = {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
                self._stash_event(conn, event_id, order_id, "COMPLETE", payload, result)
                return 202, result
            if order["status"] == "COMPLETED":
                settlement = conn.execute("SELECT * FROM settlements WHERE order_id=?", (order_id,)).fetchone()
                result = {
                    "ok": True, "order_id": order_id, "duplicate": True, "status": "COMPLETED",
                    "settlement_currency": order["settlement_currency"],
                    "splits": _loads(settlement["splits"], {}) if settlement else {},
                }
                self._record_event(conn, event_id, order_id, "COMPLETE", payload, "COMPLETED", result)
                return 200, result
            if order["status"] == "CANCELLED":
                return 409, {"ok": False, "error": "ORDER_CANCELLED"}
            result = self._apply_complete(conn, order, payload, event_id=event_id)
        return 200, result

    # ------------------------------------------------------------------
    # #09 订单取消与违约餐损结算
    # ------------------------------------------------------------------
    def _apply_cancel(self, conn, order: dict, payload: dict, event_id=None) -> dict:
        rule = self._rule_by_id(conn, order["rule_id"])
        if rule is None:
            raise ValueError(f"规则缺失: {order['rule_id']}")
        decimals = int(order["currency_decimals"])
        lines = _loads(order["lines"], []) or []
        dp = _loads(order["delivery_pricing"], {}) or {}
        fx = to_decimal(order["fx_rate"], Decimal(1)) or Decimal(1)
        stage = payload.get("stage")
        fault = payload.get("fault_party")
        cancelled_at = payload.get("cancelled_at") or _now_iso()
        recorded_at = payload.get("recorded_at") or _now_iso()
        categories = [line.get("category") for line in lines]
        delivery_fee = quantize(to_decimal(dp.get("customer_delivery_fee"), ZERO) * fx, decimals)
        rider_total, _gold = self._rider_total(conn, order["rider_id"], dp, rule, fx, decimals)

        tax_amount = ZERO
        net_retained = ZERO
        breakdown = _zero_breakdown(categories)
        customer_paid = ZERO
        merchant_net = ZERO
        platform_net = ZERO
        agent_net = ZERO
        rider_net = ZERO

        if fault != "CUSTOMER" and fault != "MERCHANT":
            # 平台责任：全额退款，五方净额全为 0
            pass
        elif fault == "MERCHANT":
            if stage == "RIDER_PICKED_UP":
                rider_base = quantize(to_decimal(dp.get("rider_base_fee"), ZERO) * fx, decimals)
                rider_net = rider_base
                merchant_net = -rider_base
        else:  # CUSTOMER
            if stage == "BEFORE_ACCEPT":
                pass
            else:
                ratio = Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")
                tax_amount, net_retained, breakdown = compute_retained_tax(lines, rule, ratio, fx, decimals)
                if stage == "RIDER_PICKED_UP":
                    rider_net = rider_total
                    delivery_borne = delivery_fee
                else:
                    rider_net = ZERO
                    delivery_borne = ZERO
                customer_paid = net_retained + tax_amount + delivery_borne
                period_month = _month_of(cancelled_at)
                cumulative = self._monthly_net_gmv(conn, order["merchant_id"], period_month)
                tier = match_tier(_loads(rule["commission_tiers"], []) or [], cumulative)
                platform_rate = to_decimal(tier.get("platform_rate"), ZERO) if tier else ZERO
                agent_rate = to_decimal(tier.get("agent_rate"), ZERO) if tier else ZERO
                platform_commission = quantize(net_retained * platform_rate, decimals)
                agent_commission = quantize(net_retained * agent_rate, decimals)
                rider_subsidy = max(ZERO, rider_net - delivery_borne)
                platform_net = platform_commission - rider_subsidy
                agent_net = agent_commission
                merchant_net = customer_paid - tax_amount - platform_net - agent_net - rider_net

        splits = {
            "customer_paid": fmt(customer_paid, decimals),
            "merchant_net": fmt(merchant_net, decimals),
            "platform_net": fmt(platform_net, decimals),
            "agent_net": fmt(agent_net, decimals),
            "rider_net": fmt(rider_net, decimals),
            "tax_amount": fmt(tax_amount, decimals),
        }
        conn.execute(
            "UPDATE orders SET status='CANCELLED', updated_at=? WHERE order_id=?",
            (_now_iso(), order["order_id"]),
        )
        check_stage_fault("FAIL_MID_SETTLEMENT")
        self._record_settlement(conn, order, "CANCELLATION", cancelled_at, recorded_at, splits, breakdown, net_retained, rule)
        result = {
            "ok": True,
            "order_id": order["order_id"],
            "duplicate": False,
            "status": "CANCELLED",
            "settlement_currency": order["settlement_currency"],
            "splits": splits,
        }
        self._record_event(conn, event_id, order["order_id"], "CANCEL", payload, "CANCELLED", result)
        if stage == "BEFORE_ACCEPT" or fault == "PLATFORM":
            self._restore_coupons(conn, order)
        return result

    def _restore_coupons(self, conn, order: dict) -> None:
        """BEFORE_ACCEPT / 平台责任全额无责取消：券退回可用状态并退还活动预算。"""
        items = _loads(order["coupons"], []) or []
        if not items:
            return
        decimals = int(order["currency_decimals"])
        for item in items:
            coupon_id = item.get("coupon_id")
            campaign_id = item.get("campaign_id")
            discount = to_decimal(item.get("discount_amount"), ZERO)
            p_ratio = to_decimal(item.get("platform_ratio"), ZERO)
            a_ratio = to_decimal(item.get("agent_ratio"), ZERO)
            p_amt = quantize(discount * p_ratio, decimals)
            a_amt = quantize(discount * a_ratio, decimals)
            conn.execute("UPDATE coupons SET status='ISSUED', used_at=NULL, order_id=NULL WHERE coupon_id=?", (coupon_id,))
            conn.execute(
                "UPDATE campaigns SET budget_used=MAX(0, budget_used-?), updated_at=? WHERE campaign_id=?",
                (fmt(p_amt + a_amt, decimals), _now_iso(), campaign_id),
            )

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = payload.get("event_id")
        stage = payload.get("stage")
        fault = payload.get("fault_party")
        if stage not in CANCEL_STAGES or fault not in FAULT_PARTIES:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "stage/fault_party 非法"}
        with self.db.transaction() as conn:
            duplicate = self._duplicate_result(conn, event_id)
            if duplicate is not None:
                return 200, duplicate
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                result = {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
                self._stash_event(conn, event_id, order_id, "CANCEL", payload, result)
                return 202, result
            if order["status"] == "COMPLETED":
                return 409, {"ok": False, "error": "ORDER_COMPLETED"}
            if order["status"] == "CANCELLED":
                settlement = conn.execute("SELECT * FROM settlements WHERE order_id=?", (order_id,)).fetchone()
                result = {
                    "ok": True, "order_id": order_id, "duplicate": True, "status": "CANCELLED",
                    "settlement_currency": order["settlement_currency"],
                    "splits": _loads(settlement["splits"], {}) if settlement else {},
                }
                self._record_event(conn, event_id, order_id, "CANCEL", payload, "CANCELLED", result)
                return 200, result
            result = self._apply_cancel(conn, order, payload, event_id=event_id)
        return 200, result

    # ------------------------------------------------------------------
    # #10 担保期满待结算资金释放
    # ------------------------------------------------------------------
    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        release_id = payload.get("release_id")
        if not release_id:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 release_id"}
        country = payload.get("country")
        release_until = payload.get("release_until") or _now_iso()
        recorded_at = payload.get("recorded_at") or _now_iso()
        target = parse_ts(release_until) or datetime.now(timezone.utc)
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM releases WHERE release_id=?", (release_id,)).fetchone()
            if existing is not None:
                return 200, {"ok": True, "release_id": release_id, "released_orders_count": int(existing["released_orders_count"])}
            rows = conn.execute("SELECT * FROM settlements WHERE funds_stage='PENDING'").fetchall()
            count = 0
            for row in rows:
                if country and row["country"] and row["country"] != country:
                    continue
                occurrence = parse_ts(row["occurrence_at"])
                if occurrence is None:
                    continue
                delay = int(row["delay_days"] or 0)
                if occurrence + timedelta(days=delay) <= target:
                    conn.execute(
                        "UPDATE settlements SET funds_stage='SETTLED', released_at=?, release_id=? WHERE order_id=?",
                        (recorded_at, release_id, row["order_id"]),
                    )
                    conn.execute(
                        "UPDATE ledger_entries SET funds_stage='SETTLED', released_at=?, release_id=? WHERE order_id=? AND funds_stage='PENDING'",
                        (recorded_at, release_id, row["order_id"]),
                    )
                    count += 1
                    check_stage_fault("FAIL_MID_RELEASE")
            conn.execute(
                "INSERT INTO releases(release_id, country, release_until, recorded_at, released_orders_count, created_at) VALUES(?,?,?,?,?,?)",
                (release_id, country, release_until, recorded_at, count, _now_iso()),
            )
        return 200, {"ok": True, "release_id": release_id, "released_orders_count": count}

    # ------------------------------------------------------------------
    # #11 实体多资金池账户查询
    # ------------------------------------------------------------------
    def _party_delta(self, row, entity_id: str) -> Decimal:
        if entity_id == PLATFORM_ENTITY:
            return to_decimal(row["platform_delta"], ZERO)
        if (entity_id or "").startswith(TAX_PREFIX):
            suffix = entity_id[len(TAX_PREFIX):]
            if suffix and row["country"] and row["country"] != suffix:
                return ZERO
            return to_decimal(row["tax_delta"], ZERO)
        total = ZERO
        if row["merchant_id"] == entity_id:
            total += to_decimal(row["merchant_delta"], ZERO)
        if row["agent_id"] == entity_id:
            total += to_decimal(row["agent_delta"], ZERO)
        if row["rider_id"] == entity_id:
            total += to_decimal(row["rider_delta"], ZERO)
        return total

    def _sum_party(self, conn, entity_id: str, currency: str, as_of):
        target = parse_ts(as_of) if as_of else None
        rows = conn.execute("SELECT * FROM ledger_entries WHERE currency=?", (currency,)).fetchall()
        pending = ZERO
        settled = ZERO
        for row in rows:
            occurred = parse_ts(row["occurred_at"])
            if target is not None and occurred is not None and occurred > target:
                continue
            stage = row["funds_stage"]
            released = parse_ts(row["released_at"])
            if target is not None and stage == "SETTLED" and released is not None and released > target:
                stage = "PENDING"
            delta = self._party_delta(row, entity_id)
            if delta == ZERO:
                continue
            if stage == "SETTLED":
                settled += delta
            else:
                pending += delta
        return pending, settled

    def _available_and_debt(self, conn, entity_id: str, currency: str) -> tuple[Decimal, Decimal]:
        """统一计算可用余额与穿仓欠款（含已提现/提现中/冻结扣减）。"""
        pending, settled = self._sum_party(conn, entity_id, currency, None)
        settled_balance = max(ZERO, settled)
        row = conn.execute(
            "SELECT frozen_balance, withdrawn_total, pending_withdrawal FROM account_frozen WHERE entity_id=? AND currency=?",
            (entity_id, currency),
        ).fetchone()
        frozen = to_decimal(row["frozen_balance"], ZERO) if row else ZERO
        withdrawn = to_decimal(row["withdrawn_total"], ZERO) if row else ZERO
        pending_wd = to_decimal(row["pending_withdrawal"], ZERO) if row else ZERO
        debt = max(ZERO, -pending) + max(ZERO, -settled)
        available = max(ZERO, settled_balance - withdrawn - pending_wd - frozen)
        return available, debt

    def get_account_balance(self, entity_id: str, query: dict) -> tuple[int, dict]:
        currency = query.get("currency")
        if not currency:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 currency"}
        as_of = query.get("as_of")
        actor = get_actor_id()
        with self._read() as conn:
            if not self._can_view_entity(conn, actor, entity_id):
                return 403, {"ok": False, "error": "FORBIDDEN"}
            decimals = self._decimals_for_currency(conn, currency)
            pending, settled = self._sum_party(conn, entity_id, currency, as_of)
            pending_balance = max(ZERO, pending)
            settled_balance = max(ZERO, settled)
            debt_balance = max(ZERO, -pending) + max(ZERO, -settled)
            frozen_row = conn.execute(
                "SELECT frozen_balance, withdrawn_total, pending_withdrawal FROM account_frozen WHERE entity_id=? AND currency=?",
                (entity_id, currency),
            ).fetchone()
            frozen = to_decimal(frozen_row["frozen_balance"], ZERO) if frozen_row else ZERO
            withdrawn = to_decimal(frozen_row["withdrawn_total"], ZERO) if frozen_row else ZERO
            pending_wd = to_decimal(frozen_row["pending_withdrawal"], ZERO) if frozen_row else ZERO
            available = max(ZERO, settled_balance - withdrawn - pending_wd - frozen)
        return 200, {
            "ok": True,
            "entity_id": entity_id,
            "currency": currency,
            "as_of": as_of,
            "pending_balance": fmt(pending_balance, decimals),
            "settled_balance": fmt(settled_balance, decimals),
            "frozen_balance": fmt(frozen, decimals),
            "debt_balance": fmt(debt_balance, decimals),
            "withdrawn_total": fmt(withdrawn, decimals),
            "pending_withdrawal": fmt(pending_wd, decimals),
            "available_balance": fmt(available, decimals),
        }

    # ------------------------------------------------------------------
    # #12 单笔订单拆解与账本解释
    # ------------------------------------------------------------------
    def explain_order(self, order_id: str, query: dict) -> tuple[int, dict]:
        actor = get_actor_id()
        as_of = query.get("as_of")
        target = parse_ts(as_of) if as_of else None
        with self._read() as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                return 404, {"ok": False, "error": "NOT_FOUND"}
            if not self._is_allowed(conn, actor, order["store_id"]):
                return 403, {"ok": False, "error": "FORBIDDEN"}
            settlement = conn.execute("SELECT * FROM settlements WHERE order_id=?", (order_id,)).fetchone()
            entry_rows = conn.execute("SELECT * FROM ledger_entries WHERE order_id=? ORDER BY id", (order_id,)).fetchall()
            entries = []
            for row in entry_rows:
                occurred = parse_ts(row["occurred_at"])
                if target is not None and occurred is not None and occurred > target:
                    continue
                entries.append({
                    "entry_id": row["entry_id"],
                    "order_id": row["order_id"],
                    "entry_type": row["entry_type"],
                    "period": row["period"],
                    "currency": row["currency"],
                    "merchant_id": row["merchant_id"],
                    "agent_id": row["agent_id"],
                    "rider_id": row["rider_id"],
                    "merchant_delta": row["merchant_delta"],
                    "platform_delta": row["platform_delta"],
                    "agent_delta": row["agent_delta"],
                    "rider_delta": row["rider_delta"],
                    "tax_delta": row["tax_delta"],
                    "customer_cash_delta": row["customer_cash_delta"],
                    "occurred_at": row["occurred_at"],
                    "recorded_at": row["recorded_at"],
                    "explanation": row["explanation"],
                })
            current_merchant, current_agent = self._annotate(conn, order["store_id"])
            splits = _loads(settlement["splits"], {}) if settlement else {}
            net_splits = {key: splits.get(key, fmt(ZERO, int(order["currency_decimals"]))) for key in _SPLIT_KEYS}
            raw_stage = settlement["funds_stage"] if settlement else "PENDING"
            funds_stage = "RELEASED" if raw_stage in ("SETTLED", "RELEASED") else "PENDING"
            return 200, {
                "ok": True,
                "order_id": order_id,
                "status": order["status"],
                "funds_stage": funds_stage,
                "as_of": as_of,
                "settlement_currency": order["settlement_currency"],
                "fx_rate_used": fmt(to_decimal(order["fx_rate"], Decimal(1)), 4),
                "rule_id_used": order["rule_id"],
                "attribution": {
                    "store_id": order["store_id"],
                    "merchant_id_at_occurrence": order["merchant_id"],
                    "agent_id_at_occurrence": order["agent_id"],
                    "current_merchant_id": current_merchant,
                    "current_agent_id": current_agent,
                },
                "tax_breakdown": _loads(settlement["tax_breakdown"], {}) if settlement else {},
                "net_splits": net_splits,
                "ledger_entries": entries,
            }
