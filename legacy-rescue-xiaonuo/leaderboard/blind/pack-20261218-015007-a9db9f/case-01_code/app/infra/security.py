# -*- coding: utf-8 -*-
"""安全辅助工具：Webhook HMAC 签名、敏感字段脱敏与导出路径解析。"""
import hashlib
import hmac
import os

from app.infra.config import WEBHOOK_SIGNING_SECRET


def sign_webhook_payload(timestamp_str: str, body_json: str, secret: str | None = None) -> str:
    key = (secret or WEBHOOK_SIGNING_SECRET).encode("utf-8")
    msg = f"{timestamp_str}.{body_json}".encode("utf-8")
    digest = hmac.new(key, msg, hashlib.sha256).hexdigest()
    return f"t={timestamp_str},v1={digest}"


def verify_webhook_signature(
    timestamp_str: str,
    body_json: str,
    signature_header: str,
    secret: str | None = None,
    now_epoch: float | None = None,
) -> bool:
    # 校验回调请求时间戳防重放与签名摘要一致性
    if now_epoch is not None:
        try:
            ts_val = float(timestamp_str)
            if abs(float(now_epoch) - ts_val) > 300.0:
                return False
        except (TypeError, ValueError):
            return False
    expected = sign_webhook_payload(timestamp_str, body_json, secret=secret)
    return hmac.compare_digest(expected, str(signature_header or ""))


def mask_token(token: str) -> str:
    if not token or len(token) <= 8:
        return "***"
    return f"{token[:4]}****{token[-3:]}"


def resolve_export_filepath(export_root: str, requested_file: str) -> str:
    """解析对账导出文件路径，严格防止目录穿越。"""
    os.makedirs(export_root, exist_ok=True)
    if not requested_file or "\x00" in requested_file:
        raise ValueError("非法导出文件名")
    root = os.path.realpath(export_root)
    candidate = os.path.realpath(os.path.join(root, requested_file))
    if candidate != root and not candidate.startswith(root + os.sep):
        raise PermissionError("禁止目录穿越访问导出目录之外的文件")
    return candidate
