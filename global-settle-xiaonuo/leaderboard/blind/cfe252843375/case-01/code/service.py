from __future__ import annotations

from contextlib import closing
from datetime import timedelta
from decimal import Decimal
import json
import sqlite3

from common import OrderConflict, error, parse_time
from db import DatabaseManager, check_stage_fault, get_actor_id
from money import MoneyError, ZERO, decimal_value, money, quantize, rate
from round2 import Round2Mixin
from round3 import Round3Mixin


SCHEMA = """
CREATE TABLE IF NOT EXISTS org_nodes (
    node_id TEXT PRIMARY KEY, node_type TEXT NOT NULL, parent_id TEXT,
    country TEXT NOT NULL, effective_from TEXT NOT NULL, recorded_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS org_changes (
    change_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, node_type TEXT NOT NULL,
    parent_id TEXT, country TEXT NOT NULL, effective_from TEXT NOT NULL,
    recorded_at TEXT NOT NULL, metadata_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_org_changes_node ON org_changes(node_id, effective_from, recorded_at);
CREATE TABLE IF NOT EXISTS stores (
    store_id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'ACTIVE'
);
CREATE TABLE IF NOT EXISTS store_status_events (
    event_id TEXT PRIMARY KEY, store_id TEXT NOT NULL, status TEXT NOT NULL,
    reason TEXT, effective_from TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_store_status ON store_status_events(store_id, effective_from, recorded_at);
CREATE TABLE IF NOT EXISTS riders (
    rider_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, country TEXT NOT NULL,
    tier TEXT NOT NULL, effective_from TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rider_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, rider_id TEXT NOT NULL, agent_id TEXT NOT NULL,
    country TEXT NOT NULL, tier TEXT NOT NULL, effective_from TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rider_history ON rider_history(rider_id, effective_from, recorded_at);
CREATE TABLE IF NOT EXISTS rules (
    rule_id TEXT PRIMARY KEY, country TEXT NOT NULL, effective_from TEXT NOT NULL,
    effective_to TEXT, published_at TEXT NOT NULL, payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rules_active ON rules(country, effective_from, published_at);
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY, event_id TEXT NOT NULL, country TEXT NOT NULL,
    store_id TEXT NOT NULL, rider_id TEXT NOT NULL, merchant_id TEXT NOT NULL,
    agent_id TEXT NOT NULL, rule_id TEXT NOT NULL, rule_json TEXT NOT NULL,
    payload_json TEXT NOT NULL, status TEXT NOT NULL, currency TEXT NOT NULL,
    decimals INTEGER NOT NULL, settlement_delay_days INTEGER NOT NULL,
    ordered_at TEXT NOT NULL, recorded_at TEXT NOT NULL, occurred_at TEXT,
    terminal_recorded_at TEXT, funds_stage TEXT NOT NULL DEFAULT 'UNSETTLED',
    splits_json TEXT, tax_json TEXT, net_goods TEXT, release_id TEXT,
    release_recorded_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_release ON orders(country, funds_stage, occurred_at);
CREATE INDEX IF NOT EXISTS idx_orders_merchant_month ON orders(merchant_id, status, occurred_at);
CREATE TABLE IF NOT EXISTS order_events (
    event_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL, response_json TEXT, recorded_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_pending_order_event
    ON order_events(order_id, event_type) WHERE response_json IS NULL;
CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL UNIQUE,
    entry_type TEXT NOT NULL, period TEXT NOT NULL, currency TEXT NOT NULL,
    merchant_id TEXT NOT NULL, agent_id TEXT NOT NULL, rider_id TEXT NOT NULL,
    merchant_delta TEXT NOT NULL, platform_delta TEXT NOT NULL, agent_delta TEXT NOT NULL,
    rider_delta TEXT NOT NULL, tax_delta TEXT NOT NULL, customer_cash_delta TEXT NOT NULL,
    occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL, explanation TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS account_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT, entity_id TEXT NOT NULL, order_id TEXT,
    currency TEXT NOT NULL, entry_type TEXT NOT NULL,
    pending_delta TEXT NOT NULL DEFAULT '0', settled_delta TEXT NOT NULL DEFAULT '0',
    frozen_delta TEXT NOT NULL DEFAULT '0', debt_delta TEXT NOT NULL DEFAULT '0',
    withdrawn_delta TEXT NOT NULL DEFAULT '0', pending_withdrawal_delta TEXT NOT NULL DEFAULT '0',
    occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
    UNIQUE(entity_id, order_id, entry_type)
);
CREATE INDEX IF NOT EXISTS idx_account_balance ON account_entries(entity_id, currency, recorded_at);
CREATE TABLE IF NOT EXISTS releases (
    release_id TEXT PRIMARY KEY, country TEXT NOT NULL, release_until TEXT NOT NULL,
    recorded_at TEXT NOT NULL, released_orders_count INTEGER NOT NULL
);
"""


