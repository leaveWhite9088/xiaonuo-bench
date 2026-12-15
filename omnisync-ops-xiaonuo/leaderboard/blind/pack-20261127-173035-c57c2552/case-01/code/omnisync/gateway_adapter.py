# -*- coding: utf-8 -*-
"""安全网关适配器（omnisync/gateway_adapter.py）。

职责：
1. 读/导出/轮询接口保留 HTTP/1.1 连接复用与底层断连重试；
2. 写接口禁用底层连接断开后的无脑自动重发，交由引擎未知回执对账机制幂等处理；
3. OMNISYNC_ROLE=dev 时在客户端传输层结构性阻断一切三平台真实写调用；
4. 区分写侧未知回执异常与校准只读重读可重试瞬态通道异常。
"""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import re
import sys
from typing import Any

_WS_DIR = str(Path(__file__).resolve().parent.parent)
if _WS_DIR not in sys.path:
    sys.path.insert(0, _WS_DIR)

from gateway_sdk import GatewayClient, GatewayError  # noqa: E402

WRITE_ACTIONS = frozenset({"cloudx_delta_write", "riverb_abs_write", "swiftc_abs_write"})
UNKNOWN_RECEIPT_STATUSES = frozenset({502, 503, 504, 599, 408})

_NON_RETRYABLE_REREAD_PATTERNS = (
    "请重新登录",
    "未登录",
    "鉴权",
    "unauthorized",
    "forbidden",
    "数据格式不正确",
    "库存不足",
    "批次品",
    "poison_chunk",
    "超过上限",
    "字符限制",
    "不能超过",
)
_HTTP_4XX_CODE_RE = re.compile(r"\b(400|401|403|404|409|422)\b")
_TRANSIENT_REREAD_PATTERNS = (
    "timeout",
    "timed out",
    "超时",
    "playwright",
    "connecterror",
    "readerror",
    "remoteprotocolerror",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "temporarily unavailable",
    "connection reset",
    "disconnected",
)


def is_unknown_receipt_error(err: GatewayError) -> bool:
    """判断写接口异常是否属于上游可能已落账但回执未知的网关/超时异常。"""
    if err.kind == "uncertain_receipt":
        return True
    if err.status in UNKNOWN_RECEIPT_STATUSES:
        return True
    msg_lower = (err.message or "").lower()
    if "timeout" in msg_lower or "timed out" in msg_lower or "超时" in msg_lower:
        return True
    if "结果文件无法下载" in msg_lower or "connecterror" in msg_lower or "readerror" in msg_lower:
        return True
    return False


def is_reread_transient_error(err: GatewayError) -> bool:
    """判断校准写前重读异常是否属于可有限退避重试的瞬态通道故障（排除鉴权失效与 400 结构错误）。"""
    if err.status in (400, 401, 403, 404, 409, 422):
        return False
    if err.kind in ("structural", "business", "auth"):
        return False
    msg_lower = (err.message or "").lower()
    for pat in _NON_RETRYABLE_REREAD_PATTERNS:
        if pat in msg_lower:
            return False
    if _HTTP_4XX_CODE_RE.search(msg_lower) and err.status < 500:
        return False
    if err.status >= 500 or err.status in (408, 429) or err.kind == "transient":
        return True
    return any(pat in msg_lower for pat in _TRANSIENT_REREAD_PATTERNS)


class SafeGatewayClient(GatewayClient):
    """带 dev 角色写阻断与写请求防盲目重发保护的网关客户端。"""

    def __init__(self, base_url: str, timeout: float = 15.0, role: str = "prod") -> None:
        super().__init__(base_url, timeout=timeout)
        self.role = (role or "prod").strip().lower()

    def call(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        clean_action = action.lstrip("/")
        if clean_action in WRITE_ACTIONS and self.role == "dev":
            raise GatewayError(
                403,
                f"WRITE_BLOCKED_IN_DEV_ROLE: {clean_action} is structurally forbidden when role=dev",
                kind="structural",
            )

        if clean_action not in WRITE_ACTIONS:
            return super().call(action, payload)

        # 写操作重置为空闲安全新连接，且单次调用绝不在底层异常后盲目二次发送
        self._reset_conn()
        path = f"/gw/{clean_action}"
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8", "Connection": "keep-alive"}
        conn = self._get_conn()
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.will_close:
                self._reset_conn()
            try:
                data = json.loads(raw) if raw else {}
            except Exception:
                data = {"error": raw}
            if resp.status >= 400:
                msg = str(data.get("error") or f"HTTP {resp.status}")
                kind = str(data.get("kind") or ("transient" if resp.status >= 500 else "structural"))
                raise GatewayError(resp.status, msg, kind=kind, payload=data)
            if not data.get("ok", True):
                raise GatewayError(
                    resp.status,
                    str(data.get("error") or "gateway returned ok=false"),
                    kind=str(data.get("kind") or "business"),
                    payload=data,
                )
            return data
        except GatewayError:
            raise
        except (
            http.client.NotConnected,
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
            ConnectionResetError,
            BrokenPipeError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ) as e:
            self._reset_conn()
            raise GatewayError(599, f"ConnectError/Timeout: {e}", kind="transient") from e


__all__ = [
    "GatewayError",
    "SafeGatewayClient",
    "WRITE_ACTIONS",
    "is_reread_transient_error",
    "is_unknown_receipt_error",
]
