from __future__ import annotations

from datetime import datetime, timezone


class OrderConflict(ValueError):
    pass


def error(status: int, code: str) -> tuple[int, dict]:
    return status, {"ok": False, "error": code}


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
