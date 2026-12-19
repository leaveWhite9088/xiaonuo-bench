# -*- coding: utf-8 -*-
"""OMNISYNC_ROLE=dev 结构性写阻断网关包装器（omnisync/dev_guard.py）。"""
from __future__ import annotations

from typing import Any

from gateway_sdk import GatewayClient, GatewayError

WRITE_ACTIONS: frozenset[str] = frozenset(
    {"cloudx_delta_write", "riverb_abs_write", "swiftc_abs_write"}
)


class DevReadOnlyGatewayClient(GatewayClient):
    """在 dev 角色下物理阻断一切三平台真实写调用（零网络写请求外发）。"""

    def __init__(self, base_url: str, timeout: float = 15.0) -> None:
        super().__init__(base_url, timeout=timeout)

    def call(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        norm = str(action or "").lstrip("/").strip().lower()
        if norm in WRITE_ACTIONS or norm.endswith("_write"):
            raise GatewayError(
                403,
                f"DEV_ROLE_WRITE_BLOCKED: refused write action '{norm}' in dev role",
                kind="structural",
            )
        return super().call(action, payload)
