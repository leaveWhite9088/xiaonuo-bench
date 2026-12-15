# -*- coding: utf-8 -*-
"""service / service_r2 共享的基础工具（避免循环导入）。"""
from __future__ import annotations

from datetime import datetime, timezone
from money import iso_z

PLATFORM_ENTITY = "PLATFORM"


class ApiError(Exception):
    """带 HTTP 状态码的业务异常。"""

    def __init__(self, status: int, error: str, **extra) -> None:
        super().__init__(error)
        self.status = status
        self.error = error
        self.extra = extra

    def to_response(self) -> dict:
        body = {"ok": False, "error": self.error}
        body.update(self.extra)
        return body


def now_iso() -> str:
    return iso_z(datetime.now(timezone.utc))


def json_dumps(obj) -> str:
    import json as _json
    return _json.dumps(obj, ensure_ascii=False)


def json_loads(s: str):
    import json as _json
    return _json.loads(s) if s else {}
