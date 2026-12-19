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
    import time

    # 时间戳偏差限制在 300 秒以内，防重放
    try:
        ts_epoch = float(timestamp_str)
    except (TypeError, ValueError):
        return False
    ref_now = time.time() if now_epoch is None else float(now_epoch)
    if abs(ref_now - ts_epoch) > 300:
        return False
    expected = sign_webhook_payload(timestamp_str, body_json, secret=secret)
    # 常量时间比对，避免旁路时序泄露签名
    return hmac.compare_digest(expected, signature_header or "")


def mask_token(token: str) -> str:
    if not token or len(token) <= 8:
        return "***"
    return f"{token[:4]}****{token[-3:]}"


def resolve_export_filepath(export_root: str, requested_file: str) -> str:
    """解析对账导出文件路径，并拦截任何跳出导出根目录的路径穿越请求。"""
    os.makedirs(export_root, exist_ok=True)
    root_abs = os.path.realpath(export_root)
    # 使用 realpath 归一化 `..`、`//`、符号链接等所有越权写法，而非简单字符串替换
    target_abs = os.path.realpath(os.path.join(root_abs, requested_file or ""))
    if target_abs != root_abs and not target_abs.startswith(root_abs + os.sep):
        raise PermissionError("非法的导出文件路径")
    return target_abs
