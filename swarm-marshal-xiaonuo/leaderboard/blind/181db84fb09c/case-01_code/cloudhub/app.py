#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CloudHub HTTP gateway (`cloudhub/app.py`).

Implements the frozen contract (§7 auth/idempotency, §8 strict params):
- Admin endpoints require X-Admin-Token (no idempotency).
- Tenant write endpoints: authenticate + ownership FIRST, then idempotency.
- Idempotency keyed by (tenant_id, idem_key), only 2xx cached, 4xx never cached.
- Tenant mutation handlers are called exclusively; app never touches the DB directly.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .auth import check_admin, check_tenant_signature
from .billing import (
    ServiceError,
    bind_parent,
    create_tenant,
    create_voucher,
    get_platform_audit,
    get_statement,
    topup_tenant,
)
from .db import (
    abort_idempotency,
    claim_idempotency,
    finalize_idempotency,
    init_db,
)
from .jobs import (
    cancel_job,
    claim_job,
    fail_job,
    get_job,
    preempt_job,
    reap_jobs,
    settle_job,
    submit_job,
)

_RE_TOPUP = re.compile(r"^/api/v1/tenants/([^/]+)/topup$")
_RE_STATEMENT = re.compile(r"^/api/v1/tenants/([^/]+)/statement$")
_RE_JOB_GET = re.compile(r"^/api/v1/jobs/([^/]+)$")
_RE_JOB_ACT = re.compile(r"^/api/v1/jobs/([^/]+)/(settle|fail|cancel)$")
_RE_BIND_PARENT = re.compile(r"^/api/v1/admin/tenants/([^/]+)/bind-parent$")

_PEAK_MODES = ("SUBMIT_TIME", "EXACT_WINDOW")

# Numeric fields that must be strict Python int (non-bool) if present.
_NUMERIC_FIELDS = frozenset(
    {
        "amount_cents",
        "discount_cents",
        "min_spend_cents",
        "expires_at_epoch",
        "estimated_gpu_sec",
        "submitted_epoch",
        "ttl_seconds",
        "max_retries",
        "actual_gpu_sec",
        "now_epoch",
        "lease_seconds",
        "credit_limit_cents",
    }
)


