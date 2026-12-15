# -*- coding: utf-8 -*-
"""多币种官方牌价与换汇点差。"""
from __future__ import annotations

from common import ApiError, now_iso, try_parse_time
from db import DatabaseManager
from money import AmountError, ZERO, dec, fmt, quant


class FXService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def upsert(self, payload: dict) -> tuple[int, dict]:
        base = str(payload.get("base_currency") or "").strip().upper()
        quote = str(payload.get("quote_currency") or "").strip().upper()
        effective_date = str(payload.get("effective_date") or "").strip()
        if not base or not quote or not effective_date:
            raise ApiError(400, "INVALID_ARGUMENT", "base/quote/effective_date 必填")
        if base == quote:
            raise ApiError(400, "INVALID_ARGUMENT", "同币种无需配置汇率")
        try:
            rate = dec(payload.get("rate"), "rate")
        except AmountError as e:
            raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
        if rate <= 0:
            raise ApiError(400, "INVALID_AMOUNT", "rate 必须为正")
        try:
            spread = int(payload.get("spread_bps", 0) or 0)
        except (TypeError, ValueError):
            raise ApiError(400, "INVALID_ARGUMENT", "spread_bps 必须是整数") from None
        if spread < 0 or spread >= 10000:
            raise ApiError(400, "INVALID_ARGUMENT", "spread_bps 超出范围")
        with self.db.transaction() as conn:
            seq = conn.execute("SELECT COALESCE(MAX(rowid), 0) + 1 AS n FROM fx_rates").fetchone()["n"]
            conn.execute(
                "INSERT INTO fx_rates(base_currency, quote_currency, effective_date, rate, spread_bps, "
                "recorded_at, created_seq) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(base_currency, quote_currency, effective_date) DO UPDATE SET "
                "rate=excluded.rate, spread_bps=excluded.spread_bps, recorded_at=excluded.recorded_at",
                (base, quote, effective_date, str(rate), spread, payload.get("recorded_at"), int(seq)),
            )
        return 200, {"ok": True, "base_currency": base, "quote_currency": quote,
                     "effective_date": effective_date}

    def quote(self, query: dict[str, str]) -> tuple[int, dict]:
        base = str(query.get("base") or "").strip().upper()
        quote_ccy = str(query.get("quote") or "").strip().upper()
        date = str(query.get("date") or "").strip()
        as_of = query.get("as_of")
        if not base or not quote_ccy or not date:
            raise ApiError(400, "INVALID_ARGUMENT", "base/quote/date 必填")
        with self.db.transaction(immediate=False) as conn:
            row = self.get_rate_conn(conn, base, quote_ccy, date, as_of=as_of)
            if row is None:
                raise ApiError(404, "FX_RATE_NOT_FOUND", f"{base}/{quote_ccy} 在 {date} 无可用牌价")
            rate = dec(row["rate"])
            spread = int(row["spread_bps"] or 0)
            effective = rate * (dec("1") - dec(spread) / dec("10000"))
            return 200, {
                "ok": True,
                "base_currency": row["base_currency"],
                "quote_currency": row["quote_currency"],
                "effective_date": row["effective_date"],
                "rate": fmt(rate, 4),
                "spread_bps": spread,
                "effective_rate_after_spread": fmt(effective, 4),
            }

    def get_rate_conn(self, conn, base: str, quote: str, date: str, as_of: str | None = None) -> dict | None:
        base = base.upper()
        quote = quote.upper()
        if base == quote:
            return {"base_currency": base, "quote_currency": quote, "effective_date": date,
                    "rate": "1", "spread_bps": 0, "inverse": False}
        sql = ("SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? "
               "AND effective_date <= ?")
        params = [base, quote, date]
        if as_of:
            sql += " AND (recorded_at IS NULL OR recorded_at <= ?)"
            params.append(as_of)
        sql += " ORDER BY effective_date DESC, created_seq DESC LIMIT 1"
        row = conn.execute(sql, params).fetchone()
        if row is not None:
            out = dict(row)
            out["inverse"] = False
            return out
        # 反向牌价兜底
        sql2 = ("SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? "
                "AND effective_date <= ?")
        params2 = [quote, base, date]
        if as_of:
            sql2 += " AND (recorded_at IS NULL OR recorded_at <= ?)"
            params2.append(as_of)
        sql2 += " ORDER BY effective_date DESC, created_seq DESC LIMIT 1"
        inv = conn.execute(sql2, params2).fetchone()
        if inv is not None:
            rate = dec("1") / dec(inv["rate"])
            return {"base_currency": base, "quote_currency": quote,
                    "effective_date": inv["effective_date"], "rate": str(rate),
                    "spread_bps": int(inv["spread_bps"] or 0), "inverse": True}
        return None

    def rate_for_order(self, conn, base: str, quote: str, date: str, as_of: str | None = None):
        row = self.get_rate_conn(conn, base, quote, date, as_of=as_of)
        if row is None:
            return None
        return dec(row["rate"])

    def currency_decimals(self, conn, currency: str) -> int:
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency=? "
            "ORDER BY effective_from DESC, published_at DESC LIMIT 1", (currency,)
        ).fetchone()
        return int(row["currency_decimals"]) if row else 2


def apply_spread(rate, spread_bps: int):
    return dec(rate) * (dec("1") - dec(spread_bps) / dec("10000"))
