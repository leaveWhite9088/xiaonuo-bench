# -*- coding: utf-8 -*-
"""多币种官方牌价与跨境提现换汇点差（spread_bps）服务模块（#29–#30）。"""
from __future__ import annotations

from decimal import Decimal
import re
import sqlite3

from db import DatabaseManager
from money import (
    ONE,
    NotFoundError,
    ValidationError,
    canonical_ts,
    fmt_rate,
    now_iso,
    to_positive_decimal,
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TEN_THOUSAND = Decimal("10000")


class FxService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    # -------------------- #29 维护汇率牌价与换汇点差 --------------------

    def upsert_fx_rate(self, payload: dict) -> tuple[int, dict]:
        base = (payload.get("base_currency") or "").strip().upper()
        quote = (payload.get("quote_currency") or "").strip().upper()
        eff_date = (payload.get("effective_date") or "").strip()
        if not base or not quote or not eff_date:
            raise ValidationError("base_currency, quote_currency, effective_date are required")
        if not _DATE_RE.match(eff_date):
            raise ValidationError(f"Invalid effective_date (expected YYYY-MM-DD): {eff_date}")

        rate = to_positive_decimal(payload.get("rate"), "rate")
        try:
            spread_bps = int(payload.get("spread_bps", 0))
        except (TypeError, ValueError) as exc:
            raise ValidationError("spread_bps must be an integer") from exc
        if spread_bps < 0 or spread_bps >= 10000:
            raise ValidationError(f"Invalid spread_bps: {spread_bps}")

        rec_raw = payload.get("recorded_at") or f"{eff_date}T00:00:00Z"
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            dup = conn.execute(
                """
                SELECT id FROM fx_rates
                WHERE base_currency = ? AND quote_currency = ?
                  AND effective_date = ? AND recorded_at = ?
                LIMIT 1
                """,
                (base, quote, eff_date, rec_ts),
            ).fetchone()
            if dup:
                conn.execute(
                    "UPDATE fx_rates SET rate = ?, spread_bps = ? WHERE id = ?",
                    (format(rate, "f"), spread_bps, dup["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO fx_rates(
                        base_currency, quote_currency, rate, spread_bps,
                        effective_date, recorded_at, recorded_at_raw
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (base, quote, format(rate, "f"), spread_bps, eff_date, rec_ts, rec_raw),
                )

        return 200, {
            "ok": True,
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": eff_date,
        }

    # -------------------- 内部牌价解析 --------------------

    def resolve_fx_rate(
        self,
        conn: sqlite3.Connection,
        *,
        base_currency: str,
        quote_currency: str,
        date_str: str,
        as_of_ts: str | None = None,
    ) -> dict | None:
        base = base_currency.strip().upper()
        quote = quote_currency.strip().upper()
        day = date_str[:10]
        if base == quote:
            return {
                "base_currency": base,
                "quote_currency": quote,
                "effective_date": day,
                "rate": ONE,
                "spread_bps": 0,
                "effective_rate_after_spread": ONE,
            }

        clauses = [
            "base_currency = ?",
            "quote_currency = ?",
            "effective_date <= ?",
        ]
        params: list[str] = [base, quote, day]
        if as_of_ts is not None:
            clauses.append("recorded_at <= ?")
            params.append(as_of_ts)

        row = conn.execute(
            f"""
            SELECT base_currency, quote_currency, rate, spread_bps, effective_date
            FROM fx_rates
            WHERE {' AND '.join(clauses)}
            ORDER BY effective_date DESC, recorded_at DESC, id DESC
            LIMIT 1
            """,
            params,
        ).fetchone()
        if not row:
            return None

        rate_d = Decimal(row["rate"])
        bps = int(row["spread_bps"])
        eff_rate = rate_d * (ONE - Decimal(bps) / _TEN_THOUSAND)
        return {
            "base_currency": row["base_currency"],
            "quote_currency": row["quote_currency"],
            "effective_date": row["effective_date"],
            "rate": rate_d,
            "spread_bps": bps,
            "effective_rate_after_spread": eff_rate,
        }

    # -------------------- #30 查询汇率与折后提现牌价 --------------------

    def get_fx_quote(self, query: dict[str, str]) -> tuple[int, dict]:
        base = (query.get("base") or "").strip().upper()
        quote = (query.get("quote") or "").strip().upper()
        date_str = (query.get("date") or "").strip()
        if not base or not quote or not date_str:
            raise ValidationError("base, quote, and date query parameters are required")
        if not _DATE_RE.match(date_str[:10]):
            raise ValidationError(f"Invalid date: {date_str}")
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None

        with self.db.read_connection() as conn:
            res = self.resolve_fx_rate(
                conn,
                base_currency=base,
                quote_currency=quote,
                date_str=date_str[:10],
                as_of_ts=as_of_ts,
            )
            if res is None:
                raise NotFoundError(f"FX rate not found for {base}/{quote} on {date_str}")

            return 200, {
                "ok": True,
                "base_currency": res["base_currency"],
                "quote_currency": res["quote_currency"],
                "effective_date": res["effective_date"],
                "rate": fmt_rate(res["rate"], min_decimals=4),
                "spread_bps": res["spread_bps"],
                "effective_rate_after_spread": fmt_rate(res["effective_rate_after_spread"], min_decimals=4),
            }
