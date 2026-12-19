# -*- coding: utf-8 -*-
"""安全辅助工具：Webhook HMAC 签名、敏感字段脱敏与导出路径解析。"""
import hashlib
import hmac
import os
from pathlib import Path
import time

from app.infra.config import WEBHOOK_SIGNING_SECRET

MAX_WEBHOOK_CLOCK_SKEW_SECONDS = 300.0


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
    """常量时间校验 Webhook HMAC 签名并限制时间戳偏差不超过 300 秒。"""
    ts_clean = str(timestamp_str or "").strip()
    if not ts_clean or not signature_header:
        return False
    try:
        ts_val = float(ts_clean)
    except ValueError:
        return False
    now_val = time.time() if now_epoch is None else float(now_epoch)
    if abs(now_val - ts_val) > MAX_WEBHOOK_CLOCK_SKEW_SECONDS:
        return False
    expected = sign_webhook_payload(ts_clean, body_json, secret=secret)
    return hmac.compare_digest(expected, str(signature_header).strip())


def mask_token(token: str) -> str:
    if not token or len(token) <= 8:
        return "***"
    return f"{token[:4]}****{token[-3:]}"


def resolve_export_filepath(export_root: str, requested_file: str) -> str:
    """安全解析对账导出文件路径，允许子目录归档文件并严防路径穿越。"""
    if not requested_file or "\x00" in requested_file:
        raise ValueError("非法的导出文件路径")
    raw = str(requested_file).strip()
    if not raw or raw.startswith(("/", "\\")) or os.path.isabs(raw):
        raise ValueError("不允许使用绝对导出路径")
    normalized = raw.replace("\\", "/")
    parts = normalized.split("/")
    if any(p == ".." for p in parts):
        raise ValueError("检测到非法路径穿越字符")
    root_path = Path(export_root).resolve()
    os.makedirs(root_path, exist_ok=True)
    target = (root_path / normalized).resolve()
    try:
        target.relative_to(root_path)
    except ValueError:
        raise ValueError("导出路径越界")
    return str(target)
