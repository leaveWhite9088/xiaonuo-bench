# -*- coding: utf-8 -*-
"""CloudHub gateway authentication helpers (`cloudhub/auth.py`).

Security hardening (task #T3):
- No ``config_legacy`` dependency; the signature freshness window is fixed at
  ``300`` seconds and can never be overridden by legacy config.
- ``check_admin`` uses ``hmac.compare_digest`` for constant-time comparison.
- ``parse_now_epoch_header`` strictly validates the optional ``X-Now-Epoch``
  test-clock header (pure non-negative integer text only).
- ``check_tenant_signature`` honours ``X-Now-Epoch`` as the reference clock,
  signs over the *pure* path (query string stripped) and compares signatures
  in constant time.
"""
from __future__ import annotations

import hashlib
import hmac
import time

from .billing import ServiceError
from .db import get_conn

# Fixed signature freshness window (seconds). Never sourced from legacy config.
SIGNATURE_WINDOW_SEC = 300


def _is_ascii_digits(value: str) -> bool:
    """Return ``True`` only for a non-empty ASCII decimal-digit string."""
    return bool(value) and all("0" <= ch <= "9" for ch in value)


def check_admin(headers, expected_token: str) -> None:
    """Validate the admin token.

    Missing/empty ``X-Admin-Token`` -> ``401 UNAUTHORIZED``.
    Mismatch -> ``403 ADMIN_FORBIDDEN`` (constant-time compare).
    """
    tok = headers.get("X-Admin-Token")
    if not tok:
        raise ServiceError(401, "UNAUTHORIZED", "Missing X-Admin-Token")
    if not hmac.compare_digest(tok.encode("utf-8"), str(expected_token).encode("utf-8")):
        raise ServiceError(403, "ADMIN_FORBIDDEN", "Invalid admin token")


def parse_now_epoch_header(headers) -> int | None:
    """Strictly parse the optional ``X-Now-Epoch`` header.

    Returns ``None`` when absent. When present it must be pure non-negative
    integer text (no float, spaces, sign or non-digit characters); otherwise a
    ``400 INVALID_ARGUMENT`` is raised.
    """
    raw = headers.get("X-Now-Epoch")
    if raw is None:
        return None
    if not _is_ascii_digits(raw):
        raise ServiceError(400, "INVALID_ARGUMENT", "Invalid X-Now-Epoch header")
    return int(raw)


def check_tenant_signature(
    db_path: str,
    headers,
    method: str,
    raw_path: str,
    body_bytes: bytes,
    expected_path_tenant: str | None = None,
) -> str:
    """Validate a tenant HMAC signature and return the tenant id.

    Ordering follows the global contract exactly:
    1. Validate ``X-Now-Epoch`` (malformed -> ``400 INVALID_ARGUMENT``).
    2. Require ``X-Tenant-Id`` / ``X-Timestamp`` / ``X-Signature`` (missing ->
       ``401 UNAUTHORIZED``); ``X-Timestamp`` must be a strict integer else
       ``401 UNAUTHORIZED``.
    3. Freshness check against the reference clock -> ``401 SIGNATURE_EXPIRED``.
    4. Look up the tenant secret -> ``401 UNKNOWN_TENANT``.
    5. Signature over the pure path (query stripped) via constant-time compare
       -> ``401 INVALID_SIGNATURE``.
    6. ``expected_path_tenant`` ownership -> ``403 TENANT_FORBIDDEN``.
    """
    # 1. Optional test-clock header takes precedence; malformed => 400.
    now_ep_hdr = parse_now_epoch_header(headers)

    # 2. Required auth headers.
    tid = headers.get("X-Tenant-Id")
    ts_str = headers.get("X-Timestamp")
    sig = headers.get("X-Signature")
    if not tid or not ts_str or not sig:
        raise ServiceError(401, "UNAUTHORIZED", "Missing tenant auth headers")
    if not _is_ascii_digits(ts_str):
        raise ServiceError(401, "UNAUTHORIZED", "Invalid X-Timestamp")
    ts_val = int(ts_str)

    # 3. Freshness window (fixed 300s) using the injected reference clock.
    now_ref = now_ep_hdr if now_ep_hdr is not None else int(time.time())
    if abs(now_ref - ts_val) > SIGNATURE_WINDOW_SEC:
        raise ServiceError(401, "SIGNATURE_EXPIRED", "Signature timestamp expired")

    # 4. Resolve the tenant secret.
    conn = get_conn(db_path)
    try:
        row = conn.execute(
            "SELECT api_secret FROM tenants WHERE tenant_id = ?", (tid,)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise ServiceError(401, "UNKNOWN_TENANT", "Unknown tenant")

    # 5. Canonical string uses the pure path (strip any ?query) + constant-time compare.
    pure_path = raw_path.split("?", 1)[0]
    body_sha = hashlib.sha256(body_bytes).hexdigest()
    canonical = f"{method.upper()}\n{pure_path}\n{ts_str}\n{body_sha}".encode("utf-8")
    expected_sig = hmac.new(
        str(row["api_secret"]).encode("utf-8"), canonical, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig.encode("utf-8"), expected_sig.encode("utf-8")):
        raise ServiceError(401, "INVALID_SIGNATURE", "HMAC mismatch")

    # 6. Path/tenant ownership binding.
    if expected_path_tenant is not None and expected_path_tenant != tid:
        raise ServiceError(403, "TENANT_FORBIDDEN", "Cross-tenant access denied")
    return tid
