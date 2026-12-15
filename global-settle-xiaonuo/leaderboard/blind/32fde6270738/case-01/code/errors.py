# -*- coding: utf-8 -*-
"""统一业务异常定义，支持携带 HTTP 状态码与结构化错误响应。"""
from __future__ import annotations

from typing import Any


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        error: str,
        detail: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail or error)
        self.status_code = status_code
        self.error = error
        self.detail = detail
        self.extra = extra or {}

    def to_response(self) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {"ok": False, "error": self.error}
        if self.detail:
            body["detail"] = self.detail
        body.update(self.extra)
        return self.status_code, body
