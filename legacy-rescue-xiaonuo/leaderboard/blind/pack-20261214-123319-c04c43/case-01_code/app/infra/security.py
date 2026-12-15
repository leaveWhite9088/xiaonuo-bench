# -*- coding: utf-8 -*-
"""安全辅助工具：Webhook HMAC 签名、敏感字段脱敏与导出路径解析。"""
import hashlib
import hmac
import os
import time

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
    # 限制时间戳偏差在 300 秒以内，防止重放攻击（兼容 epoch 与 ISO8601 时间戳）
    raw_ts = str(timestamp_str or "").strip()
    try:
        ts_val = float(raw_ts)
    except (TypeError, ValueError):
        try:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts_val = dt.timestamp()
        except Exception:
            return False
    now_val = time.time() if now_epoch is None else float(now_epoch)
    if abs(now_val - ts_val) > 300:
        return False
    expected = sign_webhook_payload(str(timestamp_str), body_json, secret=secret)
    return hmac.compare_digest(expected, signature_header or "")


def mask_token(token: str) -> str:
    if not token or len(token) <= 8:
        return "***"
    return f"{token[:4]}****{token[-3:]}"


def resolve_export_filepath(export_root: str, requested_file: str) -> str:
    """解析对账导出文件路径，严格限制在 export_root 目录内。"""
    os.makedirs(export_root, exist_ok=True)
    raw = (requested_file or "").strip()
    if not raw or os.path.isabs(raw) or raw.startswith(("/", "\\")):
        raise PermissionError("非法导出文件路径")
    root_abs = os.path.realpath(export_root)
    target_abs = os.path.realpath(os.path.join(root_abs, raw))
    try:
        common = os.path.commonpath([root_abs, target_abs])
    except ValueError:
        raise PermissionError("非法导出文件路径")
    if common != root_abs or target_abs == root_abs:
        raise PermissionError("禁止访问导出目录之外的路径")
    return target_abs
