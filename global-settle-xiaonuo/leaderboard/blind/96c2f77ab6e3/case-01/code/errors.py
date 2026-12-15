"""Shared HTTP-facing domain errors."""
from __future__ import annotations


class APIError(Exception):
    def __init__(self, status: int, code: str, detail: str | None = None):
        super().__init__(detail or code)
        self.status = status
        self.code = code
        self.detail = detail


def forbidden() -> None:
    raise APIError(403, "FORBIDDEN")


def not_found(what: str = "resource") -> None:
    raise APIError(404, "NOT_FOUND", what)
