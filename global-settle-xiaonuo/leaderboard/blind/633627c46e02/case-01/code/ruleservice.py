# -*- coding: utf-8 -*-
"""国家清结算规则域服务：版本化发布、双时间线命中寻址与结构化装载。

规则寻址语义：
  - at（业务时刻）：effective_from <= at < effective_to（to 为空视为无限期）；
  - as_of（知晓截断）：published_at <= as_of，缺省不截断；
  - 多版本命中时取 (effective_from, published_at, rowid) 最新者。
"""
from __future__ import annotations

import json

from db import DatabaseManager
from errors import bad_request, not_found
from money import Decimal, parse_dec
from timeutil import EPOCH, ts

TAX_MODES = ("EXCLUSIVE", "INCLUSIVE")


class RuleService:
    def __init__(self, dbm: DatabaseManager) -> None:
        self.dbm = dbm

    # ---------------- #05 国家清结算规则发布 ----------------
    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        rule_id = payload.get("rule_id")
        country = payload.get("country")
        if not rule_id:
            raise bad_request("MISSING_FIELD", "missing field: rule_id")
        if not country:
            raise bad_request("MISSING_FIELD", "missing field: country")
        rule_id, country = str(rule_id), str(country)
        currency = payload.get("settlement_currency")
        decimals = payload.get("currency_decimals", 2)
        tax_mode = payload.get("tax_mode", "EXCLUSIVE")
        if tax_mode not in TAX_MODES:
            raise bad_request("INVALID_TAX_MODE", f"tax_mode must be one of {TAX_MODES}")
        try:
            decimals = int(decimals)
            if not 0 <= decimals <= 6:
                raise ValueError
        except (TypeError, ValueError):
            raise bad_request("INVALID_DECIMALS", "currency_decimals must be an integer in [0, 6]")
        try:
            delay_days = int(payload.get("settlement_delay_days", 0))
        except (TypeError, ValueError):
            raise bad_request("INVALID_DELAY", "settlement_delay_days must be an integer")

        # 兼容简写：仅传 tax_rate 时等价 default_tax_rate = tax_rate
        default_rate_raw = payload.get("default_tax_rate", payload.get("tax_rate", "0"))
        default_rate = parse_dec(default_rate_raw, "default_tax_rate")

        cat_rates: dict[str, str] = {}
        for cat, rate in (payload.get("category_tax_rates") or {}).items():
            parse_dec(rate, f"category_tax_rates.{cat}")  # 仅校验可解析
            cat_rates[str(cat)] = str(rate)

        tiers_raw = payload.get("commission_tiers") or []
        rebate_raw = payload.get("annual_rebate_tiers") or []
        ext_config = payload.get("ext_config") or {}

        row = (
            rule_id, country, currency, decimals,
            payload.get("effective_from"), payload.get("effective_to"), payload.get("published_at"),
            tax_mode, str(default_rate), json.dumps(cat_rates, ensure_ascii=False),
            delay_days, json.dumps(tiers_raw, ensure_ascii=False),
            json.dumps(rebate_raw, ensure_ascii=False),
            json.dumps(ext_config, ensure_ascii=False),
            json.dumps(payload, ensure_ascii=False),
        )
        with self.dbm.transaction() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO rules
                   (rule_id, country, settlement_currency, currency_decimals,
                    effective_from, effective_to, published_at, tax_mode, default_tax_rate,
                    category_tax_rates_json, settlement_delay_days, commission_tiers_json,
                    annual_rebate_tiers_json, ext_config_json, raw_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                row,
            )
        return 200, {"ok": True, "rule_id": rule_id}

    # ---------------- 专属协议覆盖（Round 2 #16） ----------------
    def resolve_effective(self, conn, country: str, store_id, merchant_id, at: str | None) -> dict | None:
        """寻址生效计费配置：门店协议 > 商家协议 > 国家通用规则。

        返回 hydrated 规则副本，tiers 与担保期被协议值覆盖。
        """
        base = self.find_active(conn, country, at=at)
        if base is None:
            return None
        for target_id, target_type in ((store_id, "STORE"), (merchant_id, "MERCHANT")):
            if not target_id:
                continue
            contract = self._find_contract(conn, target_id, target_type, at)
            if contract is not None:
                merged = dict(base)
                merged["commission_tiers"] = contract["tiers"]
                if contract["settlement_delay_days"] is not None:
                    merged["settlement_delay_days"] = contract["settlement_delay_days"]
                merged["contract_id"] = contract["contract_id"]
                return merged
        return base

    def _find_contract(self, conn, target_id: str, target_type: str, at: str | None) -> dict | None:
        from timeutil import EPOCH as _E

        rows = conn.execute(
            "SELECT * FROM contracts WHERE target_id = ? AND target_type = ?", (target_id, target_type)
        ).fetchall()
        at_dt = ts(at) if at else None
        best = None
        for row in rows:
            eff_from = ts(row["effective_from"] or "")
            eff_to = ts(row["effective_to"] or "")
            if at_dt is not None:
                if eff_from and at_dt < eff_from:
                    continue
                if eff_to and at_dt >= eff_to:
                    continue
            key = (eff_from or _E, row["contract_id"])
            if best is None or key > best[0]:
                best = (key, row)
        if best is None:
            return None
        row = best[1]
        tiers = []
        for t in json.loads(row["commission_tiers_json"] or "[]"):
            tiers.append({
                "min_gmv": parse_dec(t.get("min_gmv", "0"), "min_gmv"),
                "max_gmv": parse_dec(t["max_gmv"], "max_gmv") if t.get("max_gmv") is not None else None,
                "platform_rate": parse_dec(t.get("platform_rate", "0"), "platform_rate"),
                "agent_rate": parse_dec(t.get("agent_rate", "0"), "agent_rate"),
            })
        tiers.sort(key=lambda t: t["min_gmv"])
        return {
            "contract_id": row["contract_id"],
            "tiers": tiers,
            "settlement_delay_days": int(row["settlement_delay_days"]) if row["settlement_delay_days"] is not None else None,
        }

    def publish_contract(self, payload: dict) -> tuple[int, dict]:
        contract_id = payload.get("contract_id")
        target_id = payload.get("target_id")
        target_type = payload.get("target_type")
        if not contract_id:
            raise bad_request("MISSING_FIELD", "missing field: contract_id")
        if not target_id or target_type not in ("MERCHANT", "STORE"):
            raise bad_request("INVALID_TARGET", "target_id/target_type must be a MERCHANT or STORE")
        tiers_raw = payload.get("commission_tiers") or []
        try:
            tiers = []
            for t in tiers_raw:
                parse_dec(t.get("min_gmv", "0"), "min_gmv")
                if t.get("max_gmv") is not None:
                    parse_dec(t["max_gmv"], "max_gmv")
                parse_dec(t.get("platform_rate", "0"), "platform_rate")
                parse_dec(t.get("agent_rate", "0"), "agent_rate")
                tiers.append(t)
        except (ValueError, ArithmeticError) as e:
            raise bad_request("INVALID_TIERS", str(e))
        delay = payload.get("settlement_delay_days")
        if delay is not None:
            try:
                delay = int(delay)
            except (TypeError, ValueError):
                raise bad_request("INVALID_DELAY", "settlement_delay_days must be an integer")
        with self.dbm.transaction() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO contracts
                   (contract_id, target_id, target_type, commission_tiers_json,
                    settlement_delay_days, effective_from, effective_to, recorded_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (str(contract_id), str(target_id), target_type,
                 json.dumps(tiers, ensure_ascii=False), delay,
                 payload.get("effective_from"), payload.get("effective_to"), payload.get("recorded_at")),
            )
        return 200, {"ok": True, "contract_id": str(contract_id), "target_id": str(target_id)}

    # ---------------- #06 查询当前命中规则 ----------------
    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        country = query.get("country")
        if not country:
            raise bad_request("MISSING_COUNTRY", "query parameter country is required")
        at = query.get("at")
        as_of = query.get("as_of")
        with self.dbm.transaction(immediate=False) as conn:
            rule = self.find_active(conn, country, at=at, as_of=as_of)
        if rule is None:
            raise not_found("RULE_NOT_FOUND")
        return 200, {
            "ok": True,
            "rule_id": rule["rule_id"],
            "country": rule["country"],
            "settlement_currency": rule["settlement_currency"],
            "currency_decimals": rule["currency_decimals"],
            "tax_mode": rule["tax_mode"],
        }

    # ---------------- 内部：规则寻址与结构化装载 ----------------
    def find_active(self, conn, country: str, at: str | None, as_of: str | None = None) -> dict | None:
        rows = conn.execute("SELECT * FROM rules WHERE country = ?", (country,)).fetchall()
        at_dt = ts(at) if at else None
        as_of_dt = ts(as_of) if as_of else None
        best: tuple | None = None
        for row in rows:
            eff_from = ts(row["effective_from"] or "")
            eff_to = ts(row["effective_to"] or "")
            pub = ts(row["published_at"] or "")
            if at_dt is not None:
                if eff_from and eff_from > at_dt:
                    continue
                if eff_to and at_dt >= eff_to:
                    continue
            if as_of_dt is not None:
                if pub and pub > as_of_dt:
                    continue
                if not pub:
                    continue
            key = (eff_from or EPOCH, pub or EPOCH, row["rule_id"])
            if best is None or key > best[0]:
                best = (key, row)
        return self.hydrate(best[1]) if best else None

    def get_by_id(self, conn, rule_id: str) -> dict | None:
        row = conn.execute("SELECT * FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
        return self.hydrate(row) if row else None

    @staticmethod
    def hydrate(row) -> dict:
        """把存储行装载为业务可用结构（Decimal 化税率/阶梯，保留原始 JSON）。"""
        cat_rates = {k: Decimal(str(v)) for k, v in json.loads(row["category_tax_rates_json"] or "{}").items()}
        tiers = []
        for t in json.loads(row["commission_tiers_json"] or "[]"):
            tiers.append({
                "min_gmv": parse_dec(t.get("min_gmv", "0"), "min_gmv"),
                "max_gmv": parse_dec(t["max_gmv"], "max_gmv") if t.get("max_gmv") is not None else None,
                "platform_rate": parse_dec(t.get("platform_rate", "0"), "platform_rate"),
                "agent_rate": parse_dec(t.get("agent_rate", "0"), "agent_rate"),
            })
        tiers.sort(key=lambda t: t["min_gmv"])
        rebates = []
        for t in json.loads(row["annual_rebate_tiers_json"] or "[]"):
            rebates.append({
                "min_annual_gmv": parse_dec(t.get("min_annual_gmv", "0"), "min_annual_gmv"),
                "rebate_rate": parse_dec(t.get("rebate_rate", "0"), "rebate_rate"),
            })
        ext = json.loads(row["ext_config_json"] or "{}")
        return {
            "rule_id": row["rule_id"],
            "country": row["country"],
            "settlement_currency": row["settlement_currency"],
            "currency_decimals": int(row["currency_decimals"]),
            "effective_from": row["effective_from"],
            "effective_to": row["effective_to"],
            "published_at": row["published_at"],
            "tax_mode": row["tax_mode"],
            "default_tax_rate": Decimal(str(row["default_tax_rate"])),
            "category_tax_rates": cat_rates,
            "settlement_delay_days": int(row["settlement_delay_days"]),
            "commission_tiers": tiers,
            "annual_rebate_tiers": rebates,
            "ext_config": ext,
        }
