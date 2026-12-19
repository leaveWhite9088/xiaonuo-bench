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
    """校验回调签名摘要（常量时间）及 300 秒时间戳防重放窗口。"""
    import time
    from datetime import datetime, timezone

    raw_ts = (timestamp_str or "").strip()
    if not raw_ts or not signature_header:
        return False
    try:
        if raw_ts.isdigit() or (raw_ts.startswith("-") and raw_ts[1:].isdigit()):
            ts_val = float(raw_ts)
        else:
            ts_val = datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        return False

    now_val = float(now_epoch) if now_epoch is not None else time.time()
    if abs(now_val - ts_val) > 300.0:
        return False

    expected = sign_webhook_payload(raw_ts, body_json, secret=secret)
    return hmac.compare_digest(expected, signature_header)


def mask_token(token: str) -> str:
    if not token or len(token) <= 8:
        return "***"
    return f"{token[:4]}****{token[-3:]}"


def resolve_export_filepath(export_root: str, requested_file: str) -> str:
    """解析对账导出文件路径，严格限定在 export_root 目录以内（允许子目录归档）。"""
    from pathlib import Path

    os.makedirs(export_root, exist_ok=True)
    raw = (requested_file or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError("非法文件路径")
    root_path = Path(export_root).resolve()
    normalized_rel = raw.replace("\\", "/")
    if normalized_rel.startswith("/") or (len(normalized_rel) >= 2 and normalized_rel[1] == ":"):
        raise ValueError("不允许使用绝对路径")
    candidate = (root_path / normalized_rel).resolve()
    try:
        candidate.relative_to(root_path)
    except ValueError:
        raise PermissionError("路径越界，禁止访问导出根目录以外的文件")
    if candidate == root_path:
        raise ValueError("非法文件路径")
    return str(candidate)
