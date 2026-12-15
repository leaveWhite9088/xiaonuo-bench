"""Core clearing and settlement domain service (Round 1, extensible by later rounds)."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Any

from db import DatabaseManager, check_stage_fault, get_actor_id
from money import MoneyError, ONE, ZERO, add_days, allocate, dec, iso_key, money, pct, qmoney
from schema import init_schema
from errors import APIError, forbidden, not_found
from round2 import Round2Mixin


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class SettlementService(Round2Mixin):
    def __init__(self, db: DatabaseManager):
        self.db = db
        self.init_schema()

    def init_schema(self) -> None:
        with self.db.transaction() as conn:
            init_schema(conn)

    def reset(self) -> dict:
        self.db.reset_database()
        self.init_schema()
        return {"ok": True, "reset": True}

    # -------------------------- organization --------------------------
    def _org_row(self, conn, node_id: str, as_of: str | None = None):
        if as_of:
            rows = conn.execute(
                "SELECT * FROM org_history WHERE node_id=? AND effective_from<=? AND recorded_at<=? "
                "ORDER BY effective_from DESC, recorded_at DESC LIMIT 1",
                (node_id, iso_key(as_of), iso_key(as_of)),
            ).fetchall()
            return rows[0] if rows else None
        return conn.execute("SELECT * FROM orgs WHERE node_id=?", (node_id,)).fetchone()

    def _ancestor_ids(self, conn, node_id: str, as_of: str | None = None) -> set[str]:
        result: set[str] = set()
        current = node_id
        for _ in range(16):
            if current in result:
                break
            result.add(current)
            row = self._org_row(conn, current, as_of)
            if row is None or not row["parent_id"]:
                break
            current = row["parent_id"]
        return result

    def _can_access_org(self, conn, target: str, as_of: str | None = None) -> bool:
        actor = get_actor_id()
        if actor == "HQ":
            return True
        return actor in self._ancestor_ids(conn, target, as_of)

    def _require_org_access(self, conn, target: str, as_of: str | None = None):
        if not self._can_access_org(conn, target, as_of):
            forbidden()

    def _org_row_between(self, conn, node_id: str, effective_at: str, known_at: str | None = None):
        row = conn.execute(
            "SELECT * FROM org_history WHERE node_id=? AND effective_from<=? AND (? IS NULL OR recorded_at<=?) "
            "ORDER BY effective_from DESC,recorded_at DESC LIMIT 1",
            (node_id, iso_key(effective_at), known_at, iso_key(known_at) if known_at else None),
        ).fetchone()
        return row or conn.execute("SELECT * FROM orgs WHERE node_id=?", (node_id,)).fetchone()

    def _lineage(self, conn, store_id: str, at: str, as_of: str | None = None):
        store = self._org_row_between(conn, store_id, at, as_of)
        if store is None or store["node_type"] != "STORE":
            not_found("store")
        merchant = self._org_row_between(conn, store["parent_id"], at, as_of)
        if merchant is None or merchant["node_type"] != "MERCHANT":
            raise APIError(400, "INVALID_ORG_TREE")
        agent = self._org_row_between(conn, merchant["parent_id"], at, as_of)
        if agent is None or agent["node_type"] != "AGENT":
            raise APIError(400, "INVALID_ORG_TREE")
        return store, merchant, agent

    def upsert_org(self, payload: dict) -> tuple[int, dict]:
        required = ("change_id", "node_id", "node_type", "country", "effective_from", "recorded_at")
        if any(not payload.get(k) for k in required):
            raise APIError(400, "INVALID_REQUEST")
        if payload["node_type"] not in {"HQ", "AGENT", "MERCHANT", "STORE"}:
            raise APIError(400, "INVALID_NODE_TYPE")
        parent_id = payload.get("parent_id")
        if payload["node_type"] == "HQ" and parent_id not in (None, ""):
            raise APIError(400, "INVALID_PARENT")
        if payload["node_type"] != "HQ" and not parent_id:
            raise APIError(400, "INVALID_PARENT")
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT * FROM org_history WHERE change_id=?", (payload["change_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "node_id": prior["node_id"], "node_type": prior["node_type"],
                             "parent_id": prior["parent_id"], "effective_from": prior["effective_from"], "duplicate": True}
            parent = conn.execute("SELECT * FROM orgs WHERE node_id=?", (parent_id,)).fetchone() if parent_id else None
            expected = {"HQ": None, "AGENT": "HQ", "MERCHANT": "AGENT", "STORE": "MERCHANT"}[payload["node_type"]]
            if payload["node_type"] != "HQ" and (parent is None or parent["node_type"] != expected):
                raise APIError(400, "INVALID_PARENT")
            metadata = payload.get("metadata") or {}
            conn.execute(
                "INSERT INTO org_history(change_id,node_id,node_type,parent_id,country,effective_from,recorded_at,metadata_json) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (payload["change_id"], payload["node_id"], payload["node_type"], parent_id, payload["country"],
                 payload["effective_from"], payload["recorded_at"], _json(metadata)),
            )
            conn.execute(
                "INSERT INTO orgs(node_id,node_type,parent_id,country,effective_from,recorded_at,metadata_json) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(node_id) DO UPDATE SET node_type=excluded.node_type,parent_id=excluded.parent_id,country=excluded.country,"
                "effective_from=excluded.effective_from,recorded_at=excluded.recorded_at,metadata_json=excluded.metadata_json",
                (payload["node_id"], payload["node_type"], parent_id, payload["country"], payload["effective_from"],
                 payload["recorded_at"], _json(metadata)),
            )
            check_stage_fault("FAIL_MID_ORG")
        return 200, {"ok": True, "node_id": payload["node_id"], "node_type": payload["node_type"],
                     "parent_id": parent_id, "effective_from": payload["effective_from"]}

    def get_org_tree(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            root = self._org_row(conn, org_id, as_of)
            if root is None:
                not_found("org")
            self._require_org_access(conn, org_id, as_of)
            rows = conn.execute("SELECT * FROM orgs WHERE node_id!=?", (org_id,)).fetchall()
            descendants: list[str] = []
            children_map: dict[str, list] = {}
            allowed = self._ancestor_ids(conn, org_id, as_of)
            for row in rows:
                if row["parent_id"] in allowed and row["node_id"] not in allowed:
                    descendants.append(row["node_id"])
                    allowed.add(row["node_id"])
                    children_map.setdefault(row["parent_id"], []).append({
                        "node_id": row["node_id"], "node_type": row["node_type"], "parent_id": row["parent_id"],
                        "country": row["country"], "children": [],
                    })
            def build(node_id: str):
                nodes = children_map.get(node_id, [])
                for node in nodes:
                    node["children"] = build(node["node_id"])
                return nodes
            children = build(org_id)
        return 200, {"ok": True, "org_id": org_id, "node_type": root["node_type"],
                     "descendant_ids": sorted(descendants), "children": children}

    def update_store_status(self, store_id: str, payload: dict) -> tuple[int, dict]:
        if not payload.get("event_id") or payload.get("status") not in {"ACTIVE", "PAUSED", "CLOSED"}:
            raise APIError(400, "INVALID_REQUEST")
        with self.db.transaction() as conn:
            store = conn.execute("SELECT * FROM orgs WHERE node_id=?", (store_id,)).fetchone()
            if store is None or store["node_type"] != "STORE":
                not_found("store")
            prior = conn.execute("SELECT * FROM store_status_history WHERE event_id=?", (payload["event_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "store_id": store_id, "status": prior["status"], "duplicate": True}
            conn.execute(
                "INSERT INTO store_status_history(event_id,store_id,status,reason,effective_from,recorded_at) VALUES(?,?,?,?,?,?)",
                (payload["event_id"], store_id, payload["status"], str(payload.get("reason") or ""),
                 payload["effective_from"], payload["recorded_at"]),
            )
            conn.execute(
                "INSERT INTO store_status(store_id,status,effective_from,recorded_at) VALUES(?,?,?,?) "
                "ON CONFLICT(store_id) DO UPDATE SET status=excluded.status,effective_from=excluded.effective_from,recorded_at=excluded.recorded_at",
                (store_id, payload["status"], payload["effective_from"], payload["recorded_at"]),
            )
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["event_id"], "STORE_STATUS", None, _json(payload), payload["recorded_at"]))
            check_stage_fault("FAIL_MID_STORE_STATUS")
        return 200, {"ok": True, "store_id": store_id, "status": payload["status"]}

    def _store_status_at(self, conn, store_id: str, at: str) -> str:
        row = conn.execute(
            "SELECT status FROM store_status_history WHERE store_id=? AND effective_from<=? AND recorded_at<=? "
            "ORDER BY effective_from DESC, recorded_at DESC LIMIT 1",
            (store_id, iso_key(at), iso_key(at)),
        ).fetchone()
        return row["status"] if row else "ACTIVE"

    # -------------------------- riders and rules --------------------------
    def upsert_rider(self, payload: dict) -> tuple[int, dict]:
        if not payload.get("rider_id") or not payload.get("agent_id") or payload.get("tier", "STANDARD") not in {"STANDARD", "NEWBIE", "GOLD"}:
            raise APIError(400, "INVALID_REQUEST")
        with self.db.transaction() as conn:
            agent = conn.execute("SELECT * FROM orgs WHERE node_id=?", (payload["agent_id"],)).fetchone()
            if agent is None or agent["node_type"] != "AGENT":
                raise APIError(400, "INVALID_AGENT")
            existing = conn.execute("SELECT * FROM riders WHERE rider_id=?", (payload["rider_id"],)).fetchone()
            if existing and all(existing[k] == payload.get(k, existing[k]) for k in ("agent_id", "country", "tier", "effective_from", "recorded_at")):
                return 200, {"ok": True, "rider_id": payload["rider_id"], "agent_id": existing["agent_id"],
                             "tier": existing["tier"], "duplicate": True}
            conn.execute(
                "INSERT INTO rider_history(rider_id,agent_id,country,tier,effective_from,recorded_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(rider_id,effective_from,recorded_at) DO UPDATE SET agent_id=excluded.agent_id,country=excluded.country,tier=excluded.tier",
                (payload["rider_id"], payload["agent_id"], payload.get("country", agent["country"]), payload.get("tier", "STANDARD"),
                 payload["effective_from"], payload["recorded_at"]),
            )
            conn.execute(
                "INSERT INTO riders(rider_id,agent_id,country,tier,effective_from,recorded_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(rider_id) DO UPDATE SET agent_id=excluded.agent_id,country=excluded.country,tier=excluded.tier,"
                "effective_from=excluded.effective_from,recorded_at=excluded.recorded_at",
                (payload["rider_id"], payload["agent_id"], payload.get("country", agent["country"]), payload.get("tier", "STANDARD"),
                 payload["effective_from"], payload["recorded_at"]),
            )
            check_stage_fault("FAIL_MID_RIDER")
        return 200, {"ok": True, "rider_id": payload["rider_id"], "agent_id": payload["agent_id"], "tier": payload.get("tier", "STANDARD")}

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        if not payload.get("rule_id") or not payload.get("country"):
            raise APIError(400, "INVALID_REQUEST")
        rule = dict(payload)
        if "default_tax_rate" not in rule and "tax_rate" in rule:
            rule["default_tax_rate"] = rule["tax_rate"]
        rule.setdefault("default_tax_rate", "0")
        rule.setdefault("category_tax_rates", {})
        rule.setdefault("settlement_delay_days", 0)
        rule.setdefault("commission_tiers", [{"min_gmv": "0", "max_gmv": None, "platform_rate": "0", "agent_rate": "0"}])
        rule.setdefault("annual_rebate_tiers", [])
        rule.setdefault("ext_config", {})
        dec(rule["default_tax_rate"], field="default_tax_rate")
        if rule.get("tax_mode") not in {"INCLUSIVE", "EXCLUSIVE"}:
            raise APIError(400, "INVALID_TAX_MODE")
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT rule_json FROM rules WHERE rule_id=?", (payload["rule_id"],)).fetchone()
            if prior:
                return 200, {"ok": True, "rule_id": payload["rule_id"], "duplicate": True}
            conn.execute(
                "INSERT INTO rules(rule_id,country,effective_from,effective_to,published_at,rule_json) VALUES(?,?,?,?,?,?)",
                (payload["rule_id"], payload["country"], payload["effective_from"], payload.get("effective_to"),
                 payload["published_at"], _json(rule)),
            )
            check_stage_fault("FAIL_MID_RULE")
        return 200, {"ok": True, "rule_id": payload["rule_id"]}

    def _active_rule_row(self, conn, country: str, at: str, as_of: str | None = None):
        sql = "SELECT * FROM rules WHERE country=? AND effective_from<=? AND (effective_to IS NULL OR effective_to>?)"
        args: list[Any] = [country, iso_key(at), iso_key(at)]
        if as_of:
            sql += " AND published_at<=?"
            args.append(iso_key(as_of))
        sql += " ORDER BY effective_from DESC, published_at DESC LIMIT 1"
        return conn.execute(sql, args).fetchone()

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        country, at = query.get("country"), query.get("at")
        if not country or not at:
            raise APIError(400, "INVALID_REQUEST")
        with self.db.transaction(immediate=False) as conn:
            row = self._active_rule_row(conn, country, at, query.get("as_of"))
            if row is None:
                not_found("rule")
            rule = json.loads(row["rule_json"])
        return 200, {"ok": True, "rule_id": row["rule_id"], "country": row["country"],
                     "settlement_currency": rule.get("settlement_currency"),
                     "currency_decimals": int(rule.get("currency_decimals", 2)), "tax_mode": rule.get("tax_mode")}

    # -------------------------- orders and money --------------------------
    def _rider_tier(self, conn, rider_id: str | None, at: str) -> str:
        if not rider_id:
            return "STANDARD"
        row = conn.execute(
            "SELECT tier FROM rider_history WHERE rider_id=? AND effective_from<=? AND recorded_at<=? "
            "ORDER BY effective_from DESC, recorded_at DESC LIMIT 1", (rider_id, iso_key(at), iso_key(at))
        ).fetchone()
        return row["tier"] if row else "STANDARD"

    def _commission_tier(self, conn, merchant_id: str, country: str, month: str, net_gmv: Decimal, rule: dict):
        for tier in rule.get("commission_tiers", []):
            lo = dec(tier.get("min_gmv", "0"))
            hi = tier.get("max_gmv")
            if net_gmv >= lo and (hi is None or net_gmv < dec(hi)):
                return dec(tier.get("platform_rate", "0")), dec(tier.get("agent_rate", "0"))
        return ZERO, ZERO

    def _calculate(self, conn, order, terminal: str, terminal_at: str) -> tuple[dict, dict, Decimal, list[dict]]:
        payload = json.loads(order["payload_json"])
        rule = self._rule_for_order(conn, order)
        decimals = int(rule.get("currency_decimals", 2))
        fx = dec(payload.get("fx_rate") or order["fx_rate"] or "1")
        if fx <= ZERO:
            raise APIError(400, "INVALID_FX_RATE")
        mode = rule.get("tax_mode", "INCLUSIVE")
        default_rate = dec(rule.get("default_tax_rate", "0"))
        category_rates = {k: dec(v) for k, v in rule.get("category_tax_rates", {}).items()}
        lines = payload.get("lines") or []
        gross = [qmoney(dec(line["unit_price"]) * Decimal(int(line["qty"])) * fx, decimals) for line in lines]
        rates = [category_rates.get(line.get("category"), default_rate) for line in lines]
        allocation_by_line: dict[str, list[Decimal]] = {}
        for allocation in payload.get("coupon_allocations") or []:
            bucket = allocation_by_line.setdefault(allocation["line_id"], [ZERO, ZERO, ZERO])
            for index, key in enumerate(("merchant_discount", "platform_discount", "agent_discount")):
                bucket[index] += qmoney(dec(allocation.get(key, "0")) * fx, decimals)
        adjusted_gross = [g - allocation_by_line.get(line["line_id"], [ZERO, ZERO, ZERO])[0]
                          for line, g in zip(lines, gross)]
        if any(g < ZERO for g in adjusted_gross):
            raise APIError(400, "DISCOUNT_EXCEEDS_LINE")
        if mode == "INCLUSIVE":
            nominal_tax = [g * r / (ONE + r) for g, r in zip(adjusted_gross, rates)]
            original_tax = [g * r / (ONE + r) for g, r in zip(gross, rates)]
        else:
            nominal_tax = [g * r for g, r in zip(adjusted_gross, rates)]
            original_tax = list(gross)
        tax_override = payload.get("tax_charged")
        taxes = allocate(dec(tax_override) * fx, nominal_tax, decimals) if tax_override is not None else [
            qmoney(t, decimals) for t in nominal_tax
        ]
        tax_target = qmoney(sum(nominal_tax, ZERO), decimals) if tax_override is None else qmoney(dec(tax_override) * fx, decimals)
        if taxes:
            taxes[0] += tax_target - sum(taxes, ZERO)
        nets = [g - t for g, t in zip(adjusted_gross, taxes)]
        if rule.get("ext_config", {}).get("commission_base_mode") == "GROSS_EX_TAX":
            commission_bases = [g - t for g, t in zip(gross, original_tax)]
        else:
            commission_bases = list(nets)
        platform_subsidy = sum((v[1] for v in allocation_by_line.values()), ZERO)
        agent_subsidy = sum((v[2] for v in allocation_by_line.values()), ZERO)

        delivery = payload.get("delivery_pricing") or {}
        customer_delivery = qmoney(dec(delivery.get("customer_delivery_fee", "0")) * fx, decimals)
        rider_base = qmoney(dec(delivery.get("rider_base_fee", "0")) * fx, decimals)
        rider_extra = sum((qmoney(dec(delivery.get(k, "0")) * fx, decimals)
                           for k in ("distance_surcharge", "weather_surcharge", "night_surcharge")), ZERO)
        tier = self._rider_tier(conn, order["rider_id"], order["ordered_at"])
        bonus_rate = dec(rule.get("ext_config", {}).get("gold_rider_bonus_rate", "0.10"))
        rider_full = rider_base + rider_extra + (pct(rider_base, bonus_rate, decimals) if tier == "GOLD" else ZERO)
        paid = qmoney(dec(payload["customer_paid"]) * fx, decimals)

        retained_gross = list(adjusted_gross)
        retained_tax = list(taxes)
        retained_net = list(nets)
        retained_base = list(commission_bases)
        retained_platform_subsidy = platform_subsidy
        retained_agent_subsidy = agent_subsidy
        retained_delivery = customer_delivery
        retained_rider = rider_full
        retained_cash = paid
        merchant_override = None
        if terminal == "CANCELLED":
            stage, fault = payload["stage"], payload["fault_party"]
            ratio = ZERO
            if fault == "CUSTOMER" and stage == "PREPARING":
                ratio = Decimal("0.30")
            elif fault == "CUSTOMER" and stage == "RIDER_PICKED_UP":
                ratio = Decimal("0.50")
            if stage == "BEFORE_ACCEPT" or fault == "PLATFORM" or (fault == "MERCHANT" and stage != "RIDER_PICKED_UP"):
                ratio = ZERO
            if ratio == ZERO and not (fault == "MERCHANT" and stage == "RIDER_PICKED_UP"):
                retained_gross = [ZERO] * len(lines)
                retained_tax = [ZERO] * len(lines)
                retained_net = [ZERO] * len(lines)
                retained_base = [ZERO] * len(lines)
                retained_delivery = retained_rider = retained_cash = ZERO
                retained_platform_subsidy = retained_agent_subsidy = ZERO
            elif fault == "MERCHANT" and stage == "RIDER_PICKED_UP":
                retained_gross = [ZERO] * len(lines)
                retained_tax = [ZERO] * len(lines)
                retained_net = [ZERO] * len(lines)
                retained_base = [ZERO] * len(lines)
                retained_delivery = retained_cash = ZERO
                retained_platform_subsidy = retained_agent_subsidy = ZERO
                retained_rider = rider_base
                merchant_override = -rider_base
            else:
                total_gross = sum(adjusted_gross, ZERO)
                retained_gross = allocate(qmoney(total_gross * ratio, decimals), adjusted_gross, decimals)
                retained_tax = allocate(qmoney(sum(taxes, ZERO) * ratio, decimals), taxes, decimals)
                retained_net = [g - t for g, t in zip(retained_gross, retained_tax)]
                retained_base = allocate(qmoney(sum(commission_bases, ZERO) * ratio, decimals), commission_bases, decimals)
                retained_platform_subsidy = qmoney(platform_subsidy * ratio, decimals)
                retained_agent_subsidy = qmoney(agent_subsidy * ratio, decimals)
                retained_delivery = customer_delivery if stage == "RIDER_PICKED_UP" else ZERO
                retained_rider = rider_full if stage == "RIDER_PICKED_UP" else ZERO
                retained_cash = sum(retained_gross, ZERO) + retained_delivery - retained_platform_subsidy - retained_agent_subsidy

        product_net = sum(retained_net, ZERO)
        effective_gmv = sum(retained_base, ZERO)
        tax_amount = sum(retained_tax, ZERO)
        prior_gmv = self._monthly_gmv(conn, order["merchant_id"], terminal_at, order["order_id"])
        raw_platform, raw_agent = self._progressive_commission(prior_gmv, effective_gmv, rule)
        platform_commission = qmoney(raw_platform, decimals)
        agent_commission = qmoney(raw_agent, decimals)
        if merchant_override is None:
            merchant_net = product_net - platform_commission - agent_commission
        else:
            merchant_net = merchant_override
            platform_commission = agent_commission = ZERO
        platform_net = platform_commission + retained_delivery - retained_rider - retained_platform_subsidy
        agent_net = agent_commission - retained_agent_subsidy
        rider_net = retained_rider
        residual = retained_cash - (merchant_net + platform_net + agent_net + rider_net + tax_amount)
        if merchant_override is None:
            merchant_net += residual
        else:
            platform_net += residual
        splits = {
            "customer_paid": money(retained_cash, decimals), "merchant_net": money(merchant_net, decimals),
            "platform_net": money(platform_net, decimals), "agent_net": money(agent_net, decimals),
            "rider_net": money(rider_net, decimals), "tax_amount": money(tax_amount, decimals),
            "product_net": money(product_net, decimals), "product_gross": money(sum(retained_gross, ZERO), decimals),
            "effective_gmv": money(effective_gmv, decimals), "delivery_retained": money(retained_delivery, decimals),
            "platform_commission": money(platform_commission, decimals), "agent_commission": money(agent_commission, decimals),
            "platform_subsidy": money(retained_platform_subsidy, decimals), "agent_subsidy": money(retained_agent_subsidy, decimals),
            "platform_rate": format(platform_commission / effective_gmv if effective_gmv else ZERO, "f"),
            "agent_rate": format(agent_commission / effective_gmv if effective_gmv else ZERO, "f"),
        }
        breakdown: dict[str, Decimal] = {}
        line_data = []
        for line, gross_value, tax, net, base in zip(lines, retained_gross, retained_tax, retained_net, retained_base):
            category = line.get("category") or "DEFAULT"
            breakdown[category] = breakdown.get(category, ZERO) + tax
            subsidy = allocation_by_line.get(line["line_id"], [ZERO, ZERO, ZERO])
            line_subsidy = subsidy[1] + subsidy[2]
            if terminal == "CANCELLED":
                line_subsidy = qmoney(line_subsidy * (ratio if 'ratio' in locals() else ONE), decimals)
            line_data.append({"line_id": line["line_id"], "category": category, "gross": money(gross_value, decimals),
                              "refund_gross": money(gross_value - line_subsidy, decimals), "tax": money(tax, decimals),
                              "net": money(net, decimals), "commission_base": money(base, decimals)})
        return splits, {k: money(v, decimals) for k, v in breakdown.items()}, prior_gmv + effective_gmv, line_data

    def _duplicate_event(self, conn, event_id: str):
        row = conn.execute("SELECT * FROM events WHERE event_id=?", (event_id,)).fetchone()
        if row is None:
            return None
        if row["order_id"]:
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (row["order_id"],)).fetchone()
            if order:
                return order
        return True

    def create_order(self, payload: dict) -> tuple[int, dict]:
        for key in ("event_id", "order_id", "country", "store_id", "order_currency", "ordered_at", "recorded_at", "customer_paid", "lines"):
            if key not in payload:
                raise APIError(400, "INVALID_REQUEST")
        if not isinstance(payload["lines"], list) or not payload["lines"]:
            raise APIError(400, "INVALID_LINES")
        seen_lines = set()
        for line in payload["lines"]:
            if not line.get("line_id") or line["line_id"] in seen_lines:
                raise APIError(400, "INVALID_LINES")
            seen_lines.add(line["line_id"])
            if isinstance(line.get("qty"), bool) or int(line.get("qty", 0)) <= 0:
                raise APIError(400, "INVALID_QTY")
            if dec(line.get("unit_price"), field="unit_price") < ZERO:
                raise APIError(400, "INVALID_AMOUNT")
        paid = dec(payload["customer_paid"], field="customer_paid")
        if paid < ZERO:
            raise APIError(400, "INVALID_AMOUNT")
        for key in ("customer_delivery_fee", "rider_base_fee", "distance_surcharge", "weather_surcharge", "night_surcharge"):
            if dec((payload.get("delivery_pricing") or {}).get(key, "0"), field=key) < ZERO:
                raise APIError(400, "INVALID_AMOUNT")
        with self.db.transaction() as conn:
            duplicate = self._duplicate_event(conn, payload["event_id"])
            if duplicate is not None:
                order = duplicate if duplicate is not True else conn.execute("SELECT * FROM orders WHERE order_id=?", (payload["order_id"],)).fetchone()
                status = order["status"] if order else "CREATED"
                return 200, {"ok": True, "order_id": payload["order_id"], "duplicate": True, "status": status}
            existing = conn.execute("SELECT * FROM orders WHERE order_id=?", (payload["order_id"],)).fetchone()
            if existing:
                return 200, {"ok": True, "order_id": payload["order_id"], "duplicate": True, "status": existing["status"]}
            store, merchant, agent = self._lineage(conn, payload["store_id"], payload["ordered_at"], payload["recorded_at"])
            if self._store_status_at(conn, payload["store_id"], payload["ordered_at"]) != "ACTIVE":
                raise APIError(409, "STORE_NOT_ACTIVE")
            rule_row = self._active_rule_row(conn, payload["country"], payload["ordered_at"], payload["recorded_at"])
            if rule_row is None:
                raise APIError(404, "RULE_NOT_FOUND")
            rule = json.loads(rule_row["rule_json"])
            decimals = int(rule.get("currency_decimals", 2))
            if payload.get("fx_rate") is not None:
                fx = dec(payload["fx_rate"], field="fx_rate")
            else:
                fx = dec(self._lock_fx_rate(conn, payload["order_currency"], rule.get("settlement_currency"), payload["ordered_at"], payload["recorded_at"]))
            if fx <= ZERO:
                raise APIError(400, "INVALID_FX_RATE")
            normalized = dict(payload)
            normalized["fx_rate"] = format(fx, "f")
            normalized.setdefault("rider_id", None)
            normalized.setdefault("coupons", [])
            normalized["delivery_pricing"] = normalized.get("delivery_pricing") or {}
            normalized["customer_paid"] = money(paid, decimals)
            self._reserve_coupons(conn, normalized, rule)
            conn.execute(
                "INSERT INTO orders(order_id,create_event_id,channel,country,store_id,merchant_id,agent_id,rider_id,order_currency,"
                "ordered_at,recorded_at,status,rule_id,settlement_currency,currency_decimals,fx_rate,payload_json,attribution_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (payload["order_id"], payload["event_id"], payload.get("channel", ""), payload["country"], payload["store_id"],
                 merchant["node_id"], agent["node_id"], normalized["rider_id"], payload["order_currency"], payload["ordered_at"],
                 payload["recorded_at"], "CREATED", rule_row["rule_id"], rule.get("settlement_currency"), decimals, format(fx, "f"),
                 _json(normalized), _json({"store_id": payload["store_id"], "merchant_id_at_occurrence": merchant["node_id"],
                                            "agent_id_at_occurrence": agent["node_id"]})),
            )
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["event_id"], "ORDER_CREATE", payload["order_id"], _json(normalized), payload["recorded_at"]))
            check_stage_fault("FAIL_MID_ORDER_CREATE")
            self._merge_pending(conn, payload["order_id"])
            status = conn.execute("SELECT status FROM orders WHERE order_id=?", (payload["order_id"],)).fetchone()[0]
        return 200, {"ok": True, "order_id": payload["order_id"], "duplicate": False, "status": status}

    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        return self._terminal_request(order_id, "COMPLETE", payload)

    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        if payload.get("stage") not in {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}:
            raise APIError(400, "INVALID_STAGE")
        if payload.get("fault_party") not in {"CUSTOMER", "MERCHANT", "PLATFORM"}:
            raise APIError(400, "INVALID_FAULT_PARTY")
        return self._terminal_request(order_id, "CANCEL", payload)

    def _terminal_request(self, order_id: str, event_type: str, payload: dict) -> tuple[int, dict]:
        if not payload.get("event_id"):
            raise APIError(400, "INVALID_REQUEST")
        occurred_at = payload.get("completed_at") if event_type == "COMPLETE" else payload.get("cancelled_at")
        if not occurred_at or not payload.get("recorded_at"):
            raise APIError(400, "INVALID_REQUEST")
        with self.db.transaction() as conn:
            duplicate = self._duplicate_event(conn, payload["event_id"])
            if duplicate is not None:
                order = duplicate if duplicate is not True else conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
                if order is None:
                    return 200, {"ok": True, "order_id": order_id, "duplicate": True, "status": "PENDING_CREATE"}
                return 200, self._terminal_response(order, duplicate=True)
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                old = conn.execute("SELECT * FROM pending_events WHERE order_id=? AND event_type=?", (order_id, event_type)).fetchone()
                if old is None:
                    conn.execute(
                        "INSERT INTO pending_events(order_id,event_type,event_id,payload_json,occurred_at,recorded_at) VALUES(?,?,?,?,?,?)",
                        (order_id, event_type, payload["event_id"], _json(payload), occurred_at, payload["recorded_at"]),
                    )
                elif iso_key(occurred_at) < iso_key(old["occurred_at"]):
                    conn.execute("UPDATE pending_events SET event_id=?,payload_json=?,occurred_at=?,recorded_at=? WHERE order_id=? AND event_type=?",
                                 (payload["event_id"], _json(payload), occurred_at, payload["recorded_at"], order_id, event_type))
                conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                             (payload["event_id"], event_type, order_id, _json(payload), payload["recorded_at"]))
                check_stage_fault("FAIL_MID_PENDING")
                return 202, {"ok": True, "order_id": order_id, "duplicate": False, "status": "PENDING_CREATE"}
            if order["status"] == "COMPLETED":
                raise APIError(409, "ORDER_ALREADY_COMPLETED")
            if order["status"] == "CANCELLED":
                raise APIError(409, "ORDER_ALREADY_CANCELLED")
            if event_type == "COMPLETE":
                rider_id = payload.get("rider_id", order["rider_id"])
                if rider_id != order["rider_id"]:
                    raise APIError(400, "RIDER_MISMATCH")
            terminal = "COMPLETED" if event_type == "COMPLETE" else "CANCELLED"
            self._settle_terminal(conn, order, terminal, payload, occurred_at)
            updated = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            return 200, self._terminal_response(updated, duplicate=False)

    def _settle_terminal(self, conn, order, terminal: str, payload: dict, occurred_at: str) -> None:
        merged = json.loads(order["payload_json"])
        if terminal == "CANCELLED":
            merged["stage"] = payload["stage"]
            merged["fault_party"] = payload["fault_party"]
        conn.execute("UPDATE orders SET payload_json=? WHERE order_id=?", (_json(merged), order["order_id"]))
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order["order_id"],)).fetchone()
        splits, breakdown, _, line_data = self._calculate(conn, order, terminal, occurred_at)
        conn.execute(
            "UPDATE orders SET status=?,terminal_event_id=?,terminal_at=?,settlement_at=?,splits_json=?,tax_breakdown_json=?,line_settlements_json=? WHERE order_id=?",
            (terminal, payload["event_id"], occurred_at, occurred_at, _json(splits), _json(breakdown), _json(line_data), order["order_id"]),
        )
        check_stage_fault("FAIL_MID_SETTLEMENT")
        conn.execute(
            "INSERT INTO ledger_entries(order_id,entry_type,period,currency,merchant_id,agent_id,rider_id,merchant_delta,platform_delta,"
            "agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation,funds_stage,metadata_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (order["order_id"], "SETTLEMENT", self._resolve_period(conn, order["country"], occurred_at[:7], payload["recorded_at"]), order["settlement_currency"], order["merchant_id"], order["agent_id"],
             order["rider_id"], splits["merchant_net"], splits["platform_net"], splits["agent_net"], splits["rider_net"],
             splits["tax_amount"], splits["customer_paid"], occurred_at, payload["recorded_at"],
             "Order completion settlement" if terminal == "COMPLETED" else "Order cancellation settlement", "PENDING",
             _json({"platform_commission": splits["platform_commission"], "agent_commission": splits["agent_commission"],
                    "gmv_delta": splits["effective_gmv"]})),
        )
        existing_event = conn.execute("SELECT 1 FROM events WHERE event_id=?", (payload["event_id"],)).fetchone()
        if existing_event is None:
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["event_id"], terminal, order["order_id"], _json(payload), payload["recorded_at"]))
        conn.execute("DELETE FROM pending_events WHERE order_id=?", (order["order_id"],))
        if terminal == "CANCELLED" and payload.get("stage") == "BEFORE_ACCEPT":
            self._refund_coupon_budget(conn, order["order_id"])
        check_stage_fault("FAIL_AFTER_LEDGER")
        self._after_terminal(conn, order["order_id"])

    def _terminal_response(self, order, duplicate: bool) -> dict:
        splits = json.loads(order["splits_json"] or "{}")
        public = {k: v for k, v in splits.items() if k in {
            "customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"
        }}
        return {"ok": True, "order_id": order["order_id"], "duplicate": duplicate, "status": order["status"],
                "settlement_currency": order["settlement_currency"], "splits": public}

    def _merge_pending(self, conn, order_id: str) -> None:
        rows = conn.execute("SELECT * FROM pending_events WHERE order_id=? ORDER BY occurred_at,event_type", (order_id,)).fetchall()
        if not rows:
            return
        chosen = rows[0]
        order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
        terminal = "COMPLETED" if chosen["event_type"] == "COMPLETE" else "CANCELLED"
        self._settle_terminal(conn, order, terminal, json.loads(chosen["payload_json"]), chosen["occurred_at"])
        conn.execute("DELETE FROM pending_events WHERE order_id=?", (order_id,))

    # -------------------------- balances and explanation --------------------------
    def _entity_column(self, entity_id: str) -> str:
        row = None
        with self.db.transaction(immediate=False) as conn:
            row = conn.execute("SELECT node_type FROM orgs WHERE node_id=?", (entity_id,)).fetchone()
        if row:
            return {"MERCHANT": "merchant", "AGENT": "agent", "STORE": "merchant"}.get(row["node_type"], "platform")
        if entity_id in {"PLATFORM", "TAX", "CUSTOMER"}:
            return "platform"
        return "rider"

    def _can_access_order(self, conn, order) -> bool:
        actor = get_actor_id()
        if actor == "HQ" or actor in {"PLATFORM", "TAX"}:
            return True
        attribution = json.loads(order["attribution_json"] or "{}")
        if actor in {order["merchant_id"], order["agent_id"], order["store_id"], order["rider_id"],
                     attribution.get("merchant_id_at_occurrence"), attribution.get("agent_id_at_occurrence")}:
            return True
        return actor in self._ancestor_ids(conn, order["merchant_id"])

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        currency = query.get("currency")
        if not currency:
            raise APIError(400, "INVALID_REQUEST")
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            org = conn.execute("SELECT * FROM orgs WHERE node_id=?", (entity_id,)).fetchone()
            if org:
                self._require_org_access(conn, entity_id, as_of)
            elif entity_id not in {"PLATFORM", "TAX", "CUSTOMER"}:
                rider = conn.execute("SELECT * FROM riders WHERE rider_id=?", (entity_id,)).fetchone()
                if rider:
                    if get_actor_id() not in {entity_id, rider["agent_id"], "HQ"} and get_actor_id() not in self._ancestor_ids(conn, rider["agent_id"]):
                        forbidden()
                else:
                    not_found("account")
            elif get_actor_id() not in {"HQ", "PLATFORM"}:
                forbidden()
            column = self._entity_column(entity_id)
            pending = settled = ZERO
            if column == "platform":
                rows = conn.execute("SELECT l.platform_delta,l.funds_stage,o.released_at,l.recorded_at FROM ledger_entries l LEFT JOIN orders o ON o.order_id=l.order_id WHERE l.currency=?", (currency,)).fetchall()
            elif column == "rider":
                rows = conn.execute("SELECT l.rider_delta,l.funds_stage,o.released_at,l.recorded_at FROM ledger_entries l LEFT JOIN orders o ON o.order_id=l.order_id WHERE l.rider_id=? AND l.currency=?", (entity_id, currency)).fetchall()
            else:
                rows = conn.execute(f"SELECT l.{column}_delta,l.funds_stage,o.released_at,l.recorded_at FROM ledger_entries l LEFT JOIN orders o ON o.order_id=l.order_id WHERE l.{column}_id=? AND l.currency=?",
                                    (entity_id, currency)).fetchall()
            for row in rows:
                if as_of and iso_key(row["recorded_at"]) > iso_key(as_of):
                    continue
                amount = dec(row[0])
                released = row["funds_stage"] == "RELEASED" and (not row["released_at"] or not as_of or iso_key(row["released_at"]) <= iso_key(as_of))
                if released:
                    settled += amount
                else:
                    pending += amount
            frozen = ZERO
            if column == "merchant":
                for dispute in conn.execute("SELECT freeze_amount,recorded_at FROM disputes WHERE merchant_id=? AND currency=? AND status='OPEN'", (entity_id, currency)).fetchall():
                    if not as_of or iso_key(dispute["recorded_at"]) <= iso_key(as_of):
                        frozen += dec(dispute["freeze_amount"])
        decimals = 2
        with self.db.transaction(immediate=False) as conn:
            rule = conn.execute("SELECT rule_json FROM rules WHERE country=? ORDER BY effective_from DESC LIMIT 1", (order_country(conn, entity_id),)).fetchone()
            if rule:
                decimals = int(json.loads(rule[0]).get("currency_decimals", 2))
        with self.db.transaction(immediate=False) as conn:
            pending_withdrawal, withdrawn = self._withdrawal_totals(conn, entity_id, currency, as_of)
        debt = max(-(settled - pending_withdrawal - withdrawn), ZERO)
        available = max(settled - pending_withdrawal - withdrawn - frozen, ZERO)
        return 200, {"ok": True, "entity_id": entity_id, "currency": currency, "as_of": as_of,
                     "pending_balance": money(pending, decimals), "settled_balance": money(settled, decimals),
                     "frozen_balance": money(frozen, decimals), "debt_balance": money(debt, decimals),
                     "withdrawn_total": money(withdrawn, decimals), "pending_withdrawal": money(pending_withdrawal, decimals),
                     "available_balance": money(available, decimals)}

    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                not_found("order")
            self._can_access_order(conn, order)
            attribution = json.loads(order["attribution_json"] or "{}")
            store = conn.execute("SELECT * FROM orgs WHERE node_id=?", (order["store_id"],)).fetchone()
            current_merchant = store["parent_id"] if store else attribution.get("merchant_id_at_occurrence")
            merchant = conn.execute("SELECT * FROM orgs WHERE node_id=?", (current_merchant,)).fetchone() if current_merchant else None
            current_agent = merchant["parent_id"] if merchant else attribution.get("agent_id_at_occurrence")
            entries = conn.execute("SELECT * FROM ledger_entries WHERE order_id=? ORDER BY entry_id", (order_id,)).fetchall()
            if as_of:
                entries = [e for e in entries if iso_key(e["recorded_at"]) <= iso_key(as_of)]
            splits = json.loads(order["splits_json"] or "{}")
            public = {k: v for k, v in splits.items() if k in {
                "customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"
            }}
            decimals = int(order["currency_decimals"])
            ledger = [{
                "entry_id": f"LE_{e['entry_id']:04d}", "order_id": e["order_id"], "entry_type": e["entry_type"],
                "period": e["period"], "currency": e["currency"], "merchant_id": e["merchant_id"], "agent_id": e["agent_id"],
                "rider_id": e["rider_id"], "merchant_delta": e["merchant_delta"], "platform_delta": e["platform_delta"],
                "agent_delta": e["agent_delta"], "rider_delta": e["rider_delta"], "tax_delta": e["tax_delta"],
                "customer_cash_delta": e["customer_cash_delta"], "occurred_at": e["occurred_at"], "recorded_at": e["recorded_at"],
                "explanation": e["explanation"],
            } for e in entries]
        funds_stage = "NONE"
        if order["status"] in {"COMPLETED", "CANCELLED"}:
            funds_stage = "RELEASED" if order["released_at"] and (not as_of or iso_key(order["released_at"]) <= iso_key(as_of)) else "PENDING"
        return 200, {"ok": True, "order_id": order_id, "status": order["status"], "funds_stage": funds_stage,
                     "as_of": as_of, "settlement_currency": order["settlement_currency"], "fx_rate_used": order["fx_rate"],
                     "rule_id_used": order["rule_id"], "attribution": {
                         "store_id": attribution.get("store_id", order["store_id"]),
                         "merchant_id_at_occurrence": attribution.get("merchant_id_at_occurrence", order["merchant_id"]),
                         "agent_id_at_occurrence": attribution.get("agent_id_at_occurrence", order["agent_id"]),
                         "current_merchant_id": current_merchant, "current_agent_id": current_agent,
                     }, "tax_breakdown": json.loads(order["tax_breakdown_json"] or "{}"), "net_splits": public,
                     "ledger_entries": ledger}

    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        for key in ("release_id", "country", "release_until", "recorded_at"):
            if not payload.get(key):
                raise APIError(400, "INVALID_REQUEST")
        with self.db.transaction() as conn:
            prior = conn.execute("SELECT result_json FROM releases WHERE release_id=?", (payload["release_id"],)).fetchone()
            if prior:
                result = json.loads(prior[0])
                return 200, {"ok": True, "release_id": payload["release_id"], "released_orders_count": result["released_orders_count"], "duplicate": True}
            rows = conn.execute("SELECT * FROM orders WHERE country=? AND status IN ('COMPLETED','CANCELLED') AND released_at IS NULL", (payload["country"],)).fetchall()
            released = 0
            for order in rows:
                due = add_days(order["settlement_at"], self._settlement_delay(conn, order))
                if iso_key(due) <= iso_key(payload["release_until"]):
                    conn.execute("UPDATE orders SET released_at=?,release_id=? WHERE order_id=?",
                                 (payload["release_until"], payload["release_id"], order["order_id"]))
                    conn.execute("UPDATE ledger_entries SET funds_stage='RELEASED' WHERE order_id=? AND funds_stage='PENDING'", (order["order_id"],))
                    released += 1
                    check_stage_fault("FAIL_MID_RELEASE")
            result = {"ok": True, "release_id": payload["release_id"], "released_orders_count": released}
            conn.execute("INSERT INTO releases(release_id,country,release_until,recorded_at,result_json) VALUES(?,?,?,?,?)",
                         (payload["release_id"], payload["country"], payload["release_until"], payload["recorded_at"], _json(result)))
            conn.execute("INSERT INTO events(event_id,event_type,order_id,payload_json,recorded_at) VALUES(?,?,?,?,?)",
                         (payload["release_id"], "SETTLEMENT_RELEASE", None, _json(payload), payload["recorded_at"]))
        return 200, result


def order_country(conn, entity_id: str) -> str:
    row = conn.execute("SELECT country FROM orgs WHERE node_id=?", (entity_id,)).fetchone()
    if row:
        return row[0]
    row = conn.execute("SELECT country FROM riders WHERE rider_id=?", (entity_id,)).fetchone()
    return row[0] if row else "DE"
