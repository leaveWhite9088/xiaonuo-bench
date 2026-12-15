# -*- coding: utf-8 -*-
"""组织树、门店状态、骑手档案、国家规则与权限判定服务。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from db import (
    DatabaseManager,
    FaultInjectedError,
    check_stage_fault,
    get_fault_after_writes,
    get_fault_stage,
    get_writes_in_request,
)
from money import (
    ApiError,
    iso_to_str,
    now_iso,
    parse_decimal,
    parse_ts,
)
from settle_math import RuleView, view_rule


VALID_NODE_TYPES = {"HQ", "AGENT", "MERCHANT", "STORE"}
VALID_STORE_STATUS = {"ACTIVE", "PAUSED", "CLOSED"}
VALID_RIDER_TIERS = {"STANDARD", "GOLD", "NEWBIE"}
VALID_TAX_MODES = {"INCLUSIVE", "EXCLUSIVE"}


def norm_ts(value, field: str = "timestamp") -> str:
    dt = parse_ts(value)
    if dt is None:
        raise ApiError(400, "INVALID_TIMESTAMP", f"{field} is required")
    return iso_to_str(dt)


def norm_ts_or(value, fallback: str, field: str = "timestamp") -> str:
    if value is None or str(value).strip() == "":
        return fallback
    return norm_ts(value, field)


def _int_field(value, field: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool):
        raise ApiError(400, "INVALID_VALUE", f"{field} must be integer")
    try:
        if isinstance(value, float):
            raise ValueError
        v = int(value)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "INVALID_VALUE", f"{field} must be integer") from exc
    if v < minimum:
        raise ApiError(400, "INVALID_VALUE", f"{field} must be >= {minimum}")
    return v


class OrgService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # #01 组织节点注册与变更
    # ------------------------------------------------------------------
    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        if not isinstance(payload, dict):
            raise ApiError(400, "INVALID_BODY", "request body must be object")
        change_id = str(payload.get("change_id") or "").strip()
        node_id = str(payload.get("node_id") or "").strip()
        if not change_id or not node_id:
            raise ApiError(400, "INVALID_BODY", "change_id and node_id are required")
        node_type = str(payload.get("node_type") or "").upper()
        if node_type not in VALID_NODE_TYPES:
            raise ApiError(400, "INVALID_NODE_TYPE", f"invalid node_type {node_type}")
        parent_id = payload.get("parent_id")
        if parent_id is not None:
            parent_id = str(parent_id).strip() or None
        country = payload.get("country")
        if country is not None:
            country = str(country).strip().upper()
        effective_from = norm_ts(payload.get("effective_from"), "effective_from")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        metadata = payload.get("metadata")
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, (dict, list)):
            raise ApiError(400, "INVALID_BODY", "metadata must be object")
        metadata_json = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
        response = {
            "ok": True,
            "node_id": node_id,
            "node_type": node_type,
            "parent_id": parent_id,
            "effective_from": effective_from,
        }
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT response_json FROM org_changes WHERE change_id=?", (change_id,)
            ).fetchone()
            if existing is not None:
                return 200, json.loads(existing["response_json"])
            conn.execute(
                "INSERT INTO org_versions(change_id,node_id,node_type,parent_id,country,"
                "effective_from,recorded_at,metadata_json) VALUES (?,?,?,?,?,?,?,?)",
                (change_id, node_id, node_type, parent_id, country, effective_from,
                 recorded_at, metadata_json),
            )
            conn.execute(
                "INSERT INTO org_nodes(node_id,node_type,parent_id,country,effective_from,"
                "recorded_at,metadata_json) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(node_id) DO UPDATE SET node_type=excluded.node_type, "
                "parent_id=excluded.parent_id, country=excluded.country, "
                "effective_from=excluded.effective_from, recorded_at=excluded.recorded_at, "
                "metadata_json=excluded.metadata_json",
                (node_id, node_type, parent_id, country, effective_from, recorded_at,
                 metadata_json),
            )
            conn.execute(
                "INSERT INTO org_changes(change_id,node_id,response_json,created_at) "
                "VALUES (?,?,?,?)",
                (change_id, node_id, json.dumps(response, ensure_ascii=False), recorded_at),
            )
        return 200, response

    # ------------------------------------------------------------------
    # 组织查询辅助
    # ------------------------------------------------------------------
    def _org_view(self, conn, as_of: str | None) -> dict[str, dict[str, Any]]:
        if as_of is None:
            rows = conn.execute("SELECT * FROM org_nodes").fetchall()
            return {
                r["node_id"]: {
                    "node_id": r["node_id"],
                    "node_type": r["node_type"],
                    "parent_id": r["parent_id"],
                    "country": r["country"],
                    "effective_from": r["effective_from"],
                    "recorded_at": r["recorded_at"],
                }
                for r in rows
            }
        rows = conn.execute(
            "SELECT * FROM org_versions WHERE effective_from <= ? "
            "ORDER BY effective_from ASC, recorded_at ASC, id ASC",
            (as_of,),
        ).fetchall()
        view: dict[str, dict[str, Any]] = {}
        for r in rows:
            view[r["node_id"]] = {
                "node_id": r["node_id"],
                "node_type": r["node_type"],
                "parent_id": r["parent_id"],
                "country": r["country"],
                "effective_from": r["effective_from"],
                "recorded_at": r["recorded_at"],
            }
        return view

    def get_node_at(self, conn, node_id: str, as_of: str | None = None) -> dict | None:
        return self._org_view(conn, as_of).get(node_id)

    def current_ancestors(self, conn, node_id: str) -> list[str]:
        """返回 [node_id, parent, grandparent, ...]（仅当前组织树）。"""
        chain: list[str] = []
        seen: set[str] = set()
        cur = node_id
        while cur and cur not in seen:
            row = conn.execute(
                "SELECT node_id,parent_id FROM org_nodes WHERE node_id=?", (cur,)
            ).fetchone()
            if row is None:
                break
            chain.append(row["node_id"])
            seen.add(row["node_id"])
            cur = row["parent_id"]
        return chain

    def is_ancestor_or_self(self, conn, actor_id: str | None, target_id: str) -> bool:
        actor = (actor_id or "HQ").strip() or "HQ"
        if actor == "HQ":
            return True
        if actor == target_id:
            return True
        return actor in self.current_ancestors(conn, target_id)

    def can_access_entity(self, conn, actor_id: str | None, entity_id: str) -> bool:
        actor = (actor_id or "HQ").strip() or "HQ"
        if actor == "HQ" or actor == entity_id:
            return True
        if actor in self.current_ancestors(conn, entity_id):
            return True
        # 骑手挂在区域代理名下：代理及其上级可查看
        rider = conn.execute(
            "SELECT agent_id FROM riders WHERE rider_id=?", (entity_id,)
        ).fetchone()
        if rider is not None and rider["agent_id"]:
            if actor == rider["agent_id"] or actor in self.current_ancestors(conn, rider["agent_id"]):
                return True
        return False

    def get_org_tree(self, org_id: str, query: dict[str, str], actor_id: str | None) -> tuple[int, dict]:
        as_of_raw = query.get("as_of")
        as_of = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            view = self._org_view(conn, as_of)
            target = view.get(org_id)
            if target is None:
                raise ApiError(404, "NOT_FOUND", f"org {org_id} not found")
            # 权限使用当前组织树判定（防止历史版本造成越权）
            if not self.is_ancestor_or_self(conn, actor_id, org_id):
                raise ApiError(403, "FORBIDDEN")
            children_map: dict[str, list[dict]] = {}
            for node in view.values():
                pid = node["parent_id"]
                if pid is not None:
                    children_map.setdefault(pid, []).append(node)
            for lst in children_map.values():
                lst.sort(key=lambda n: n["node_id"])

            def build(node_id: str) -> list[dict]:
                out = []
                for child in children_map.get(node_id, []):
                    out.append({
                        "node_id": child["node_id"],
                        "node_type": child["node_type"],
                        "parent_id": child["parent_id"],
                        "country": child["country"],
                        "children": build(child["node_id"]),
                    })
                return out

            descendants: list[str] = []

            def collect(node_id: str) -> None:
                for child in children_map.get(node_id, []):
                    descendants.append(child["node_id"])
                    collect(child["node_id"])

            collect(org_id)
            return 200, {
                "ok": True,
                "org_id": org_id,
                "node_type": target["node_type"],
                "descendant_ids": descendants,
                "children": build(org_id),
            }

    # ------------------------------------------------------------------
    # #03 门店营业状态变更
    # ------------------------------------------------------------------
    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        if not event_id:
            raise ApiError(400, "INVALID_BODY", "event_id is required")
        status = str(payload.get("status") or "").upper()
        if status not in VALID_STORE_STATUS:
            raise ApiError(400, "INVALID_STATUS", f"invalid status {status}")
        reason = payload.get("reason")
        effective_from = norm_ts(payload.get("effective_from"), "effective_from")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        response = {"ok": True, "store_id": store_id, "status": status}
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT response_json FROM store_status_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if existing is not None:
                return 200, json.loads(existing["response_json"])
            node = conn.execute(
                "SELECT node_id FROM org_nodes WHERE node_id=?", (store_id,)
            ).fetchone()
            if node is None:
                raise ApiError(404, "NOT_FOUND", f"store {store_id} not found")
            conn.execute(
                "INSERT INTO store_status_events(event_id,store_id,status,reason,"
                "effective_from,recorded_at,response_json) VALUES (?,?,?,?,?,?,?)",
                (event_id, store_id, status, None if reason is None else str(reason),
                 effective_from, recorded_at, json.dumps(response, ensure_ascii=False)),
            )
        return 200, response

    def store_status_at(self, conn, store_id: str, at_ts: str) -> str:
        row = conn.execute(
            "SELECT status FROM store_status_events WHERE store_id=? AND effective_from <= ? "
            "ORDER BY effective_from DESC, recorded_at DESC, rowid DESC LIMIT 1",
            (store_id, at_ts),
        ).fetchone()
        return row["status"] if row is not None else "ACTIVE"

    # ------------------------------------------------------------------
    # #04 骑手档案
    # ------------------------------------------------------------------
    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        rider_id = str(payload.get("rider_id") or "").strip()
        if not rider_id:
            raise ApiError(400, "INVALID_BODY", "rider_id is required")
        agent_id = payload.get("agent_id")
        if agent_id is not None:
            agent_id = str(agent_id).strip() or None
        country = payload.get("country")
        if country is not None:
            country = str(country).strip().upper()
        tier = str(payload.get("tier") or "STANDARD").upper()
        if tier not in VALID_RIDER_TIERS:
            raise ApiError(400, "INVALID_TIER", f"invalid tier {tier}")
        effective_from = norm_ts(payload.get("effective_from"), "effective_from")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        response = {
            "ok": True,
            "rider_id": rider_id,
            "agent_id": agent_id,
            "tier": tier,
        }
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO rider_versions(rider_id,agent_id,country,tier,effective_from,"
                "recorded_at) VALUES (?,?,?,?,?,?)",
                (rider_id, agent_id, country, tier, effective_from, recorded_at),
            )
            conn.execute(
                "INSERT INTO riders(rider_id,agent_id,country,tier,effective_from,recorded_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(rider_id) DO UPDATE SET "
                "agent_id=excluded.agent_id, country=excluded.country, tier=excluded.tier, "
                "effective_from=excluded.effective_from, recorded_at=excluded.recorded_at",
                (rider_id, agent_id, country, tier, effective_from, recorded_at),
            )
        return 200, response

    def rider_tier_at(self, conn, rider_id: str | None, at_ts: str) -> str:
        if not rider_id:
            return "STANDARD"
        row = conn.execute(
            "SELECT tier FROM rider_versions WHERE rider_id=? AND effective_from <= ? "
            "ORDER BY effective_from DESC, recorded_at DESC, id DESC LIMIT 1",
            (rider_id, at_ts),
        ).fetchone()
        if row is not None:
            return row["tier"]
        cur = conn.execute(
            "SELECT tier, effective_from FROM riders WHERE rider_id=?", (rider_id,)
        ).fetchone()
        if cur is not None and cur["effective_from"] <= at_ts:
            return cur["tier"]
        return "STANDARD"

    # ------------------------------------------------------------------
    # #05 / #06 国家规则
    # ------------------------------------------------------------------
    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        rule_id = str(payload.get("rule_id") or "").strip()
        if not rule_id:
            raise ApiError(400, "INVALID_BODY", "rule_id is required")
        country = str(payload.get("country") or "").strip().upper()
        if not country:
            raise ApiError(400, "INVALID_BODY", "country is required")
        settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
        if not settlement_currency:
            raise ApiError(400, "INVALID_BODY", "settlement_currency is required")
        decimals = _int_field(payload.get("currency_decimals"), "currency_decimals", minimum=0)
        if decimals > 8:
            raise ApiError(400, "INVALID_VALUE", "currency_decimals too large")
        effective_from = norm_ts(payload.get("effective_from"), "effective_from")
        effective_to = payload.get("effective_to")
        if effective_to is not None:
            effective_to = norm_ts(effective_to, "effective_to")
            if effective_to <= effective_from:
                raise ApiError(400, "INVALID_VALUE", "effective_to must be after effective_from")
        published_at = norm_ts_or(payload.get("published_at"), effective_from, "published_at")
        tax_mode = str(payload.get("tax_mode") or "").upper()
        if tax_mode not in VALID_TAX_MODES:
            raise ApiError(400, "INVALID_TAX_MODE", f"invalid tax_mode {tax_mode}")

        default_raw = payload.get("default_tax_rate")
        if default_raw is None:
            default_raw = payload.get("tax_rate")
        default_rate = parse_decimal(default_raw, "default_tax_rate")
        if default_rate > 1:
            raise ApiError(400, "INVALID_AMOUNT", "default_tax_rate must be <= 1")

        cats_raw = payload.get("category_tax_rates") or {}
        if not isinstance(cats_raw, dict):
            raise ApiError(400, "INVALID_BODY", "category_tax_rates must be object")
        cats: dict[str, str] = {}
        for k, v in cats_raw.items():
            if v is None:
                continue
            rate = parse_decimal(v, f"category_tax_rates.{k}")
            if rate > 1:
                raise ApiError(400, "INVALID_AMOUNT", f"category rate {k} must be <= 1")
            cats[str(k)] = str(rate)

        delay = _int_field(payload.get("settlement_delay_days", 0), "settlement_delay_days", minimum=0)

        tiers_raw = payload.get("commission_tiers") or []
        if not isinstance(tiers_raw, list):
            raise ApiError(400, "INVALID_BODY", "commission_tiers must be list")
        tiers: list[dict] = []
        for i, t in enumerate(tiers_raw):
            if not isinstance(t, dict):
                raise ApiError(400, "INVALID_BODY", f"commission_tiers[{i}] must be object")
            mn = parse_decimal(t.get("min_gmv", "0"), f"commission_tiers[{i}].min_gmv", default="0")
            mx_raw = t.get("max_gmv")
            mx = parse_decimal(mx_raw, f"commission_tiers[{i}].max_gmv") if mx_raw is not None else None
            pr = parse_decimal(t.get("platform_rate", "0"), f"commission_tiers[{i}].platform_rate", default="0")
            ar = parse_decimal(t.get("agent_rate", "0"), f"commission_tiers[{i}].agent_rate", default="0")
            if pr > 1 or ar > 1:
                raise ApiError(400, "INVALID_AMOUNT", "commission rates must be <= 1")
            tiers.append({
                "min_gmv": str(mn),
                "max_gmv": None if mx is None else str(mx),
                "platform_rate": str(pr),
                "agent_rate": str(ar),
            })

        annual_raw = payload.get("annual_rebate_tiers") or []
        if not isinstance(annual_raw, list):
            raise ApiError(400, "INVALID_BODY", "annual_rebate_tiers must be list")
        annual: list[dict] = []
        for i, t in enumerate(annual_raw):
            if not isinstance(t, dict):
                raise ApiError(400, "INVALID_BODY", f"annual_rebate_tiers[{i}] must be object")
            mn = parse_decimal(t.get("min_annual_gmv", "0"), f"annual_rebate_tiers[{i}].min_annual_gmv", default="0")
            rr = parse_decimal(t.get("rebate_rate", "0"), f"annual_rebate_tiers[{i}].rebate_rate", default="0")
            if rr > 1:
                raise ApiError(400, "INVALID_AMOUNT", "rebate_rate must be <= 1")
            annual.append({"min_annual_gmv": str(mn), "rebate_rate": str(rr)})

        ext_config = payload.get("ext_config") or {}
        if not isinstance(ext_config, dict):
            raise ApiError(400, "INVALID_BODY", "ext_config must be object")

        recorded_at = now_iso()
        response = {"ok": True, "rule_id": rule_id}
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO rules(rule_id,country,settlement_currency,currency_decimals,"
                "effective_from,effective_to,published_at,recorded_at,tax_mode,default_tax_rate,"
                "category_tax_rates_json,settlement_delay_days,commission_tiers_json,"
                "annual_rebate_tiers_json,ext_config_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(rule_id) DO UPDATE SET country=excluded.country, "
                "settlement_currency=excluded.settlement_currency, "
                "currency_decimals=excluded.currency_decimals, "
                "effective_from=excluded.effective_from, effective_to=excluded.effective_to, "
                "published_at=excluded.published_at, recorded_at=excluded.recorded_at, "
                "tax_mode=excluded.tax_mode, default_tax_rate=excluded.default_tax_rate, "
                "category_tax_rates_json=excluded.category_tax_rates_json, "
                "settlement_delay_days=excluded.settlement_delay_days, "
                "commission_tiers_json=excluded.commission_tiers_json, "
                "annual_rebate_tiers_json=excluded.annual_rebate_tiers_json, "
                "ext_config_json=excluded.ext_config_json",
                (
                    rule_id, country, settlement_currency, decimals, effective_from, effective_to,
                    published_at, recorded_at, tax_mode, str(default_rate),
                    json.dumps(cats, ensure_ascii=False, sort_keys=True), delay,
                    json.dumps(tiers, ensure_ascii=False), json.dumps(annual, ensure_ascii=False),
                    json.dumps(ext_config, ensure_ascii=False, sort_keys=True),
                ),
            )
        return 200, response

    def get_active_rule(self, query: dict[str, str], actor_id: str | None = None) -> tuple[int, dict]:
        country = str(query.get("country") or "").strip().upper()
        if not country:
            raise ApiError(400, "INVALID_QUERY", "country is required")
        at_raw = query.get("at")
        at_norm = norm_ts(at_raw, "at") if at_raw else now_iso()
        as_of_raw = query.get("as_of")
        as_of_norm = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            row = self.find_active_rule_row(conn, country, at_norm, as_of_norm)
            if row is None:
                raise ApiError(404, "RULE_NOT_FOUND", f"no active rule for {country}")
            return 200, {
                "ok": True,
                "rule_id": row["rule_id"],
                "country": row["country"],
                "settlement_currency": row["settlement_currency"],
                "currency_decimals": int(row["currency_decimals"]),
                "tax_mode": row["tax_mode"],
            }

    def find_active_rule_row(self, conn, country: str, at_norm: str, as_of_norm: str | None = None):
        sql = (
            "SELECT * FROM rules WHERE country=? AND effective_from <= ? "
            "AND (effective_to IS NULL OR effective_to > ?) "
        )
        params: list[Any] = [country, at_norm, at_norm]
        if as_of_norm is not None:
            sql += "AND published_at <= ? "
            params.append(as_of_norm)
        sql += "ORDER BY effective_from DESC, published_at DESC, rule_id DESC LIMIT 1"
        return conn.execute(sql, params).fetchone()

    def get_rule_by_id(self, conn, rule_id: str) -> RuleView | None:
        row = conn.execute("SELECT * FROM rules WHERE rule_id=?", (rule_id,)).fetchone()
        return view_rule(row) if row is not None else None

    def store_attribution_at(self, conn, store_id: str, at_ts: str) -> tuple[str | None, str | None]:
        """发生时刻门店所属商家与区域代理（回溯生效版本）。"""
        view = self._org_view(conn, at_ts)
        store = view.get(store_id)
        if store is None:
            return None, None
        merchant_id = store.get("parent_id")
        agent_id = None
        if merchant_id:
            merchant = view.get(merchant_id)
            if merchant is not None:
                agent_id = merchant.get("parent_id")
        return merchant_id, agent_id

    def current_store_attribution(self, conn, store_id: str) -> tuple[str | None, str | None]:
        store = conn.execute(
            "SELECT parent_id FROM org_nodes WHERE node_id=?", (store_id,)
        ).fetchone()
        if store is None:
            return None, None
        merchant_id = store["parent_id"]
        agent_id = None
        if merchant_id:
            merchant = conn.execute(
                "SELECT parent_id FROM org_nodes WHERE node_id=?", (merchant_id,)
            ).fetchone()
            if merchant is not None:
                agent_id = merchant["parent_id"]
        return merchant_id, agent_id


def maybe_inject_mid_fault() -> None:
    """多步写事务中途故障注入：任何 X-Fault-Inject 阶段名或已写满 N 次都会触发回滚。"""
    check_stage_fault("FAIL_MID_SETTLEMENT")
    if get_fault_stage():
        raise FaultInjectedError(f"触发命名中途故障注入: {get_fault_stage()}")
    faw = get_fault_after_writes()
    if faw is not None and faw >= 1 and get_writes_in_request() >= faw:
        raise FaultInjectedError(
            f"X-Fault-After-Writes={faw}: 已完成 {get_writes_in_request()} 次写入，事务中止回滚"
        )
