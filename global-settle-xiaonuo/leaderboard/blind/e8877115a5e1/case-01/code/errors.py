# -*- coding: utf-8 -*-
"""统一的业务异常：服务层抛 ApiError，HTTP 层直接映射为状态码与 JSON。"""
from __future__ import annotations


class ApiError(Exception):
    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(f"{status} {error}" + (f": {detail}" if detail else ""))
        self.status = status
        self.error = error
        self.detail = detail

    def to_dict(self) -> dict:
        body = {"ok": False, "error": self.error}
        if self.detail:
            body["detail"] = self.detail
        return body


def bad_request(detail: str | None = None, error: str = "INVALID_PAYLOAD") -> ApiError:
    return ApiError(400, error, detail)


def invalid_amount(detail: str | None = None) -> ApiError:
    return ApiError(400, "INVALID_AMOUNT", detail)


def forbidden(detail: str | None = None) -> ApiError:
    return ApiError(403, "FORBIDDEN", detail)


def not_found(detail: str | None = None, error: str = "NOT_FOUND") -> ApiError:
    return ApiError(404, error, detail)


def conflict(detail: str | None = None, error: str = "CONFLICT") -> ApiError:
    return ApiError(409, error, detail)