class SettlementBase:
    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.init_schema()

    def init_schema(self) -> None:
        with closing(self.db.connect()) as conn:
            conn.executescript(SCHEMA)
        self.init_round2_schema()
        self.init_round3_schema()

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    def _effective_rule(self, conn, merchant_id: str, store_id: str, at: str, rule: dict) -> dict:
        return rule

    def _reserve_order_extras(self, conn, payload: dict, rule: dict) -> None:
        return None

    def _after_order_settled(self, conn, order_id: str, status: str) -> None:
        return None

    def _release_account(self, conn, order_row, entity_id: str, amount: str, payload: dict) -> None:
        conn.execute("""INSERT INTO account_entries(entity_id,order_id,currency,entry_type,pending_delta,settled_delta,occurred_at,recorded_at)
                        VALUES (?,?,?,'RELEASE',?,?,?,?)""",
                     (entity_id, order_row["order_id"], order_row["currency"], str(-Decimal(amount)), amount,
                      payload["release_until"], payload["recorded_at"]))

    def _extra_ledger_entries(self, conn, order_id: str, as_of: str | None) -> list:
        return []

    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        required = ("change_id", "node_id", "node_type", "country", "effective_from", "recorded_at")
        if any(k not in payload for k in required) or payload["node_type"] not in {"HQ", "AGENT", "MERCHANT", "STORE"}:
            return error(400, "INVALID_REQUEST")
        with self.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM org_changes WHERE change_id=?", (payload["change_id"],)).fetchone():
                return 200, {"ok": True, "node_id": payload["node_id"], "node_type": payload["node_type"],
                             "parent_id": payload.get("parent_id"), "effective_from": payload["effective_from"]}
            values = (payload["node_id"], payload["node_type"], payload.get("parent_id"), payload["country"],
                      payload["effective_from"], payload["recorded_at"], json.dumps(payload.get("metadata") or {}))
            conn.execute("INSERT INTO org_changes VALUES (?,?,?,?,?,?,?,?)", (payload["change_id"], *values))
            current = conn.execute("SELECT recorded_at FROM org_nodes WHERE node_id=?", (payload["node_id"],)).fetchone()
            if current is None:
                conn.execute("INSERT INTO org_nodes VALUES (?,?,?,?,?,?,?)", values)
                if payload["node_type"] == "STORE":
                    conn.execute("INSERT OR IGNORE INTO stores(store_id,status) VALUES (?,'ACTIVE')", (payload["node_id"],))
            elif payload["recorded_at"] >= current["recorded_at"]:
                conn.execute("UPDATE org_nodes SET node_type=?,parent_id=?,country=?,effective_from=?,recorded_at=?,metadata_json=? WHERE node_id=?",
                             (payload["node_type"], payload.get("parent_id"), payload["country"], payload["effective_from"],
                              payload["recorded_at"], values[-1], payload["node_id"]))
            check_stage_fault("FAIL_MID_ORG")
        return 200, {"ok": True, "node_id": payload["node_id"], "node_type": payload["node_type"],
                     "parent_id": payload.get("parent_id"), "effective_from": payload["effective_from"]}

    def _node_at(self, conn, node_id: str, as_of: str | None = None):
        if as_of:
            rows = conn.execute("SELECT * FROM org_changes WHERE node_id=? AND effective_from<=? ORDER BY effective_from DESC,recorded_at DESC,rowid DESC",
                                (node_id, as_of)).fetchall()
            return rows[0] if rows else None
        return conn.execute("SELECT * FROM org_nodes WHERE node_id=?", (node_id,)).fetchone()

    def _nodes_at(self, conn, as_of: str | None = None):
        if not as_of:
            return conn.execute("SELECT * FROM org_nodes").fetchall()
        rows = conn.execute("SELECT * FROM org_changes WHERE effective_from<=? ORDER BY effective_from,recorded_at,rowid", (as_of,)).fetchall()
        latest = {}
        for row in rows:
            latest[row["node_id"]] = row
        return list(latest.values())

    def _authorized(self, conn, actor: str, target: str) -> bool:
        if actor == "HQ" or actor == target:
            return True
        rider = conn.execute("SELECT agent_id FROM riders WHERE rider_id=?", (target,)).fetchone()
        if rider and actor == rider["agent_id"]:
            return True
        node = conn.execute("SELECT parent_id FROM org_nodes WHERE node_id=?", (target,)).fetchone()
        seen = set()
        while node and node["parent_id"] and node["parent_id"] not in seen:
            parent = node["parent_id"]
            if parent == actor:
                return True
            seen.add(parent)
            node = conn.execute("SELECT parent_id FROM org_nodes WHERE node_id=?", (parent,)).fetchone()
        return False

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with closing(self.db.connect()) as conn:
            root = self._node_at(conn, org_id, query.get("as_of"))
            if root is None:
                return error(404, "NOT_FOUND")
            if not self._authorized(conn, get_actor_id(), org_id):
                return error(403, "FORBIDDEN")
            nodes = self._nodes_at(conn, query.get("as_of"))
            children = {}
            for node in nodes:
                children.setdefault(node["parent_id"], []).append(node)

            def build(node):
                return {"node_id": node["node_id"], "node_type": node["node_type"],
                        "parent_id": node["parent_id"], "country": node["country"],
                        "children": [build(child) for child in sorted(children.get(node["node_id"], []), key=lambda n: n["node_id"])]}

            descendants = []
            def collect(node):
                for child in children.get(node["node_id"], []):
                    descendants.append(child["node_id"])
                    collect(child)
            collect(root)
            return 200, {"ok": True, "org_id": org_id, "node_type": root["node_type"],
                         "descendant_ids": sorted(descendants), "children": build(root)["children"]}

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        if payload.get("status") not in {"ACTIVE", "PAUSED", "CLOSED"}:
            return error(400, "INVALID_STATUS")
        with self.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM org_nodes WHERE node_id=? AND node_type='STORE'", (store_id,)).fetchone() is None:
                return error(404, "NOT_FOUND")
            if not conn.execute("SELECT 1 FROM store_status_events WHERE event_id=?", (payload.get("event_id"),)).fetchone():
                conn.execute("INSERT INTO store_status_events VALUES (?,?,?,?,?,?)",
                             (payload.get("event_id"), store_id, payload["status"], payload.get("reason"),
                              payload["effective_from"], payload["recorded_at"]))
            row = conn.execute("SELECT status FROM store_status_events WHERE store_id=? AND effective_from<=? ORDER BY effective_from DESC,recorded_at DESC,rowid DESC LIMIT 1",
                               (store_id, payload["recorded_at"])).fetchone()
            conn.execute("INSERT OR IGNORE INTO stores(store_id,status) VALUES (?,'ACTIVE')", (store_id,))
            current_status = row["status"] if row else "ACTIVE"
            conn.execute("UPDATE stores SET status=? WHERE store_id=?", (current_status, store_id))
        return 200, {"ok": True, "store_id": store_id, "status": current_status}

    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        if payload.get("tier") not in {"STANDARD", "GOLD", "NEWBIE"}:
            return error(400, "INVALID_TIER")
        with self.db.transaction() as conn:
            values = (payload["rider_id"], payload["agent_id"], payload["country"], payload["tier"],
                      payload["effective_from"], payload["recorded_at"])
            current = conn.execute("SELECT recorded_at FROM riders WHERE rider_id=?", (payload["rider_id"],)).fetchone()
            if current is None:
                conn.execute("INSERT INTO riders VALUES (?,?,?,?,?,?)", values)
            elif payload["recorded_at"] >= current["recorded_at"]:
                conn.execute("UPDATE riders SET agent_id=?,country=?,tier=?,effective_from=?,recorded_at=? WHERE rider_id=?",
                             (*values[1:], values[0]))
            conn.execute("INSERT INTO rider_history(rider_id,agent_id,country,tier,effective_from,recorded_at) VALUES (?,?,?,?,?,?)", values)
        return 200, {"ok": True, "rider_id": payload["rider_id"], "agent_id": payload["agent_id"], "tier": payload["tier"]}

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        try:
            decimal_value(payload.get("default_tax_rate", payload.get("tax_rate", "0")), "default_tax_rate")
            for tier in payload.get("commission_tiers", []):
                rate(tier["platform_rate"])
                rate(tier["agent_rate"])
        except (MoneyError, KeyError):
            return error(400, "INVALID_RULE")
        normalized = dict(payload)
        if "default_tax_rate" not in normalized:
            normalized["default_tax_rate"] = normalized.get("tax_rate", "0")
        with self.db.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO rules VALUES (?,?,?,?,?,?)",
                         (payload["rule_id"], payload["country"], payload["effective_from"], payload.get("effective_to"),
                          payload["published_at"], json.dumps(normalized, separators=(",", ":"))))
        return 200, {"ok": True, "rule_id": payload["rule_id"]}

    def _rule_at(self, conn, country: str, at: str, as_of: str | None = None):
        clauses = ["country=?", "effective_from<=?", "(effective_to IS NULL OR effective_to>?)"]
        params = [country, at, at]
        if as_of:
            clauses.append("published_at<=?")
            params.append(as_of)
        return conn.execute("SELECT * FROM rules WHERE " + " AND ".join(clauses) +
                            " ORDER BY effective_from DESC,published_at DESC LIMIT 1", params).fetchone()

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        with closing(self.db.connect()) as conn:
            row = self._rule_at(conn, query.get("country", ""), query.get("at", ""), query.get("as_of"))
            if row is None:
                return error(404, "NOT_FOUND")
            payload = json.loads(row["payload_json"])
            return 200, {"ok": True, "rule_id": row["rule_id"], "country": row["country"],
                         "settlement_currency": payload["settlement_currency"],
                         "currency_decimals": int(payload["currency_decimals"]), "tax_mode": payload["tax_mode"]}

    def _ancestors_for_store(self, conn, store_id: str, at: str):
        store = self._node_at(conn, store_id, at) or self._node_at(conn, store_id)
        if store is None:
            return None
        merchant = self._node_at(conn, store["parent_id"], at) or self._node_at(conn, store["parent_id"])
        agent = self._node_at(conn, merchant["parent_id"], at) if merchant else None
        if agent is None and merchant:
            agent = self._node_at(conn, merchant["parent_id"])
        return store, merchant, agent

    def create_order(self, payload: dict) -> tuple[int, dict]:
        try:
            decimals = 2
            with self.db.transaction() as conn:
                existing = conn.execute("SELECT status FROM orders WHERE order_id=?", (payload["order_id"],)).fetchone()
                if existing:
                    return 200, {"ok": True, "order_id": payload["order_id"], "duplicate": True, "status": existing["status"]}
                store = conn.execute("SELECT status FROM stores WHERE store_id=?", (payload["store_id"],)).fetchone()
                if store and store["status"] != "ACTIVE":
                    return error(409, "STORE_NOT_ACTIVE")
                orgs = self._ancestors_for_store(conn, payload["store_id"], payload["ordered_at"])
                if not orgs or not orgs[1] or not orgs[2]:
                    return error(400, "INVALID_STORE")
                rule = self._rule_at(conn, payload["country"], payload["ordered_at"])
                if rule is None:
                    return error(400, "NO_ACTIVE_RULE")
                rule_payload = self._effective_rule(conn, orgs[1]["node_id"], orgs[0]["node_id"], payload["ordered_at"], json.loads(rule["payload_json"]))
                decimals = int(rule_payload["currency_decimals"])
                for line in payload["lines"]:
                    decimal_value(line["unit_price"], "unit_price")
                    if int(line["qty"]) <= 0:
                        raise MoneyError("invalid qty")
                pricing = payload["delivery_pricing"]
                for key in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
                    decimal_value(pricing.get(key, "0"), key)
                decimal_value(payload["customer_paid"], "customer_paid")
                if payload.get("tax_charged") is not None:
                    decimal_value(payload["tax_charged"], "tax_charged")
                self._reserve_order_extras(conn, payload, rule_payload)
                conn.execute("""INSERT INTO orders(order_id,event_id,country,store_id,rider_id,merchant_id,agent_id,
                    rule_id,rule_json,payload_json,status,currency,decimals,settlement_delay_days,ordered_at,recorded_at,funds_stage)
                    VALUES (?,?,?,?,?,?,?,?,?,?,'CREATED',?,?,?,?,?,'UNSETTLED')""",
                    (payload["order_id"], payload["event_id"], payload["country"], payload["store_id"], payload["rider_id"],
                     orgs[1]["node_id"], orgs[2]["node_id"], rule["rule_id"], json.dumps(rule_payload, separators=(",", ":")),
                     json.dumps(payload, separators=(",", ":")), rule_payload["settlement_currency"], decimals,
                     int(rule_payload.get("settlement_delay_days", 0)), payload["ordered_at"], payload["recorded_at"]))
                conn.execute("UPDATE orders SET fx_rate_used=?,occurrence_merchant_id=merchant_id,occurrence_agent_id=agent_id WHERE order_id=?",
                             (payload.get("_fx_rate_used", "1.0000"), payload["order_id"]))
                pending = conn.execute("SELECT * FROM order_events WHERE order_id=? AND response_json IS NULL ORDER BY rowid LIMIT 1",
                                       (payload["order_id"],)).fetchone()
                status = "CREATED"
                if pending:
                    event_payload = json.loads(pending["payload_json"])
                    if pending["event_type"] == "COMPLETE":
                        _, response = self._settle_completion(conn, payload["order_id"], event_payload, pending["event_id"], False)
                    else:
                        _, response = self._settle_cancellation(conn, payload["order_id"], event_payload, pending["event_id"], False)
                    status = response["status"]
                    conn.execute("UPDATE order_events SET response_json=? WHERE event_id=?",
                                 (json.dumps(response, separators=(",", ":")), pending["event_id"]))
                check_stage_fault("FAIL_MID_CREATE")
                return 200, {"ok": True, "order_id": payload["order_id"], "duplicate": False, "status": status}
        except OrderConflict as exc:
            return error(409, str(exc) or "ORDER_CONFLICT")
        except (MoneyError, KeyError, TypeError, ValueError):
            return error(400, "INVALID_AMOUNT")

    def _rider_tier(self, conn, rider_id: str, at: str) -> str:
        row = conn.execute("SELECT tier FROM rider_history WHERE rider_id=? AND effective_from<=? ORDER BY effective_from DESC,recorded_at DESC,id DESC LIMIT 1",
                           (rider_id, at)).fetchone()
        if row:
            return row["tier"]
        current = conn.execute("SELECT tier FROM riders WHERE rider_id=?", (rider_id,)).fetchone()
        return current["tier"] if current else "STANDARD"

    def _tax_lines(self, order: dict, rule: dict, decimals: int, fraction: Decimal):
        inclusive = rule["tax_mode"] == "INCLUSIVE"
        default_rate = rate(rule.get("default_tax_rate", rule.get("tax_rate", "0")))
        category_rates = rule.get("category_tax_rates") or {}
        rows = []
        for line in order["lines"]:
            original_gross = decimal_value(line["unit_price"]) * int(line["qty"])
            merchant_discount = decimal_value(line.get("_merchant_discount", "0"))
            gross = quantize((original_gross - merchant_discount) * fraction, decimals)
            r = rate(category_rates.get(line.get("category"), default_rate))
            computed_tax = quantize(gross * r / (Decimal("1") + r) if inclusive else gross * r, decimals)
            rows.append({"category": line.get("category", "DEFAULT"), "gross": gross, "tax": computed_tax, "rate": r})
        explicit = order.get("tax_charged")
        if explicit is not None and fraction == 1:
            target = quantize(decimal_value(explicit), decimals)
            allocated = ZERO
            weight_total = sum((row["tax"] if row["tax"] else row["gross"]) for row in rows)
            for index, row in enumerate(rows):
                if index == len(rows) - 1:
                    tax = target - allocated
                else:
                    weight = row["tax"] if row["tax"] else row["gross"]
                    tax = quantize(target * weight / weight_total, decimals) if weight_total else ZERO
                    allocated += tax
                row["tax"] = tax
        breakdown = {}
        for row in rows:
            key = row["category"]
            breakdown[key] = breakdown.get(key, ZERO) + row["tax"]
        return rows, breakdown, inclusive

    def _rider_amount(self, conn, order: dict, rule: dict, at: str, rider_id: str, decimals: int, base_only=False):
        pricing = order["delivery_pricing"]
        base = decimal_value(pricing.get("rider_base_fee", "0"))
        if base_only:
            return quantize(base, decimals)
        total = base + sum(decimal_value(pricing.get(k, "0")) for k in ("distance_surcharge", "weather_surcharge", "night_surcharge"))
        if self._rider_tier(conn, rider_id, at) == "GOLD":
            bonus_rate = rate((rule.get("ext_config") or {}).get("gold_rider_bonus_rate", "0.10"))
            total += base * bonus_rate
        return quantize(total, decimals)

    def _commission(self, conn, order_row, net_goods: Decimal, rule: dict, occurred_at: str):
        month = occurred_at[:7]
        rows = conn.execute("SELECT net_goods FROM orders WHERE merchant_id=? AND status='COMPLETED' AND substr(occurred_at,1,7)=? AND order_id<>?",
                            (order_row["merchant_id"], month, order_row["order_id"])).fetchall()
        cumulative = net_goods + sum((Decimal(row["net_goods"] or "0") for row in rows), ZERO)
        selected = None
        for tier in rule.get("commission_tiers", []):
            minimum = decimal_value(tier.get("min_gmv", "0"))
            maximum = tier.get("max_gmv")
            if cumulative >= minimum and (maximum is None or cumulative < decimal_value(maximum)):
                selected = tier
                break
        if selected is None:
            selected = {"platform_rate": "0", "agent_rate": "0"}
        return rate(selected["platform_rate"]), rate(selected["agent_rate"])

    def _commission_amounts(self, conn, order_row, net_goods: Decimal, rule: dict, occurred_at: str):
        platform_rate, agent_rate = self._commission(conn, order_row, net_goods, rule, occurred_at)
        decimals = order_row["decimals"]
        return quantize(net_goods * platform_rate, decimals), quantize(net_goods * agent_rate, decimals)

    def _effective_net_goods(self, order: dict, lines: list, inclusive: bool, calculated: Decimal, rule: dict) -> Decimal:
        return calculated

    def _split_response(self, order_row, splits: dict, decimals: int):
        return {"ok": True, "order_id": order_row["order_id"], "duplicate": False,
                "status": order_row["status"], "settlement_currency": order_row["currency"],
                "splits": {key: money(value, decimals) for key, value in splits.items()}}

    def _persist_settlement(self, conn, order_row, status: str, occurred_at: str, recorded_at: str,
                            splits: dict, breakdown: dict, net_goods: Decimal, explanation: str):
        decimals = order_row["decimals"]
        formatted = {key: money(value, decimals) for key, value in splits.items()}
        pending = any(splits[key] != 0 for key in ("merchant_net", "agent_net", "rider_net"))
        funds_stage = "PENDING" if pending else "NOT_APPLICABLE"
        formatted_tax = json.dumps({k: money(v, decimals) for k, v in breakdown.items()})
        conn.execute("""UPDATE orders SET status=?,occurred_at=?,terminal_recorded_at=?,funds_stage=?,splits_json=?,tax_json=?,
                        original_splits_json=?,original_tax_json=?,net_goods=? WHERE order_id=?""",
                     (status, occurred_at, recorded_at, funds_stage, json.dumps(formatted), formatted_tax,
                      json.dumps(formatted), formatted_tax, money(net_goods, decimals), order_row["order_id"]))
        conn.execute("""INSERT INTO ledger_entries(order_id,entry_type,period,currency,merchant_id,agent_id,rider_id,
            merchant_delta,platform_delta,agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (order_row["order_id"], "SETTLEMENT" if status == "COMPLETED" else "CANCELLATION", occurred_at[:7], order_row["currency"],
             order_row["merchant_id"], order_row["agent_id"], order_row["rider_id"], formatted["merchant_net"],
             formatted["platform_net"], formatted["agent_net"], formatted["rider_net"], formatted["tax_amount"],
             formatted["customer_paid"], occurred_at, recorded_at, explanation))
        check_stage_fault("FAIL_MID_SETTLEMENT")
        if pending:
            for entity, key in ((order_row["merchant_id"], "merchant_net"), (order_row["agent_id"], "agent_net"),
                                (order_row["rider_id"], "rider_net")):
                conn.execute("""INSERT INTO account_entries(entity_id,order_id,currency,entry_type,pending_delta,occurred_at,recorded_at)
                                VALUES (?,?,?,'SETTLEMENT',?,?,?)""",
                             (entity, order_row["order_id"], order_row["currency"], formatted[key], occurred_at, recorded_at))
        updated = dict(order_row)
        updated["status"] = status
        return self._split_response(updated, splits, decimals)

    def _settle_completion(self, conn, order_id: str, payload: dict, event_id: str, insert_event: bool):
        order_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if order_row is None:
            if insert_event:
                response = {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
                conn.execute("INSERT INTO order_events(event_id,order_id,event_type,payload_json,response_json,recorded_at) VALUES (?,?,'COMPLETE',?,NULL,?)",
                             (event_id, order_id, json.dumps(payload), payload["recorded_at"]))
                return 202, response
            raise ValueError("missing order")
        if order_row["status"] != "CREATED":
            return error(409, "INVALID_ORDER_STATE")
        if insert_event:
            conn.execute("INSERT INTO order_events(event_id,order_id,event_type,payload_json,response_json,recorded_at) VALUES (?,?,'COMPLETE',?,NULL,?)",
                         (event_id, order_id, json.dumps(payload), payload["recorded_at"]))
        order = json.loads(order_row["payload_json"])
        rule = json.loads(order_row["rule_json"])
        decimals = order_row["decimals"]
        occurred_at = payload["completed_at"]
        rider_id = payload.get("rider_id") or order_row["rider_id"]
        lines, breakdown, inclusive = self._tax_lines(order, rule, decimals, Decimal("1"))
        tax = sum(breakdown.values(), ZERO)
        net_goods = sum((row["gross"] - row["tax"] if inclusive else row["gross"]) for row in lines)
        net_goods = self._effective_net_goods(order, lines, inclusive, quantize(net_goods, decimals), rule)
        platform_commission, agent = self._commission_amounts(conn, order_row, net_goods, rule, occurred_at)
        conn.execute("UPDATE orders SET commission_json=? WHERE order_id=?", (json.dumps({"platform": money(platform_commission, decimals), "agent": money(agent, decimals)}), order_id))
        merchant = quantize(net_goods - platform_commission - agent, decimals)
        rider = self._rider_amount(conn, order, rule, occurred_at, rider_id, decimals)
        customer = quantize(decimal_value(order["customer_paid"]), decimals)
        platform = quantize(customer - merchant - agent - rider - tax, decimals)
        splits = {"customer_paid": customer, "merchant_net": merchant, "platform_net": platform,
                  "agent_net": agent, "rider_net": rider, "tax_amount": tax}
        response = self._persist_settlement(conn, order_row, "COMPLETED", occurred_at, payload["recorded_at"], splits,
                                            breakdown, net_goods, "Order completion settlement")
        response["splits"] = {k: money(v, decimals) for k, v in splits.items()}
        self._after_order_settled(conn, order_id, "COMPLETED")
        if insert_event:
            conn.execute("UPDATE order_events SET response_json=? WHERE event_id=?", (json.dumps(response), event_id))
        return 200, response

    def _settle_cancellation(self, conn, order_id: str, payload: dict, event_id: str, insert_event: bool):
        order_row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        if order_row is None:
            if insert_event:
                response = {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
                conn.execute("INSERT INTO order_events(event_id,order_id,event_type,payload_json,response_json,recorded_at) VALUES (?,?,'CANCEL',?,NULL,?)",
                             (event_id, order_id, json.dumps(payload), payload["recorded_at"]))
                return 202, response
            raise ValueError("missing order")
        if order_row["status"] != "CREATED":
            return error(409, "INVALID_ORDER_STATE")
        if insert_event:
            conn.execute("INSERT INTO order_events(event_id,order_id,event_type,payload_json,response_json,recorded_at) VALUES (?,?,'CANCEL',?,NULL,?)",
                         (event_id, order_id, json.dumps(payload), payload["recorded_at"]))
        order = json.loads(order_row["payload_json"])
        rule = json.loads(order_row["rule_json"])
        decimals = order_row["decimals"]
        stage = payload["stage"]
        fault = payload["fault_party"]
        zero = {key: ZERO for key in ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")}
        breakdown = {line.get("category", "DEFAULT"): ZERO for line in order["lines"]}
        net_goods = ZERO
        if stage != "BEFORE_ACCEPT" and fault != "PLATFORM":
            if fault == "MERCHANT":
                if stage == "RIDER_PICKED_UP":
                    rider = self._rider_amount(conn, order, rule, payload["cancelled_at"], order_row["rider_id"], decimals, True)
                    zero["rider_net"] = rider
                    zero["merchant_net"] = -rider
            elif fault == "CUSTOMER" and stage in {"PREPARING", "RIDER_PICKED_UP"}:
                fraction = Decimal("0.30") if stage == "PREPARING" else Decimal("0.50")
                lines, breakdown, inclusive = self._tax_lines(order, rule, decimals, fraction)
                tax = sum(breakdown.values(), ZERO)
                net_goods = self._effective_net_goods(order, lines, inclusive, quantize(sum((row["gross"] - row["tax"] if inclusive else row["gross"]) for row in lines), decimals), rule)
                platform_commission, agent = self._commission_amounts(conn, order_row, net_goods, rule, payload["cancelled_at"])
                conn.execute("UPDATE orders SET commission_json=? WHERE order_id=?", (json.dumps({"platform": money(platform_commission, decimals), "agent": money(agent, decimals)}), order_id))
                merchant = quantize(net_goods - platform_commission - agent, decimals)
                keep_delivery = stage == "RIDER_PICKED_UP"
                delivery = quantize(decimal_value(order["delivery_pricing"].get("customer_delivery_fee", "0")), decimals) if keep_delivery else ZERO
                rider = self._rider_amount(conn, order, rule, payload["cancelled_at"], order_row["rider_id"], decimals) if keep_delivery else ZERO
                customer = quantize(sum((row["gross"] for row in lines), ZERO) + (tax if not inclusive else ZERO) + delivery, decimals)
                platform = quantize(customer - merchant - agent - rider - tax, decimals)
                zero.update(customer_paid=customer, merchant_net=merchant, platform_net=platform,
                            agent_net=agent, rider_net=rider, tax_amount=tax)
        response = self._persist_settlement(conn, order_row, "CANCELLED", payload["cancelled_at"], payload["recorded_at"], zero,
                                            breakdown, net_goods, "Order cancellation settlement")
        response.pop("settlement_currency", None)
        self._after_order_settled(conn, order_id, "CANCELLED")
        if insert_event:
            conn.execute("UPDATE order_events SET response_json=? WHERE event_id=?", (json.dumps(response), event_id))
        return 200, response

    def _duplicate_event(self, conn, event_id: str):
        if not event_id:
            return None
        row = conn.execute("SELECT response_json FROM order_events WHERE event_id=?", (event_id,)).fetchone()
        if row and row["response_json"]:
            response = json.loads(row["response_json"])
            response["duplicate"] = True
            return 200, response
        return None

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            duplicate = self._duplicate_event(conn, payload.get("event_id"))
            if duplicate:
                return duplicate
            row = conn.execute("SELECT status,splits_json,currency FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if row and row["status"] == "COMPLETED":
                return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": "COMPLETED",
                             "settlement_currency": row["currency"], "splits": json.loads(row["splits_json"])}
            return self._settle_completion(conn, order_id, payload, payload["event_id"], True)

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        if payload.get("stage") not in {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"} or payload.get("fault_party") not in {"CUSTOMER", "MERCHANT", "PLATFORM"}:
            return error(400, "INVALID_REQUEST")
        with self.db.transaction() as conn:
            duplicate = self._duplicate_event(conn, payload.get("event_id"))
            if duplicate:
                return duplicate
            row = conn.execute("SELECT status,splits_json FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if row and row["status"] == "CANCELLED":
                return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": "CANCELLED",
                             "splits": json.loads(row["splits_json"])}
            if row and row["status"] == "COMPLETED":
                return error(409, "INVALID_ORDER_STATE")
            return self._settle_cancellation(conn, order_id, payload, payload["event_id"], True)

    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT released_orders_count FROM releases WHERE release_id=?", (payload["release_id"],)).fetchone()
            if existing:
                return 200, {"ok": True, "release_id": payload["release_id"], "released_orders_count": existing["released_orders_count"]}
            rows = conn.execute("SELECT * FROM orders WHERE country=? AND funds_stage='PENDING' ORDER BY occurred_at,order_id",
                                (payload["country"],)).fetchall()
            released = []
            for row in rows:
                if parse_time(row["occurred_at"]) + timedelta(days=row["settlement_delay_days"]) <= parse_time(payload["release_until"]):
                    released.append(row)
            for row in released:
                conn.execute("UPDATE orders SET funds_stage='RELEASED',release_id=?,release_recorded_at=? WHERE order_id=? AND funds_stage='PENDING'",
                             (payload["release_id"], payload["recorded_at"], row["order_id"]))
                splits = json.loads(row["splits_json"])
                for entity, key in ((row["merchant_id"], "merchant_net"), (row["agent_id"], "agent_net"), (row["rider_id"], "rider_net")):
                    self._release_account(conn, row, entity, splits[key], payload)
            conn.execute("INSERT INTO releases VALUES (?,?,?,?,?)",
                         (payload["release_id"], payload["country"], payload["release_until"], payload["recorded_at"], len(released)))
            check_stage_fault("FAIL_MID_RELEASE")
        return 200, {"ok": True, "release_id": payload["release_id"], "released_orders_count": len(released)}

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        currency = query.get("currency", "")
        as_of = query.get("as_of")
        with closing(self.db.connect()) as conn:
            if not self._authorized(conn, get_actor_id(), entity_id):
                return error(403, "FORBIDDEN")
            sql = "SELECT * FROM account_entries WHERE entity_id=? AND currency=?"
            params = [entity_id, currency]
            if as_of:
                sql += " AND recorded_at<=?"
                params.append(as_of)
            rows = list(conn.execute(sql, params).fetchall())
            extra_sql = "SELECT * FROM account_events WHERE entity_id=? AND currency=?"
            extra_params = [entity_id, currency]
            if as_of:
                extra_sql += " AND recorded_at<=?"
                extra_params.append(as_of)
            rows.extend(conn.execute(extra_sql, extra_params).fetchall())
            totals = {name: ZERO for name in ("pending", "settled", "frozen", "debt", "withdrawn", "pending_withdrawal")}
            decimals = 2
            for row in rows:
                for name in totals:
                    totals[name] += Decimal(row[name + "_delta"])
                if "decimals" in row.keys() and row["decimals"] is not None:
                    decimals = row["decimals"]
                else:
                    order = conn.execute("SELECT decimals FROM orders WHERE order_id=?", (row["order_id"],)).fetchone() if row["order_id"] else None
                    if order:
                        decimals = order["decimals"]
            available = max(ZERO, totals["settled"] - totals["frozen"] - totals["withdrawn"] - totals["pending_withdrawal"])
            return 200, {"ok": True, "entity_id": entity_id, "currency": currency, "as_of": as_of,
                         "pending_balance": money(totals["pending"], decimals), "settled_balance": money(totals["settled"], decimals),
                         "frozen_balance": money(totals["frozen"], decimals), "debt_balance": money(totals["debt"], decimals),
                         "withdrawn_total": money(totals["withdrawn"], decimals), "pending_withdrawal": money(totals["pending_withdrawal"], decimals),
                         "available_balance": money(available, decimals)}

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        with closing(self.db.connect()) as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if row is None:
                return error(404, "NOT_FOUND")
            if not self._authorized(conn, get_actor_id(), row["store_id"]):
                return error(403, "FORBIDDEN")
            entries = conn.execute("SELECT * FROM ledger_entries WHERE order_id=?" + (" AND recorded_at<=?" if as_of else "") + " ORDER BY id",
                                   (order_id, as_of) if as_of else (order_id,)).fetchall()
            ledger = []
            for entry in entries:
                ledger.append({"entry_id": f"LE_{entry['id']:04d}", "order_id": order_id, "entry_type": entry["entry_type"],
                               "period": entry["period"], "currency": entry["currency"], "merchant_id": entry["merchant_id"],
                               "agent_id": entry["agent_id"], "rider_id": entry["rider_id"], "merchant_delta": entry["merchant_delta"],
                               "platform_delta": entry["platform_delta"], "agent_delta": entry["agent_delta"], "rider_delta": entry["rider_delta"],
                               "tax_delta": entry["tax_delta"], "customer_cash_delta": entry["customer_cash_delta"],
                               "occurred_at": entry["occurred_at"], "recorded_at": entry["recorded_at"], "explanation": entry["explanation"]})
            ledger.extend(self._extra_ledger_entries(conn, order_id, as_of))
            ledger.sort(key=lambda entry: (entry["recorded_at"], entry["entry_id"]))
            current = self._ancestors_for_store(conn, row["store_id"], "9999-12-31T23:59:59Z")
            funds_stage = row["funds_stage"]
            if as_of and row["release_recorded_at"] and row["release_recorded_at"] > as_of and funds_stage == "RELEASED":
                funds_stage = "PENDING"
            return 200, {"ok": True, "order_id": order_id, "status": row["status"], "funds_stage": funds_stage,
                         "as_of": as_of, "settlement_currency": row["currency"], "fx_rate_used": row["fx_rate_used"] or "1.0000",
                         "rule_id_used": row["rule_id"], "attribution": {"store_id": row["store_id"],
                         "merchant_id_at_occurrence": row["occurrence_merchant_id"] or row["merchant_id"], "agent_id_at_occurrence": row["occurrence_agent_id"] or row["agent_id"],
                         "current_merchant_id": current[1]["node_id"] if current and current[1] else row["merchant_id"],
                         "current_agent_id": current[2]["node_id"] if current and current[2] else row["agent_id"]},
                         "tax_breakdown": json.loads(row["tax_json"] or "{}"), "net_splits": json.loads(row["splits_json"] or "{}"),
                         "ledger_entries": ledger}


class SettlementService(Round3Mixin, Round2Mixin, SettlementBase):
    pass
