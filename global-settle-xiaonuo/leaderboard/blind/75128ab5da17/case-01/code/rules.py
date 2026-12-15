# -*- coding: utf-8 -*-
"""国家清结算规则发布、多时间线检索与抽成阶梯匹配。"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
import sqlite3

from money import ZERO, ValidationError, quantize_amount, to_decimal
from time_utils import now_utc_iso, to_utc_key

VALID_TAX_MODES = {"INCLUSIVE", "EXCLUSIVE"}
VALID_CONTRACT_TARGETS = {"MERCHANT", "STORE"}


@dataclass(frozen=True)
class RuleSpec:
    rule_id: str
    country: str
    settlement_currency: str
    currency_decimals: int
    tax_mode: str
    default_tax_rate: Decimal
    category_tax_rates: dict[str, Decimal]
    settlement_delay_days: int
    commission_tiers: list[dict]
    annual_rebate_tiers: list[dict]
    ext_config: dict


class RuleService:
    def publish_rule(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        rule_id = str(payload.get("rule_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        settlement_currency = str(payload.get("settlement_currency") or "").strip().upper()
        tax_mode = str(payload.get("tax_mode") or "INCLUSIVE").strip().upper()
        if not rule_id or not country or not settlement_currency or tax_mode not in VALID_TAX_MODES:
            return 400, {"ok": False, "error": "INVALID_RULE_PAYLOAD"}

        try:
            currency_decimals = int(payload.get("currency_decimals", 2))
            if currency_decimals < 0 or currency_decimals > 6:
                return 400, {"ok": False, "error": "INVALID_CURRENCY_DECIMALS"}
            delay_days = int(payload.get("settlement_delay_days", 0))
            if delay_days < 0:
                return 400, {"ok": False, "error": "INVALID_SETTLEMENT_DELAY"}
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "INVALID_RULE_NUMERIC_FIELD"}

        raw_default_tax = payload.get("default_tax_rate")
        if raw_default_tax is None:
            raw_default_tax = payload.get("tax_rate", "0")
        try:
            default_tax_rate = str(to_decimal(raw_default_tax, "default_tax_rate"))
            cat_rates_raw = payload.get("category_tax_rates") or {}
            cat_rates = {str(k): str(to_decimal(v, f"category_tax_rates.{k}")) for k, v in cat_rates_raw.items()}
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_TAX_RATE", "detail": str(exc)}

        effective_from = str(payload.get("effective_from") or now_utc_iso()).strip()
        effective_to = payload.get("effective_to")
        if effective_to is not None:
            effective_to = str(effective_to).strip() or None
        published_at = str(payload.get("published_at") or now_utc_iso()).strip()

        try:
            eff_from_utc = to_utc_key(effective_from)
            eff_to_utc = to_utc_key(effective_to) if effective_to else None
            pub_utc = to_utc_key(published_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        existing = conn.execute("SELECT rule_id FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
        if existing:
            return 200, {"ok": True, "rule_id": rule_id}

        commission_tiers = payload.get("commission_tiers") or []
        annual_rebate_tiers = payload.get("annual_rebate_tiers") or []
        ext_config = payload.get("ext_config") or {}

        conn.execute(
            """
            INSERT INTO rules(
                rule_id, country, settlement_currency, currency_decimals,
                effective_from, effective_from_utc, effective_to, effective_to_utc,
                published_at, published_at_utc, tax_mode, default_tax_rate,
                category_tax_rates_json, settlement_delay_days,
                commission_tiers_json, annual_rebate_tiers_json, ext_config_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rule_id,
                country,
                settlement_currency,
                currency_decimals,
                effective_from,
                eff_from_utc,
                effective_to,
                eff_to_utc,
                published_at,
                pub_utc,
                tax_mode,
                default_tax_rate,
                json.dumps(cat_rates, ensure_ascii=False),
                delay_days,
                json.dumps(commission_tiers, ensure_ascii=False),
                json.dumps(annual_rebate_tiers, ensure_ascii=False),
                json.dumps(ext_config, ensure_ascii=False),
            ),
        )
        return 200, {"ok": True, "rule_id": rule_id}

    @staticmethod
    def _row_to_spec(row: sqlite3.Row) -> RuleSpec:
        cat_raw = json.loads(row["category_tax_rates_json"])
        cat_rates = {k: Decimal(v) for k, v in cat_raw.items()}
        return RuleSpec(
            rule_id=row["rule_id"],
            country=row["country"],
            settlement_currency=row["settlement_currency"],
            currency_decimals=int(row["currency_decimals"]),
            tax_mode=row["tax_mode"],
            default_tax_rate=Decimal(row["default_tax_rate"]),
            category_tax_rates=cat_rates,
            settlement_delay_days=int(row["settlement_delay_days"]),
            commission_tiers=json.loads(row["commission_tiers_json"]),
            annual_rebate_tiers=json.loads(row["annual_rebate_tiers_json"]),
            ext_config=json.loads(row["ext_config_json"]),
        )

    def resolve_active_rule(
        self,
        conn: sqlite3.Connection,
        country: str,
        at_utc: str,
        as_of_utc: str | None = None,
    ) -> RuleSpec | None:
        clauses = [
            "country = ?",
            "effective_from_utc <= ?",
            "(effective_to_utc IS NULL OR ? < effective_to_utc)",
        ]
        params: list[str] = [country.upper(), at_utc, at_utc]
        if as_of_utc is not None:
            clauses.append("published_at_utc <= ?")
            params.append(as_of_utc)
        row = conn.execute(
            f"""
            SELECT * FROM rules
            WHERE {' AND '.join(clauses)}
            ORDER BY effective_from_utc DESC, published_at_utc DESC, seq DESC
            LIMIT 1
            """,
            params,
        ).fetchone()
        return self._row_to_spec(row) if row else None

    def get_rule_by_id(self, conn: sqlite3.Connection, rule_id: str) -> RuleSpec | None:
        row = conn.execute("SELECT * FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
        return self._row_to_spec(row) if row else None

    def get_currency_decimals(self, conn: sqlite3.Connection, currency: str) -> int:
        row = conn.execute(
            """
            SELECT currency_decimals FROM rules
            WHERE settlement_currency = ?
            ORDER BY published_at_utc DESC, seq DESC
            LIMIT 1
            """,
            (currency.upper(),),
        ).fetchone()
        if row:
            return int(row["currency_decimals"])
        # 零位小数常见币种兜底
        if currency.upper() in {"JPY", "KRW", "VND", "IDR"}:
            return 0
        return 2

    def get_active_rule(self, conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict]:
        country = (query.get("country") or "").strip().upper()
        at_raw = (query.get("at") or now_utc_iso()).strip()
        as_of_raw = query.get("as_of")
        if not country:
            return 400, {"ok": False, "error": "MISSING_COUNTRY"}
        try:
            at_utc = to_utc_key(at_raw)
            as_of_utc = to_utc_key(as_of_raw) if as_of_raw else None
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        spec = self.resolve_active_rule(conn, country, at_utc, as_of_utc)
        if not spec:
            return 404, {"ok": False, "error": "RULE_NOT_FOUND"}
        return 200, {
            "ok": True,
            "rule_id": spec.rule_id,
            "country": spec.country,
            "settlement_currency": spec.settlement_currency,
            "currency_decimals": spec.currency_decimals,
            "tax_mode": spec.tax_mode,
        }

    @staticmethod
    def compute_cumulative_commission(tiers: list[dict], total_gmv: Decimal) -> tuple[Decimal, Decimal]:
        """超额累进分段计算累计 (platform_comm_raw, agent_comm_raw)。"""
        if total_gmv <= ZERO or not tiers:
            return ZERO, ZERO
        sorted_tiers = sorted(tiers, key=lambda t: Decimal(str(t.get("min_gmv", "0"))))
        plat_total = ZERO
        agent_total = ZERO
        for tier in sorted_tiers:
            min_g = Decimal(str(tier.get("min_gmv", "0")))
            max_raw = tier.get("max_gmv")
            max_g = Decimal(str(max_raw)) if max_raw is not None else None
            if total_gmv <= min_g:
                break
            upper = min(total_gmv, max_g) if max_g is not None else total_gmv
            slice_gmv = max(ZERO, upper - min_g)
            plat_total += slice_gmv * Decimal(str(tier.get("platform_rate", "0")))
            agent_total += slice_gmv * Decimal(str(tier.get("agent_rate", "0")))
        return plat_total, agent_total

    @classmethod
    def compute_progressive_order_commission(
        cls, tiers: list[dict], prev_gmv: Decimal, order_gmv: Decimal, decimals: int
    ) -> tuple[Decimal, Decimal]:
        """计算当单超额累进分段佣金：C(prev + order) - C(prev)。"""
        if order_gmv <= ZERO:
            return quantize_amount(ZERO, decimals), quantize_amount(ZERO, decimals)
        p1, a1 = cls.compute_cumulative_commission(tiers, prev_gmv)
        p2, a2 = cls.compute_cumulative_commission(tiers, prev_gmv + order_gmv)
        return quantize_amount(p2 - p1, decimals), quantize_amount(a2 - a1, decimals)

    def override_contract(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        contract_id = str(payload.get("contract_id") or "").strip()
        target_id = str(payload.get("target_id") or "").strip()
        target_type = str(payload.get("target_type") or "").strip().upper()
        if not contract_id or not target_id or target_type not in VALID_CONTRACT_TARGETS:
            return 400, {"ok": False, "error": "INVALID_CONTRACT_PAYLOAD"}

        commission_tiers = payload.get("commission_tiers")
        if not isinstance(commission_tiers, list):
            return 400, {"ok": False, "error": "INVALID_COMMISSION_TIERS"}

        delay_raw = payload.get("settlement_delay_days")
        delay_days: int | None = None
        if delay_raw is not None:
            try:
                delay_days = int(delay_raw)
                if delay_days < 0:
                    return 400, {"ok": False, "error": "INVALID_SETTLEMENT_DELAY"}
            except (TypeError, ValueError):
                return 400, {"ok": False, "error": "INVALID_SETTLEMENT_DELAY"}

        effective_from = str(payload.get("effective_from") or now_utc_iso()).strip()
        effective_to = payload.get("effective_to")
        if effective_to is not None:
            effective_to = str(effective_to).strip() or None
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        try:
            eff_from_utc = to_utc_key(effective_from)
            eff_to_utc = to_utc_key(effective_to) if effective_to else None
            rec_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        existing = conn.execute(
            "SELECT contract_id, target_id FROM contract_overrides WHERE contract_id = ?",
            (contract_id,),
        ).fetchone()
        if existing:
            return 200, {"ok": True, "contract_id": existing["contract_id"], "target_id": existing["target_id"]}

        conn.execute(
            """
            INSERT INTO contract_overrides(
                contract_id, target_id, target_type, commission_tiers_json, settlement_delay_days,
                effective_from, effective_from_utc, effective_to, effective_to_utc,
                recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                contract_id,
                target_id,
                target_type,
                json.dumps(commission_tiers, ensure_ascii=False),
                delay_days,
                effective_from,
                eff_from_utc,
                effective_to,
                eff_to_utc,
                recorded_at,
                rec_utc,
            ),
        )
        return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}

    def resolve_contract_override(
        self,
        conn: sqlite3.Connection,
        store_id: str | None,
        merchant_id: str | None,
        at_utc: str,
    ) -> tuple[list[dict] | None, int | None]:
        """按 门店专属 > 商家专属 优先级解析协议覆盖。"""
        for target_type, target_id in (("STORE", store_id), ("MERCHANT", merchant_id)):
            if not target_id:
                continue
            row = conn.execute(
                """
                SELECT commission_tiers_json, settlement_delay_days
                FROM contract_overrides
                WHERE target_type = ? AND target_id = ?
                  AND effective_from_utc <= ?
                  AND (effective_to_utc IS NULL OR ? < effective_to_utc)
                ORDER BY effective_from_utc DESC, recorded_at_utc DESC, seq DESC
                LIMIT 1
                """,
                (target_type, target_id, at_utc, at_utc),
            ).fetchone()
            if row:
                tiers = json.loads(row["commission_tiers_json"])
                delay = int(row["settlement_delay_days"]) if row["settlement_delay_days"] is not None else None
                return tiers, delay
        return None, None

    def resolve_effective_terms(
        self,
        conn: sqlite3.Connection,
        country: str,
        store_id: str | None,
        merchant_id: str | None,
        ordered_at_utc: str,
        occurred_at_utc: str,
    ) -> tuple[RuleSpec, list[dict], int]:
        """联合解析国家规则与门店/商家专属协议，返回 (rule, commission_tiers, settlement_delay_days)。"""
        rule = self.resolve_active_rule(conn, country, ordered_at_utc)
        if not rule:
            rule = self.resolve_active_rule(conn, country, occurred_at_utc)
        if not rule:
            raise ValueError(f"找不到国家 {country} 的有效清结算规则")

        override_tiers, override_delay = self.resolve_contract_override(
            conn, store_id, merchant_id, ordered_at_utc
        )
        tiers = override_tiers if override_tiers is not None else rule.commission_tiers
        delay = override_delay if override_delay is not None else rule.settlement_delay_days
        return rule, tiers, delay

    @staticmethod
    def match_commission_rates(tiers: list[dict], cumulative_gmv: Decimal) -> tuple[Decimal, Decimal]:
        """按当月累计不含税 GMV 匹配阶梯档位 [min_gmv, max_gmv)。"""
        if not tiers:
            return ZERO, ZERO
        sorted_tiers = sorted(tiers, key=lambda t: Decimal(str(t.get("min_gmv", "0"))))
        matched = sorted_tiers[0]
        for tier in sorted_tiers:
            min_gmv = Decimal(str(tier.get("min_gmv", "0")))
            max_raw = tier.get("max_gmv")
            max_gmv = Decimal(str(max_raw)) if max_raw is not None else None
            if cumulative_gmv >= min_gmv and (max_gmv is None or cumulative_gmv < max_gmv):
                matched = tier
                break
            if cumulative_gmv >= min_gmv:
                matched = tier
        return (
            Decimal(str(matched.get("platform_rate", "0"))),
            Decimal(str(matched.get("agent_rate", "0"))),
        )
