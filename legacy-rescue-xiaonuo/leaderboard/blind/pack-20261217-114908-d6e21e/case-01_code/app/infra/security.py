# -*- coding: utf-8 -*-
"""安全辅助工具：Webhook HMAC 签名、敏感字段脱敏与导出路径解析。"""
from datetime import datetime, timezone
import hashlib
import hmac
import os
import time

from app.infra.config import WEBHOOK_SIGNING_SECRET

WEBHOOK_MAX_SKEW_SECONDS = 300


def _parse_timestamp_epoch(timestamp_str: str) -> float | None:
    clean = (timestamp_str or "").strip()
    if not clean:
        return None
    try:
        return float(clean)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(clean.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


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
    """校验回调签名时间窗口（<= 300 秒防重放）及常量时间 HMAC 摘要一致性。"""
    ts_epoch = _parse_timestamp_epoch(timestamp_str)
    if ts_epoch is None:
        return False
    ref_now = time.time() if now_epoch is None else float(now_epoch)
    if abs(ref_now - ts_epoch) > WEBHOOK_MAX_SKEW_SECONDS:
        return False
    expected = sign_webhook_payload(timestamp_str, body_json, secret=secret)
    return hmac.compare_digest(expected, (signature_header or "").strip())


def mask_token(token: str) -> str:
    if not token or len(token) <= 8:
        return "***"
    return f"{token[:4]}****{token[-3:]}"


def resolve_export_filepath(export_root: str, requested_file: str) -> str:
    """安全解析对账导出文件路径（允许合法相对子目录，严格阻断目录穿越、绝对路径与空字节注入）。"""
    os.makedirs(export_root, exist_ok=True)
    raw = (requested_file or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("非法导出文件路径")
    normalized_sep = raw.replace("\\", "/")
    if os.path.isabs(raw) or normalized_sep.startswith("/") or ":" in raw or ".." in normalized_sep:
        raise PermissionError("禁止目录穿越或访问导出目录之外的路径")

    real_root = os.path.realpath(export_root)
    candidate = os.path.realpath(os.path.join(real_root, raw))
    try:
        common = os.path.commonpath([real_root, candidate])
    except ValueError:
        raise PermissionError("非法路径穿越")
    if common != real_root or candidate == real_root:
        raise PermissionError("禁止目录穿越访问导出根目录之外的文件")
    return candidate
