# -*- coding: utf-8 -*-
"""安全辅助工具：Webhook HMAC 签名、敏感字段脱敏与导出路径解析。"""
from datetime import datetime, timezone
import hashlib
import hmac
import os
from pathlib import Path
import time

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
        iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso_s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def verify_webhook_signature(
    timestamp_str: str,
    body_json: str,
    signature_header: str,
    secret: str | None = None,
    now_epoch: float | None = None,
) -> bool:
    # 校验 300 秒防重放时间窗与常量时间签名比对
    ts_epoch = _parse_timestamp_epoch(timestamp_str)
    if ts_epoch is None:
        return False
    ref_now = float(now_epoch) if now_epoch is not None else time.time()
    if abs(ref_now - ts_epoch) > 300.0:
        return False
    expected = sign_webhook_payload(timestamp_str, body_json, secret=secret)
    return hmac.compare_digest(expected, signature_header or "")


def mask_token(token: str) -> str:
    if not token or len(token) <= 8:
        return "***"
    return f"{token[:4]}****{token[-3:]}"


def resolve_export_filepath(export_root: str, requested_file: str) -> str:
    """解析对账导出文件路径，严格限制在导出根目录之内。"""
    clean_req = (requested_file or "").strip()
    if not clean_req or "\x00" in clean_req:
        raise ValueError("非法的导出文件路径")
    if clean_req.startswith(("/", "\\")) or os.path.isabs(clean_req):
        raise PermissionError("禁止访问导出目录之外的路径")
    norm_slashes = clean_req.replace("\\", "/")
    if ".." in norm_slashes.split("/") or ".." in clean_req:
        raise PermissionError("禁止在导出路径中使用上级目录穿越符")
    os.makedirs(export_root, exist_ok=True)
    root_path = Path(export_root).resolve()
    req_path = Path(clean_req)
    if req_path.is_absolute() or req_path.drive or req_path.root:
        raise PermissionError("禁止访问导出目录之外的路径")
    target_path = (root_path / req_path).resolve()
    if target_path == root_path or not target_path.is_relative_to(root_path):
        raise PermissionError("禁止访问导出目录之外的路径")
    return str(target_path)
