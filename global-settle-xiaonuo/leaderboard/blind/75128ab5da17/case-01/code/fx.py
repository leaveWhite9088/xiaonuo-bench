# -*- coding: utf-8 -*-
"""多币种官方牌价维护、换汇点差折算与报价查询。"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import sqlite3

from money import ONE, ZERO, ValidationError, fmt_rate, to_decimal
from time_utils import now_utc_iso, to_utc_key


@dataclass(frozen=True)
class FxQuote:
    base_currency: str
    quote_currency: str
    effective_date: str
    rate: Decimal
    spread_bps: int
    effective_rate_after_spread: Decimal


class FxService:
    def upsert_fx_rate(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        base = str(payload.get("base_currency") or "").strip().upper()
        quote = str(payload.get("quote_currency") or "").strip().upper()
        eff_date = str(payload.get("effective_date") or "").strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not base or not quote or len(eff_date) < 10:
            return 400, {"ok": False, "error": "INVALID_FX_RATE_PAYLOAD"}

        try:
            rate = to_decimal(payload.get("rate"), "rate")
            if rate <= ZERO:
                return 400, {"ok": False, "error": "INVALID_FX_RATE_VALUE"}
            spread_bps = int(payload.get("spread_bps", 0))
            if spread_bps < 0 or spread_bps >= 10000:
                return 400, {"ok": False, "error": "INVALID_SPREAD_BPS"}
            rec_utc = to_utc_key(recorded_at)
        except (ValidationError, TypeError, ValueError) as exc:
            return 400, {"ok": False, "error": "INVALID_FX_FIELD", "detail": str(exc)}

        eff_date_norm = eff_date[:10]
        conn.execute(
            """
            INSERT INTO fx_rates(
                base_currency, quote_currency, rate, spread_bps,
                effective_date, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (base, quote, str(rate), spread_bps, eff_date_norm, recorded_at, rec_utc),
        )
        return 200, {
            "ok": True,
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": eff_date_norm,
        }

    def resolve_quote(
        self,
        conn: sqlite3.Connection,
        base: str,
        quote: str,
        date_str: str,
        as_of_utc: str | None = None,
    ) -> FxQuote | None:
        base_u = base.strip().upper()
        quote_u = quote.strip().upper()
        d_norm = date_str.strip()[:10]
        if base_u == quote_u:
            return FxQuote(
                base_currency=base_u,
                quote_currency=quote_u,
                effective_date=d_norm,
                rate=ONE,
                spread_bps=0,
                effective_rate_after_spread=ONE,
            )

        clauses = ["base_currency = ?", "quote_currency = ?", "effective_date <= ?"]
        params: list[str] = [base_u, quote_u, d_norm]
        if as_of_utc is not None:
            clauses.append("recorded_at_utc <= ?")
            params.append(as_of_utc)

        row = conn.execute(
            f"""
            SELECT * FROM fx_rates
            WHERE {' AND '.join(clauses)}
            ORDER BY effective_date DESC, recorded_at_utc DESC, seq DESC
            LIMIT 1
            """,
            params,
        ).fetchone()
        if not row:
            return None

        rate = Decimal(row["rate"])
        bps = int(row["spread_bps"])
        eff_rate = rate * (ONE - Decimal(bps) / Decimal("10000"))
        return FxQuote(
            base_currency=row["base_currency"],
            quote_currency=row["quote_currency"],
            effective_date=row["effective_date"],
            rate=rate,
            spread_bps=bps,
            effective_rate_after_spread=eff_rate,
        )

    def get_fx_quote(self, conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict]:
        base = (query.get("base") or "").strip().upper()
        quote = (query.get("quote") or "").strip().upper()
        date_str = (query.get("date") or now_utc_iso()[:10]).strip()
        as_of = query.get("as_of")
        if not base or not quote:
            return 400, {"ok": False, "error": "MISSING_CURRENCY_PAIR"}

        as_of_utc: str | None = None
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        q = self.resolve_quote(conn, base, quote, date_str, as_of_utc)
        if not q:
            return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}

        return 200, {
            "ok": True,
            "base_currency": q.base_currency,
            "quote_currency": q.quote_currency,
            "effective_date": q.effective_date,
            "rate": fmt_rate(q.rate, 4),
            "spread_bps": q.spread_bps,
            "effective_rate_after_spread": fmt_rate(q.effective_rate_after_spread, 4),
        }
