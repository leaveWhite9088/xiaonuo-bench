"""Decimal money primitives shared by all settlement rounds."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP, localcontext

ZERO = Decimal("0")
ONE = Decimal("1")


class MoneyError(ValueError):
    pass


def dec(value, *, field: str = "amount") -> Decimal:
    if isinstance(value, bool) or value is None:
        raise MoneyError(f"{field} must be a decimal string")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise MoneyError(f"{field} must be a decimal string") from exc
    if not result.is_finite():
        raise MoneyError(f"{field} must be finite")
    return result


def qmoney(value: Decimal, decimals: int) -> Decimal:
    quantum = ONE.scaleb(-decimals)
    return value.quantize(quantum, rounding=ROUND_HALF_UP)


def money(value: Decimal, decimals: int) -> str:
    rounded = qmoney(value, decimals)
    if rounded == ZERO:
        rounded = ZERO
    return format(rounded, f".{decimals}f")


def allocate(total: Decimal, weights: list[Decimal], decimals: int) -> list[Decimal]:
    """Largest-remainder allocation; returned minor units sum exactly to total."""
    if not weights:
        if total != ZERO:
            raise MoneyError("cannot allocate a non-zero amount without weights")
        return []
    if any(w < ZERO for w in weights):
        raise MoneyError("allocation weights cannot be negative")
    weight_sum = sum(weights, ZERO)
    units = int((qmoney(total, decimals) * (ONE.scaleb(decimals))))
    if weight_sum == ZERO:
        return [qmoney(total / Decimal(len(weights)), decimals) for _ in weights]
    with localcontext() as ctx:
        ctx.prec = 50
        exact = [Decimal(units) * w / weight_sum for w in weights]
    floors = [int(x.to_integral_value(rounding=ROUND_DOWN)) for x in exact]
    remainder = units - sum(floors)
    order = sorted(range(len(weights)), key=lambda i: (-(exact[i] - floors[i]), i))
    for i in order[:remainder]:
        floors[i] += 1
    return [Decimal(v).scaleb(-decimals) for v in floors]


def pct(amount: Decimal, rate: Decimal, decimals: int) -> Decimal:
    return qmoney(amount * rate, decimals)


def iso_key(value: str | None) -> str:
    """Normalize ISO timestamps for lexical comparisons without changing output."""
    if not value:
        return ""
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return text


def add_days(value: str, days: int) -> str:
    from datetime import datetime, timedelta, timezone
    text = value.replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt + timedelta(days=days)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
