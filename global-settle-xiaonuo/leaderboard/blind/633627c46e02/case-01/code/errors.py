# -*- coding: utf-8 -*-
"""业务层统一异常：携带 HTTP 状态码与机器可读错误码。"""
from __future__ import annotations


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str | None = None) -> None:
        super().__init__(detail or code)
        self.status = status
        self.code = code
        self.detail = detail

    def to_body(self) -> dict:
        body = {"ok": False, "error": self.code}
        if self.detail:
            body["detail"] = self.detail
        return body


def bad_request(code: str, detail: str | None = None) -> ApiError:
    return ApiError(400, code, detail)


def forbidden() -> ApiError:
    return ApiError(403, "FORBIDDEN")


def not_found(code: str = "NOT_FOUND", detail: str | None = None) -> ApiError:
    return ApiError(404, code, detail)


def conflict(code: str, detail: str | None = None) -> ApiError:
    return ApiError(409, code, detail)
