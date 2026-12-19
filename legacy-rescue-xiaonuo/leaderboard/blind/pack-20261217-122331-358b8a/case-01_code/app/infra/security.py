# -*- coding: utf-8 -*-
"""安全辅助工具：Webhook HMAC 签名、敏感字段脱敏与导出路径解析。"""
from datetime import datetime, timezone
import hashlib
import hmac
import os
import time

from app.infra.config import WEBHOOK_SIGNING_SECRET

WEBHOOK_MAX_SKEW_SECONDS = 300


def _parse_webhook_timestamp(timestamp_str: str) -> float | None:
    raw = (timestamp_str or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(norm)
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
    ts_val = _parse_webhook_timestamp(timestamp_str)
    if ts_val is None:
        return False
    ref_epoch = float(now_epoch) if now_epoch is not None else time.time()
    if abs(ref_epoch - ts_val) > WEBHOOK_MAX_SKEW_SECONDS:
        return False
    expected = sign_webhook_payload(timestamp_str, body_json, secret=secret)
    return hmac.compare_digest(expected, signature_header or "")


def mask_token(token: str) -> str:
    if not token or len(token) <= 8:
        return "***"
    return f"{token[:4]}****{token[-3:]}"


def resolve_export_filepath(export_root: str, requested_file: str) -> str:
    """安全解析对账导出文件路径，阻止任何跳出 export_root 的路径穿越与绝对路径。"""
    if not requested_file or "\x00" in requested_file:
        raise ValueError("非法导出文件路径")
    os.makedirs(export_root, exist_ok=True)
    root_real = os.path.realpath(export_root)
    rel = requested_file.replace("\\", "/").strip()
    if os.path.isabs(rel) or rel.startswith("/") or (len(rel) >= 2 and rel[1] == ":"):
        raise PermissionError("禁止访问导出目录以外的路径")
    target_real = os.path.realpath(os.path.join(root_real, rel))
    try:
        common = os.path.commonpath([root_real, target_real])
    except ValueError as exc:
        raise PermissionError("禁止访问导出目录以外的路径") from exc
    if common != root_real or target_real == root_real:
        raise PermissionError("禁止访问导出目录以外的路径")
    return target_real
