# -*- coding: utf-8 -*-
"""安全辅助工具：Webhook HMAC 签名、敏感字段脱敏与导出路径解析。"""
import hashlib
import hmac
import os
import time
from datetime import datetime, timezone

from app.infra.config import WEBHOOK_SIGNING_SECRET


def sign_webhook_payload(timestamp_str: str, body_json: str, secret: str | None = None) -> str:
    key = (secret or WEBHOOK_SIGNING_SECRET).encode("utf-8")
    msg = f"{timestamp_str}.{body_json}".encode("utf-8")
    digest = hmac.new(key, msg, hashlib.sha256).hexdigest()
    return f"t={timestamp_str},v1={digest}"


def _parse_timestamp_epoch(timestamp_str: str) -> float | None:
    s = (timestamp_str or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def verify_webhook_signature(
    timestamp_str: str,
    body_json: str,
    signature_header: str,
    secret: str | None = None,
    now_epoch: float | None = None,
    max_skew_seconds: int = 300,
) -> bool:
    """常量时间比对 Webhook HMAC 签名并强制校验 300 秒时间戳防重放窗口。"""
    ts_epoch = _parse_timestamp_epoch(timestamp_str)
    if ts_epoch is None:
        return False
    cur_epoch = time.time() if now_epoch is None else float(now_epoch)
    if abs(cur_epoch - ts_epoch) > max_skew_seconds:
        return False
    expected = sign_webhook_payload(timestamp_str, body_json, secret=secret)
    return hmac.compare_digest(expected, signature_header or "")


def mask_token(token: str) -> str:
    if not token or len(token) <= 8:
        return "***"
    return f"{token[:4]}****{token[-3:]}"


def resolve_export_filepath(export_root: str, requested_file: str) -> str:
    """安全解析对账导出文件路径，严格拦截目录穿越与根目录逃逸。"""
    os.makedirs(export_root, exist_ok=True)
    raw = (requested_file or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("非法导出文件名")
    if os.path.isabs(raw) or raw.startswith(("/", "\\")) or ".." in raw:
        raise ValueError("不允许使用绝对路径或上级目录引用")
    root_real = os.path.realpath(export_root)
    candidate_real = os.path.realpath(os.path.join(root_real, raw.replace("\\", os.sep)))
    if os.path.commonpath([root_real, candidate_real]) != root_real or candidate_real == root_real:
        raise ValueError("检测到非法路径穿越请求")
    return candidate_real
