from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


ZERO = Decimal("0")


class MoneyError(ValueError):
    pass


def decimal_value(value, field: str = "amount", *, allow_negative: bool = False) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise MoneyError(f"invalid {field}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise MoneyError(f"invalid {field}") from None
    if not result.is_finite() or (not allow_negative and result < 0):
        raise MoneyError(f"invalid {field}")
    return result


def quantum(decimals: int) -> Decimal:
    return Decimal("1").scaleb(-decimals)


def quantize(value: Decimal, decimals: int) -> Decimal:
    return value.quantize(quantum(decimals), rounding=ROUND_HALF_UP)


def money(value, decimals: int) -> str:
    return format(quantize(decimal_value(value, allow_negative=True), decimals), f".{decimals}f")


def rate(value) -> Decimal:
    return decimal_value(value, "rate")


def ratio(value: Decimal, whole: Decimal, part: Decimal, decimals: int) -> Decimal:
    if whole == 0:
        return ZERO
    return quantize(part * value / whole, decimals)
