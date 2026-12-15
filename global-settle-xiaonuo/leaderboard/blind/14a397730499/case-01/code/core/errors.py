# -*- coding: utf-8 -*-
"""统一业务异常：服务层与领域层只抛 ApiError，HTTP 层集中映射为状态码与 JSON 错误体。"""
from __future__ import annotations


class ApiError(Exception):
    """携带 HTTP 状态码与机器可读错误码的业务异常。"""

    def __init__(self, status: int, code: str, detail: str | None = None) -> None:
        super().__init__(code if not detail else f"{code}: {detail}")
        self.status = status
        self.code = code
        self.detail = detail

    def to_body(self) -> dict:
        body = {"ok": False, "error": self.code}
        if self.detail:
            body["detail"] = self.detail
        return body


def bad_request(code: str = "INVALID_REQUEST", detail: str | None = None) -> ApiError:
    return ApiError(400, code, detail)


def forbidden(detail: str | None = None) -> ApiError:
    return ApiError(403, "FORBIDDEN", detail)


def not_found(code: str = "NOT_FOUND", detail: str | None = None) -> ApiError:
    return ApiError(404, code, detail)


def conflict(code: str = "CONFLICT", detail: str | None = None) -> ApiError:
    return ApiError(409, code, detail)
