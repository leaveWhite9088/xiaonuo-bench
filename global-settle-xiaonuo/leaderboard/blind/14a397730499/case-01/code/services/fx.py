# -*- coding: utf-8 -*-
"""汇率服务（#29、#30，以及跨境下单 / 跨币种提现的内部取价）。

取价口径：不晚于指定日期（`ordered_at[:10]` / `requested_at[:10]` / `date`）最新生效、且在 as_of 时点已记录的牌价。
- 中间牌价 `rate`：跨境订单结算锁定折算用（不扣点差）；
- 折后牌价 `rate × (1 − spread_bps / 10000)`：跨币种提现打款用；
- 同币种视为 1；只配置了反向币种对时取其倒数（仅用于内部取价，报价查询仍只认精确币种对）。
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from core import money as m
from core import timeutil as tu
from core.errors import bad_request, conflict, not_found
from core.hashing import content_hash
from db import fault_checkpoint
from domain.fx import effective_rate, is_date, parse_fx_rate

_SELECT = "SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=? AND effective_date<=?"
_INVERSE_UNIT = Decimal("0.0000000001")     # 反向币种对取倒数时的折算率精度（10 位小数）


def _inverse(rate: Decimal) -> Decimal:
    return (m.ONE / rate).quantize(_INVERSE_UNIT, rounding=ROUND_HALF_UP)


class FxService:
    # -------------------- #29 维护汇率牌价与换汇点差 --------------------
    def upsert(self, conn, payload: dict) -> dict:
        fx = parse_fx_rate(payload)
        chash = content_hash(payload, exclude=("recorded_at",))
        existing = conn.execute(
            "SELECT content_hash FROM fx_rates WHERE base_currency=? AND quote_currency=? AND effective_date=?"
            " AND recorded_at=?",
            (fx.base_currency, fx.quote_currency, fx.effective_date, tu.key(fx.recorded_at)),
        ).fetchone()
        body = {"ok": True, "base_currency": fx.base_currency, "quote_currency": fx.quote_currency,
                "effective_date": fx.effective_date}
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("FX_RATE_CONFLICT", f"{fx.base_currency}/{fx.quote_currency} 在 {fx.effective_date} 已存在内容不同的牌价")
            return {**body, "duplicate": True}
        conn.execute(
            "INSERT INTO fx_rates(base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at,"
            " content_hash) VALUES (?,?,?,?,?,?,?)",
            (fx.base_currency, fx.quote_currency, str(fx.rate), fx.spread_bps, fx.effective_date,
             tu.key(fx.recorded_at), chash),
        )
        fault_checkpoint("FX_RATE_UPSERTED")
        return {**body, "duplicate": False}

    # -------------------- 内部取价 --------------------
    def _pick(self, conn, base: str, quote: str, on_date: str, as_of=None):
        """不晚于 on_date 最新生效、且 as_of 时点已记录的牌价行。"""
        sql = _SELECT
        args: list[str] = [base, quote, on_date]
        if as_of is not None:
            sql += " AND recorded_at<=?"
            args.append(tu.key(as_of))
        return conn.execute(sql + " ORDER BY effective_date DESC, recorded_at DESC, seq DESC LIMIT 1", args).fetchone()

    def mid_rate(self, conn, base: str, quote: str, on_date: str, as_of=None) -> Decimal | None:
        """中间牌价（1 单位 base 兑多少 quote）；同币种为 1；只有反向币种对时取倒数；没有可用牌价为 None。"""
        if base == quote:
            return m.ONE
        row = self._pick(conn, base, quote, on_date, as_of)
        if row is not None:
            return Decimal(row["rate"])
        reverse = self._pick(conn, quote, base, on_date, as_of)
        return None if reverse is None else _inverse(Decimal(reverse["rate"]))

    def payout_rate(self, conn, base: str, quote: str, on_date: str, as_of=None) -> Decimal | None:
        """扣点差后的打款牌价；同币种为 1（不扣点差）。"""
        if base == quote:
            return m.ONE
        row = self._pick(conn, base, quote, on_date, as_of)
        if row is not None:
            return effective_rate(Decimal(row["rate"]), row["spread_bps"])
        reverse = self._pick(conn, quote, base, on_date, as_of)
        if reverse is None:
            return None
        return _inverse(effective_rate(Decimal(reverse["rate"]), reverse["spread_bps"]))

    # -------------------- #30 查询汇率与折后提现牌价 --------------------
    def quote(self, conn, base: str | None, quote: str | None, on_date: str | None, as_of=None) -> dict:
        base = (base or "").strip().upper()
        quote = (quote or "").strip().upper()
        if not base or not quote:
            raise bad_request("INVALID_REQUEST", "base 与 quote 必填")
        if on_date is None or not is_date(on_date):
            raise bad_request("INVALID_REQUEST", "date 必填且必须是 YYYY-MM-DD")
        if base == quote:
            return self._body(base, quote, on_date, m.ONE, 0)
        row = self._pick(conn, base, quote, on_date, as_of)
        if row is None:
            raise not_found("FX_RATE_NOT_FOUND", f"{base}/{quote} 在 {on_date} 没有可用牌价")
        return self._body(base, quote, row["effective_date"], Decimal(row["rate"]), row["spread_bps"])

    @staticmethod
    def _body(base: str, quote: str, effective_date: str, rate: Decimal, spread_bps: int) -> dict:
        return {
            "ok": True, "base_currency": base, "quote_currency": quote, "effective_date": effective_date,
            "rate": m.fmt_rate(rate), "spread_bps": spread_bps,
            "effective_rate_after_spread": m.fmt_rate(effective_rate(rate, spread_bps)),
        }
