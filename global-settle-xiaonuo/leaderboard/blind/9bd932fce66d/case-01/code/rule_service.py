# -*- coding: utf-8 -*-
"""国家清结算规则与商家/门店专属协议覆盖服务模块（优先级：门店协议 > 商家协议 > 国家通用规则）。"""
from __future__ import annotations

import json
import sqlite3

from db import DatabaseManager
from money import (
    NotFoundError,
    ValidationError,
    canonical_ts,
    default_currency_decimals,
    now_iso,
    to_non_negative_decimal,
)

VALID_TAX_MODES = frozenset({"INCLUSIVE", "EXCLUSIVE"})
VALID_CONTRACT_TARGETS = frozenset({"MERCHANT", "STORE"})


class RuleService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def publish_rule(self, payload: dict) -> tuple[int, dict]:
        rule_id = (payload.get("rule_id") or "").strip()
        country = (payload.get("country") or "").strip().upper()
        currency = (payload.get("settlement_currency") or "").strip().upper()
        if not rule_id or not country or not currency:
            raise ValidationError("rule_id, country, settlement_currency are required")

        try:
            decimals = int(payload.get("currency_decimals", default_currency_decimals(currency)))
        except (TypeError, ValueError) as exc:
            raise ValidationError("currency_decimals must be an integer") from exc
        if decimals < 0 or decimals > 8:
            raise ValidationError(f"Invalid currency_decimals: {decimals}")

        tax_mode = (payload.get("tax_mode") or "INCLUSIVE").strip().upper()
        if tax_mode not in VALID_TAX_MODES:
            raise ValidationError(f"Invalid tax_mode: {tax_mode}")

        raw_default_tax = payload.get("default_tax_rate")
        if raw_default_tax is None:
            raw_default_tax = payload.get("tax_rate", "0")
        default_tax_rate = str(to_non_negative_decimal(raw_default_tax, "default_tax_rate"))

        cat_rates_raw = payload.get("category_tax_rates") or {}
        if not isinstance(cat_rates_raw, dict):
            raise ValidationError("category_tax_rates must be an object")
        cat_rates = {str(k): str(to_non_negative_decimal(v, f"category_tax_rates.{k}")) for k, v in cat_rates_raw.items()}

        try:
            delay_days = int(payload.get("settlement_delay_days", 0))
        except (TypeError, ValueError) as exc:
            raise ValidationError("settlement_delay_days must be an integer") from exc
        if delay_days < 0:
            raise ValidationError("settlement_delay_days must be >= 0")

        commission_tiers = payload.get("commission_tiers") or []
        annual_rebate_tiers = payload.get("annual_rebate_tiers") or []
        ext_config = payload.get("ext_config") or {}

        eff_from_raw = payload.get("effective_from") or now_iso()
        eff_from_ts = canonical_ts(eff_from_raw, "effective_from")
        eff_to_raw = payload.get("effective_to")
        eff_to_ts = canonical_ts(eff_to_raw, "effective_to") if eff_to_raw else None
        pub_raw = payload.get("published_at") or payload.get("recorded_at") or eff_from_raw
        pub_ts = canonical_ts(pub_raw, "published_at")

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO rules(
                    rule_id, country, settlement_currency, currency_decimals,
                    effective_from, effective_from_raw, effective_to, effective_to_raw,
                    published_at, published_at_raw, tax_mode, default_tax_rate,
                    category_tax_rates_json, settlement_delay_days,
                    commission_tiers_json, annual_rebate_tiers_json, ext_config_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rule_id) DO UPDATE SET
                    country = excluded.country,
                    settlement_currency = excluded.settlement_currency,
                    currency_decimals = excluded.currency_decimals,
                    effective_from = excluded.effective_from,
                    effective_from_raw = excluded.effective_from_raw,
                    effective_to = excluded.effective_to,
                    effective_to_raw = excluded.effective_to_raw,
                    published_at = excluded.published_at,
                    published_at_raw = excluded.published_at_raw,
                    tax_mode = excluded.tax_mode,
                    default_tax_rate = excluded.default_tax_rate,
                    category_tax_rates_json = excluded.category_tax_rates_json,
                    settlement_delay_days = excluded.settlement_delay_days,
                    commission_tiers_json = excluded.commission_tiers_json,
                    annual_rebate_tiers_json = excluded.annual_rebate_tiers_json,
                    ext_config_json = excluded.ext_config_json
                """,
                (
                    rule_id,
                    country,
                    currency,
                    decimals,
                    eff_from_ts,
                    eff_from_raw,
                    eff_to_ts,
                    eff_to_raw,
                    pub_ts,
                    pub_raw,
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

    # -------------------- #16 商家/门店专属协议覆盖 --------------------

    def override_contract(self, payload: dict) -> tuple[int, dict]:
        contract_id = (payload.get("contract_id") or "").strip()
        target_id = (payload.get("target_id") or "").strip()
        target_type = (payload.get("target_type") or "").strip().upper()
        if not contract_id or not target_id:
            raise ValidationError("contract_id and target_id are required")
        if target_type not in VALID_CONTRACT_TARGETS:
            raise ValidationError(f"Invalid target_type: {target_type}")

        tiers = payload.get("commission_tiers")
        tiers_json = json.dumps(tiers, ensure_ascii=False) if tiers is not None else None

        delay_raw = payload.get("settlement_delay_days")
        delay_days = None
        if delay_raw is not None:
            try:
                delay_days = int(delay_raw)
            except (TypeError, ValueError) as exc:
                raise ValidationError("settlement_delay_days must be an integer") from exc
            if delay_days < 0:
                raise ValidationError("settlement_delay_days must be >= 0")

        eff_from_raw = payload.get("effective_from") or now_iso()
        eff_from_ts = canonical_ts(eff_from_raw, "effective_from")
        eff_to_raw = payload.get("effective_to")
        eff_to_ts = canonical_ts(eff_to_raw, "effective_to") if eff_to_raw else None
        rec_raw = payload.get("recorded_at") or eff_from_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO contract_overrides(
                    contract_id, target_id, target_type, commission_tiers_json, settlement_delay_days,
                    effective_from, effective_from_raw, effective_to, effective_to_raw,
                    recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(contract_id) DO UPDATE SET
                    target_id = excluded.target_id,
                    target_type = excluded.target_type,
                    commission_tiers_json = excluded.commission_tiers_json,
                    settlement_delay_days = excluded.settlement_delay_days,
                    effective_from = excluded.effective_from,
                    effective_from_raw = excluded.effective_from_raw,
                    effective_to = excluded.effective_to,
                    effective_to_raw = excluded.effective_to_raw,
                    recorded_at = excluded.recorded_at,
                    recorded_at_raw = excluded.recorded_at_raw
                """,
                (
                    contract_id,
                    target_id,
                    target_type,
                    tiers_json,
                    delay_days,
                    eff_from_ts,
                    eff_from_raw,
                    eff_to_ts,
                    eff_to_raw,
                    rec_ts,
                    rec_raw,
                ),
            )

        return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}

    def resolve_contract_override(
        self,
        conn: sqlite3.Connection,
        *,
        target_type: str,
        target_id: str | None,
        at_ts: str,
        as_of_ts: str | None = None,
    ) -> dict | None:
        if not target_id:
            return None
        clauses = [
            "target_type = ?",
            "target_id = ?",
            "effective_from <= ?",
            "(effective_to IS NULL OR ? < effective_to)",
        ]
        params: list[str] = [target_type.upper(), target_id, at_ts, at_ts]
        if as_of_ts is not None:
            clauses.append("recorded_at <= ?")
            params.append(as_of_ts)
        row = conn.execute(
            f"""
            SELECT * FROM contract_overrides
            WHERE {' AND '.join(clauses)}
            ORDER BY effective_from DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            params,
        ).fetchone()
        if not row:
            return None
        return {
            "contract_id": row["contract_id"],
            "target_id": row["target_id"],
            "target_type": row["target_type"],
            "commission_tiers": json.loads(row["commission_tiers_json"]) if row["commission_tiers_json"] is not None else None,
            "settlement_delay_days": int(row["settlement_delay_days"]) if row["settlement_delay_days"] is not None else None,
        }

    def resolve_active_rule(
        self,
        conn: sqlite3.Connection,
        country: str,
        at_ts: str,
        as_of_ts: str | None = None,
    ) -> dict | None:
        clauses = [
            "country = ?",
            "effective_from <= ?",
            "(effective_to IS NULL OR ? < effective_to)",
        ]
        params: list[str] = [country.upper(), at_ts, at_ts]
        if as_of_ts is not None:
            clauses.append("published_at <= ?")
            params.append(as_of_ts)

        row = conn.execute(
            f"""
            SELECT * FROM rules
            WHERE {' AND '.join(clauses)}
            ORDER BY effective_from DESC, published_at DESC, id DESC
            LIMIT 1
            """,
            params,
        ).fetchone()
        if not row:
            return None
        return self._row_to_rule(row)

    def resolve_rule_by_id(self, conn: sqlite3.Connection, rule_id: str | None) -> dict | None:
        if not rule_id:
            return None
        row = conn.execute("SELECT * FROM rules WHERE rule_id = ?", (rule_id,)).fetchone()
        return self._row_to_rule(row) if row else None

    def resolve_effective_rule(
        self,
        conn: sqlite3.Connection,
        *,
        country: str,
        store_id: str | None,
        merchant_id: str | None,
        at_ts: str,
        as_of_ts: str | None = None,
    ) -> dict | None:
        """合成最终生效规则：门店协议 > 商家协议 > 国家通用规则。"""
        base = self.resolve_active_rule(conn, country=country, at_ts=at_ts, as_of_ts=as_of_ts)
        if base is None:
            return None

        effective = dict(base)
        effective["contract_id_used"] = None

        merch_ov = self.resolve_contract_override(
            conn, target_type="MERCHANT", target_id=merchant_id, at_ts=at_ts, as_of_ts=as_of_ts
        )
        store_ov = self.resolve_contract_override(
            conn, target_type="STORE", target_id=store_id, at_ts=at_ts, as_of_ts=as_of_ts
        )

        # 先叠商家协议，再叠门店协议（门店优先级最高）
        for ov in (merch_ov, store_ov):
            if ov is None:
                continue
            if ov["commission_tiers"] is not None:
                effective["commission_tiers"] = ov["commission_tiers"]
            if ov["settlement_delay_days"] is not None:
                effective["settlement_delay_days"] = ov["settlement_delay_days"]
            effective["contract_id_used"] = ov["contract_id"]

        return effective

    def get_currency_decimals(self, conn: sqlite3.Connection, currency: str) -> int:
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY id DESC LIMIT 1",
            ((currency or "").upper(),),
        ).fetchone()
        if row is not None:
            return int(row["currency_decimals"])
        return default_currency_decimals(currency)

    def get_active_rule(self, query: dict[str, str]) -> tuple[int, dict]:
        country = (query.get("country") or "").strip().upper()
        at_raw = query.get("at")
        if not country or not at_raw:
            raise ValidationError("country and at query parameters are required")
        at_ts = canonical_ts(at_raw, "at")
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None

        with self.db.read_connection() as conn:
            rule = self.resolve_active_rule(conn, country=country, at_ts=at_ts, as_of_ts=as_of_ts)
            if rule is None:
                raise NotFoundError(f"No active rule for country={country} at={at_raw}")
            return 200, {
                "ok": True,
                "rule_id": rule["rule_id"],
                "country": rule["country"],
                "settlement_currency": rule["settlement_currency"],
                "currency_decimals": rule["currency_decimals"],
                "tax_mode": rule["tax_mode"],
            }

    @staticmethod
    def _row_to_rule(row: sqlite3.Row) -> dict:
        return {
            "rule_id": row["rule_id"],
            "country": row["country"],
            "settlement_currency": row["settlement_currency"],
            "currency_decimals": int(row["currency_decimals"]),
            "effective_from": row["effective_from"],
            "effective_from_raw": row["effective_from_raw"],
            "effective_to": row["effective_to"],
            "effective_to_raw": row["effective_to_raw"],
            "published_at": row["published_at"],
            "tax_mode": row["tax_mode"],
            "default_tax_rate": row["default_tax_rate"],
            "category_tax_rates": json.loads(row["category_tax_rates_json"] or "{}"),
            "settlement_delay_days": int(row["settlement_delay_days"]),
            "commission_tiers": json.loads(row["commission_tiers_json"] or "[]"),
            "annual_rebate_tiers": json.loads(row["annual_rebate_tiers_json"] or "[]"),
            "ext_config": json.loads(row["ext_config_json"] or "{}"),
        }
