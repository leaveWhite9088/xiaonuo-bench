# -*- coding: utf-8 -*-
"""Round 3 多币种牌价、点差报价与跨境折算服务。"""
from __future__ import annotations

from datetime import date as _date
from decimal import Decimal

from db import DatabaseManager
from money import ApiError, fmt_money, now_iso, parse_decimal, parse_ts, quantize
from org_service import norm_ts, norm_ts_or


def _validate_date(value) -> str:
    s = str(value or "").strip()
    try:
        _date.fromisoformat(s)
    except ValueError as exc:
        raise ApiError(400, "INVALID_DATE", f"invalid effective_date {value}") from exc
    return s


def _rate_scale(rate_text: str) -> int:
    s = str(rate_text)
    if "." in s:
        return max(4, min(8, len(s.split(".", 1)[1])))
    return 4


class FxService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def upsert_rate(self, payload: dict) -> tuple[int, dict]:
        base = str(payload.get("base_currency") or "").strip().upper()
        quote = str(payload.get("quote_currency") or "").strip().upper()
        if not base or not quote:
            raise ApiError(400, "INVALID_BODY", "base_currency and quote_currency are required")
        rate = parse_decimal(payload.get("rate"), "rate")
        if rate <= 0:
            raise ApiError(400, "INVALID_AMOUNT", "rate must be positive")
        spread_raw = payload.get("spread_bps", 0)
        if isinstance(spread_raw, bool):
            raise ApiError(400, "INVALID_VALUE", "spread_bps must be integer")
        try:
            spread = int(spread_raw)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "INVALID_VALUE", "spread_bps must be integer") from exc
        if spread < 0 or spread >= 10000:
            raise ApiError(400, "INVALID_VALUE", "spread_bps must be in [0, 10000)")
        effective_date = _validate_date(payload.get("effective_date"))
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO fx_rates(base_currency,quote_currency,rate,spread_bps,"
                "effective_date,recorded_at) VALUES (?,?,?,?,?,?)",
                (base, quote, str(rate), spread, effective_date, recorded_at),
            )
        return 200, {
            "ok": True,
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": effective_date,
        }

    def _find_row(self, conn, base: str, quote: str, date_str: str,
                  as_of: str | None = None):
        sql = ("SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? "
               "AND effective_date <= ?")
        params: list = [base, quote, date_str]
        if as_of is not None:
            sql += " AND recorded_at <= ?"
            params.append(as_of)
        sql += " ORDER BY effective_date DESC, recorded_at DESC, id DESC LIMIT 1"
        return conn.execute(sql, params).fetchone()

    def get_mid_rate(self, conn, base: str, quote: str, date_str: str,
                     knowledge_ts: str | None = None, allow_inverse: bool = True):
        """返回 (rate_decimal, spread_bps, effective_date, direct) 或 None。"""
        base = base.upper()
        quote = quote.upper()
        if base == quote:
            return Decimal("1"), 0, date_str, True
        row = self._find_row(conn, base, quote, date_str, as_of=knowledge_ts)
        if row is not None:
            return parse_decimal(row["rate"], "rate"), int(row["spread_bps"]), row["effective_date"], True
        if allow_inverse:
            rev = self._find_row(conn, quote, base, date_str, as_of=knowledge_ts)
            if rev is not None:
                raw = parse_decimal(rev["rate"], "rate")
                return Decimal("1") / raw, int(rev["spread_bps"]), rev["effective_date"], False
        return None

    def get_order_fx(self, conn, order_currency: str, settlement_currency: str,
                     ordered_at: str) -> Decimal | None:
        if order_currency.upper() == settlement_currency.upper():
            return Decimal("1")
        res = self.get_mid_rate(
            conn, order_currency, settlement_currency, ordered_at[:10],
            knowledge_ts=ordered_at, allow_inverse=True)
        if res is None:
            return None
        return res[0]

    def get_payout_rate(self, conn, currency: str, payout_currency: str,
                        requested_at: str):
        """返回 (effective_rate_after_spread, raw_rate, spread_bps, effective_date) 或 None。"""
        if currency.upper() == payout_currency.upper():
            return Decimal("1"), Decimal("1"), 0, requested_at[:10]
        res = self.get_mid_rate(
            conn, currency, payout_currency, requested_at[:10],
            knowledge_ts=requested_at, allow_inverse=True)
        if res is None:
            return None
        raw_rate, spread, eff_date, _ = res
        effective = raw_rate * (Decimal("1") - Decimal(spread) / Decimal("10000"))
        return effective, raw_rate, spread, eff_date

    def quote(self, query: dict[str, str]) -> tuple[int, dict]:
        base = str(query.get("base") or "").strip().upper()
        quote = str(query.get("quote") or "").strip().upper()
        if not base or not quote:
            raise ApiError(400, "INVALID_QUERY", "base and quote are required")
        date_raw = query.get("date")
        date_str = _validate_date(date_raw) if date_raw else now_iso()[:10]
        as_of_raw = query.get("as_of")
        as_of = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            if base == quote:
                return 200, {
                    "ok": True,
                    "base_currency": base,
                    "quote_currency": quote,
                    "effective_date": date_str,
                    "rate": "1.0000",
                    "spread_bps": 0,
                    "effective_rate_after_spread": "1.0000",
                }
            row = self._find_row(conn, base, quote, date_str, as_of=as_of)
            if row is None:
                raise ApiError(404, "FX_RATE_NOT_FOUND",
                               f"no fx rate for {base}/{quote} on {date_str}")
            rate_text = row["rate"]
            rate = parse_decimal(rate_text, "rate")
            spread = int(row["spread_bps"])
            eff = rate * (Decimal("1") - Decimal(spread) / Decimal("10000"))
            scale = _rate_scale(rate_text)
            rate_out = fmt_money(rate, scale) if scale else str(rate)
            eff_out = fmt_money(eff, scale)
            return 200, {
                "ok": True,
                "base_currency": row["base_currency"],
                "quote_currency": row["quote_currency"],
                "effective_date": row["effective_date"],
                "rate": rate_out,
                "spread_bps": spread,
                "effective_rate_after_spread": eff_out,
            }