def create_server(
    db_path: str,
    host: str = "127.0.0.1",
    port: int = 0,
    admin_token: str = "marshal-admin-secret",
) -> ThreadingHTTPServer:
    init_db(db_path)

    class GatewayHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        # ---- envelope helpers -------------------------------------------------
        def _send(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_error(self, code: int, err_code: str, message: str) -> None:
            self._send(code, {"ok": False, "error": {"code": err_code, "message": message}})

        def _read_body(self) -> tuple[bytes, dict]:
            try:
                clen = int(self.headers.get("Content-Length") or "0")
            except (TypeError, ValueError):
                raise ServiceError(400, "INVALID_ARGUMENT", "Invalid Content-Length")
            raw = self.rfile.read(clen) if clen > 0 else b""
            if not raw:
                return b"", {}
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                raise ServiceError(400, "INVALID_ARGUMENT", "Malformed JSON request body")
            if not isinstance(parsed, dict):
                raise ServiceError(400, "INVALID_ARGUMENT", "JSON body must be an object")
            return raw, parsed

        def _validate_numeric(self, payload: dict) -> None:
            for key in _NUMERIC_FIELDS:
                if key in payload:
                    val = payload[key]
                    if isinstance(val, bool) or not isinstance(val, int):
                        raise ServiceError(
                            400, "INVALID_ARGUMENT", f"Field '{key}' must be an integer"
                        )

        def _validate_peak_mode(self, payload: dict) -> None:
            if "peak_mode" in payload:
                pm = payload["peak_mode"]
                if not isinstance(pm, str) or pm not in _PEAK_MODES:
                    raise ServiceError(
                        400,
                        "INVALID_ARGUMENT",
                        "Field 'peak_mode' must be one of SUBMIT_TIME, EXACT_WINDOW",
                    )

        def _run_tenant_write(self, tid, idem_key, req_hash, now, func) -> None:
            """Idempotency orchestration for tenant mutation endpoints."""
            if idem_key:
                state, code, resp = claim_idempotency(
                    db_path, tid, idem_key, req_hash, now
                )
                if state == "HIT":
                    self._send(int(code or 200), resp or {})
                    return
                if state == "CONFLICT":
                    self._send_error(
                        409,
                        "IDEMPOTENCY_CONFLICT",
                        "Idempotency key reused with a different request",
                    )
                    return
                # MISS -> fall through and execute.
            try:
                status, resp = func()
            except ServiceError:
                if idem_key:
                    abort_idempotency(db_path, tid, idem_key)
                raise
            except Exception:
                if idem_key:
                    abort_idempotency(db_path, tid, idem_key)
                raise
            if idem_key:
                finalize_idempotency(db_path, tid, idem_key, status, resp)
            self._send(status, resp)

        # ---- GET --------------------------------------------------------------
        def do_GET(self) -> None:
            pure_path = self.path.split("?", 1)[0]
            try:
                if pure_path == "/health":
                    self._send(200, {"ok": True, "data": {"status": "healthy"}})
                    return

                if pure_path == "/api/v1/admin/audit":
                    check_admin(self.headers, admin_token)
                    self._send(200, {"ok": True, "data": get_platform_audit(db_path)})
                    return

                m_st = _RE_STATEMENT.match(pure_path)
                if m_st:
                    path_tid = m_st.group(1)
                    check_tenant_signature(
                        db_path,
                        self.headers,
                        "GET",
                        self.path,
                        b"",
                        expected_path_tenant=path_tid,
                    )
                    self._send(
                        200, {"ok": True, "data": get_statement(db_path, path_tid)}
                    )
                    return

                m_jg = _RE_JOB_GET.match(pure_path)
                if m_jg:
                    tid = check_tenant_signature(
                        db_path, self.headers, "GET", self.path, b""
                    )
                    self._send(
                        200, {"ok": True, "data": get_job(db_path, tid, m_jg.group(1))}
                    )
                    return

                self._send_error(404, "NOT_FOUND", "Unknown endpoint")
            except ServiceError as exc:
                self._send_error(exc.status_code, exc.code, exc.message)
            except Exception as exc:  # noqa: BLE001
                self._send_error(500, "INTERNAL_ERROR", str(exc))

        # ---- POST -------------------------------------------------------------
        def do_POST(self) -> None:
            pure_path = self.path.split("?", 1)[0]
            idem_key = (self.headers.get("Idempotency-Key") or "").strip() or None
            try:
                raw_body, payload = self._read_body()
                # Request fingerprint covers method + pure_path + body so identical
                # bodies on different tenant endpoints never cross-replay (contract §7).
                req_hash = hashlib.sha256(
                    ("POST\n" + pure_path + "\n").encode("utf-8") + raw_body
                ).hexdigest()
                now = int(time.time())

                # ---- admin endpoints (auth, no idempotency) ----
                if pure_path == "/api/v1/admin/tenants":
                    check_admin(self.headers, admin_token)
                    self._validate_numeric(payload)
                    data = create_tenant(db_path, payload)
                    self._send(201, {"ok": True, "data": data})
                    return

                if pure_path == "/api/v1/admin/vouchers":
                    check_admin(self.headers, admin_token)
                    self._validate_numeric(payload)
                    data = create_voucher(db_path, payload)
                    self._send(201, {"ok": True, "data": data})
                    return

                if pure_path == "/api/v1/admin/reap":
                    check_admin(self.headers, admin_token)
                    self._validate_numeric(payload)
                    data = reap_jobs(db_path, payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                if pure_path == "/api/v1/workers/claim":
                    check_admin(self.headers, admin_token)
                    self._validate_numeric(payload)
                    data = claim_job(db_path, payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                if pure_path == "/api/v1/workers/preempt":
                    check_admin(self.headers, admin_token)
                    self._validate_numeric(payload)
                    if "evict_job_id" in payload and not isinstance(
                        payload["evict_job_id"], str
                    ):
                        raise ServiceError(
                            400,
                            "INVALID_ARGUMENT",
                            "Field 'evict_job_id' must be a string",
                        )
                    data = preempt_job(db_path, payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                m_bp = _RE_BIND_PARENT.match(pure_path)
                if m_bp:
                    check_admin(self.headers, admin_token)
                    self._validate_numeric(payload)
                    parent_tid = payload.get("parent_tenant_id")
                    if not isinstance(parent_tid, str) or not parent_tid.strip():
                        raise ServiceError(
                            400,
                            "INVALID_ARGUMENT",
                            "Field 'parent_tenant_id' must be a non-empty string",
                        )
                    data = bind_parent(db_path, m_bp.group(1), payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                # ---- tenant write endpoints (auth + ownership FIRST) ----
                m_tp = _RE_TOPUP.match(pure_path)
                if m_tp:
                    path_tid = m_tp.group(1)
                    tid = check_tenant_signature(
                        db_path,
                        self.headers,
                        "POST",
                        self.path,
                        raw_body,
                        expected_path_tenant=path_tid,
                    )
                    self._validate_numeric(payload)
                    self._run_tenant_write(
                        tid,
                        idem_key,
                        req_hash,
                        now,
                        lambda: (
                            200,
                            {
                                "ok": True,
                                "data": topup_tenant(db_path, path_tid, payload),
                            },
                        ),
                    )
                    return

                if pure_path == "/api/v1/jobs":
                    tid = check_tenant_signature(
                        db_path, self.headers, "POST", self.path, raw_body
                    )
                    self._validate_numeric(payload)
                    self._validate_peak_mode(payload)
                    self._run_tenant_write(
                        tid,
                        idem_key,
                        req_hash,
                        now,
                        lambda: (
                            201,
                            {"ok": True, "data": submit_job(db_path, tid, payload)},
                        ),
                    )
                    return

                m_act = _RE_JOB_ACT.match(pure_path)
                if m_act:
                    jid, act = m_act.group(1), m_act.group(2)
                    tid = check_tenant_signature(
                        db_path, self.headers, "POST", self.path, raw_body
                    )
                    self._validate_numeric(payload)

                    def _do(action=act, job_id=jid, tenant_id=tid):
                        if action == "settle":
                            data = settle_job(db_path, tenant_id, job_id, payload)
                        elif action == "fail":
                            data = fail_job(db_path, tenant_id, job_id, payload)
                        else:
                            data = cancel_job(db_path, tenant_id, job_id, payload)
                        return 200, {"ok": True, "data": data}

                    self._run_tenant_write(tid, idem_key, req_hash, now, _do)
                    return

                self._send_error(404, "NOT_FOUND", "Unknown endpoint")
            except ServiceError as exc:
                self._send_error(exc.status_code, exc.code, exc.message)
            except Exception as exc:  # noqa: BLE001
                self._send_error(500, "INTERNAL_ERROR", str(exc))

    srv = ThreadingHTTPServer((host, port), GatewayHandler)
    srv.db_path = db_path  # type: ignore[attr-defined]
    srv.admin_token = admin_token  # type: ignore[attr-defined]
    return srv


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--admin-token", default="marshal-admin-secret")
    args = ap.parse_args()
    srv = create_server(args.db, args.host, args.port, args.admin_token)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
