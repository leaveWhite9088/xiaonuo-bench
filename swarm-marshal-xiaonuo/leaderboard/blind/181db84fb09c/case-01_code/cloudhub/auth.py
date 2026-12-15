# -*- coding: utf-8 -*-
"""CloudHub gateway authentication helpers (`cloudhub/auth.py`).

Implements the frozen contract (§7):
- Admin channel: missing token -> 401 UNAUTHORIZED, wrong token -> 403 ADMIN_FORBIDDEN.
- Tenant HMAC signature: X-Tenant-Id / X-Timestamp / X-Signature, 300s window,
  optional X-Now-Epoch reference clock, pure_path (query excluded), constant-time compare.
"""
from __future__ import annotations

import hashlib
import hmac
import time

from .billing import ServiceError
from .db import get_conn

# Frozen clock tolerance (contract §7). config_legacy must NOT be imported.
SIGNATURE_WINDOW_SEC = 300


def check_admin(headers, expected_token: str) -> None:
    tok = headers.get("X-Admin-Token")
    if not tok:
        raise ServiceError(401, "UNAUTHORIZED", "Missing X-Admin-Token")
    if not hmac.compare_digest(str(tok), str(expected_token)):
        raise ServiceError(403, "ADMIN_FORBIDDEN", "Invalid admin token")


def check_tenant_signature(
    db_path: str,
    headers,
    method: str,
    raw_path: str,
    body_bytes: bytes,
    expected_path_tenant: str | None = None,
) -> str:
    """Validate a tenant HMAC request and return the authenticated tenant id."""
    tid = headers.get("X-Tenant-Id")
    ts_str = headers.get("X-Timestamp")
    sig = headers.get("X-Signature")
    if not tid or not ts_str or not sig:
        raise ServiceError(401, "UNAUTHORIZED", "Missing tenant auth headers")

    try:
        ts_val = int(ts_str)
    except (TypeError, ValueError):
        raise ServiceError(401, "UNAUTHORIZED", "Invalid X-Timestamp")

    # Reference clock: prefer X-Now-Epoch when present, else system time.
    now_hdr = headers.get("X-Now-Epoch")
    if now_hdr is not None:
        try:
            now_ref = int(now_hdr)
        except (TypeError, ValueError):
            now_ref = int(time.time())
    else:
        now_ref = int(time.time())

    if abs(now_ref - ts_val) > SIGNATURE_WINDOW_SEC:
        raise ServiceError(401, "SIGNATURE_EXPIRED", "Signature timestamp expired")

    conn = get_conn(db_path)
    try:
        row = conn.execute(
            "SELECT api_secret FROM tenants WHERE tenant_id = ?", (tid,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise ServiceError(401, "UNKNOWN_TENANT", "Unknown tenant")

    # Canonical string signs the pure path (query string excluded).
    pure_path = raw_path.split("?", 1)[0]
    body_sha = hashlib.sha256(body_bytes).hexdigest()
    canonical = f"{method.upper()}\n{pure_path}\n{ts_str}\n{body_sha}".encode("utf-8")
    expected_sig = hmac.new(
        str(row["api_secret"]).encode("utf-8"), canonical, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(str(sig), expected_sig):
        raise ServiceError(401, "INVALID_SIGNATURE", "HMAC mismatch")

    if expected_path_tenant is not None and expected_path_tenant != tid:
        raise ServiceError(403, "TENANT_FORBIDDEN", "Cross-tenant access denied")

    return tid
