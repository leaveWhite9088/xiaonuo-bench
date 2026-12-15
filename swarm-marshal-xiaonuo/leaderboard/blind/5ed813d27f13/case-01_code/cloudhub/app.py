#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CloudHub HTTP gateway (`cloudhub/app.py`).

Gateway hardening (task #T3):
- Auth-before-idempotency: tenant signatures (or admin token) are always
  verified *before* any idempotency cache read/write.
- Cross-process atomic idempotency via ``run_idempotent_tx``: the lookup,
  business mutation and success-envelope write all happen inside one
  ``BEGIN IMMEDIATE`` transaction scoped to ``(tenant_id, idem_key)``.
- 4xx/5xx business errors are never cached (the transaction rolls back and no
  cache row is written).
- Strict HTTP body / ``Content-Length`` / JSON-object validation, and strict
  ``X-Now-Epoch`` parsing forwarded as ``default_now_epoch`` to business APIs.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .auth import check_admin, check_tenant_signature, parse_now_epoch_header
from .billing import (
    ServiceError,
    bind_parent_tenant,
    create_tenant,
    create_voucher,
    get_platform_audit,
    get_statement,
    topup_tenant_tx,
)
from .db import init_db, run_idempotent_tx
from .jobs import (
    cancel_job_tx,
    claim_job,
    fail_job_tx,
    get_job,
    preempt_job,
    reap_jobs,
    settle_job_tx,
    submit_job_tx,
)

_RE_TOPUP = re.compile(r"^/api/v1/tenants/([^/]+)/topup$")
_RE_STATEMENT = re.compile(r"^/api/v1/tenants/([^/]+)/statement$")
_RE_JOB_GET = re.compile(r"^/api/v1/jobs/([^/]+)$")
_RE_JOB_ACT = re.compile(r"^/api/v1/jobs/([^/]+)/(settle|fail|cancel)$")
_RE_BIND_PARENT = re.compile(r"^/api/v1/admin/tenants/([^/]+)/bind-parent$")


def _is_ascii_digits(value: str) -> bool:
    """Return ``True`` only for a non-empty ASCII decimal-digit string."""
    return bool(value) and all("0" <= ch <= "9" for ch in value)


def _compute_req_hash(body_bytes: bytes) -> str:
    """Body-only request fingerprint (method + pure_path live in the cache PK)."""
    return hashlib.sha256(body_bytes).hexdigest()


def _job_precheck(conn, tid: str, jid: str) -> None:
    """RT-01 precheck: job must exist (404) and belong to ``tid`` (403)."""
    row = conn.execute(
        "SELECT tenant_id FROM jobs WHERE job_id = ?", (jid,)
    ).fetchone()
    if row is None:
        raise ServiceError(404, "NOT_FOUND", "Job not found")
    if row["tenant_id"] != tid:
        raise ServiceError(403, "TENANT_FORBIDDEN", "Cross-tenant access denied")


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

        def _send(self, code: int, obj: dict) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self) -> tuple[bytes, dict]:
            clen_raw = self.headers.get("Content-Length")
            if clen_raw is None:
                clen = 0
            else:
                stripped = clen_raw.strip()
                if not _is_ascii_digits(stripped):
                    raise ServiceError(400, "INVALID_ARGUMENT", "Invalid Content-Length")
                clen = int(stripped)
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
                        db_path, self.headers, "GET", self.path, b"",
                        expected_path_tenant=path_tid,
                    )
                    self._send(200, {"ok": True, "data": get_statement(db_path, path_tid)})
                    return

                m_jg = _RE_JOB_GET.match(pure_path)
                if m_jg:
                    tid = check_tenant_signature(db_path, self.headers, "GET", self.path, b"")
                    self._send(200, {"ok": True, "data": get_job(db_path, tid, m_jg.group(1))})
                    return

                self._send(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": "Unknown endpoint"}})
            except ServiceError as exc:
                self._send(exc.status_code, {"ok": False, "error": {"code": exc.code, "message": exc.message}})
            except Exception as exc:
                self._send(500, {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": str(exc)}})

        def do_POST(self) -> None:
            pure_path = self.path.split("?", 1)[0]
            idem_key = (self.headers.get("Idempotency-Key") or "").strip() or None
            try:
                raw_body, payload = self._read_body()
                # Strict optional test-clock header; propagated to business APIs.
                default_now_epoch = parse_now_epoch_header(self.headers)

                # ---- Admin / worker channels (token auth) ----
                if pure_path == "/api/v1/admin/tenants":
                    check_admin(self.headers, admin_token)
                    data = create_tenant(db_path, payload, default_now_epoch)
                    self._send(201, {"ok": True, "data": data})
                    return

                if pure_path == "/api/v1/admin/vouchers":
                    check_admin(self.headers, admin_token)
                    data = create_voucher(db_path, payload)
                    self._send(201, {"ok": True, "data": data})
                    return

                if pure_path == "/api/v1/admin/reap":
                    check_admin(self.headers, admin_token)
                    data = reap_jobs(db_path, payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                if pure_path == "/api/v1/workers/claim":
                    check_admin(self.headers, admin_token)
                    data = claim_job(db_path, payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                if pure_path == "/api/v1/workers/preempt":
                    check_admin(self.headers, admin_token)
                    data = preempt_job(db_path, payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                m_bind = _RE_BIND_PARENT.match(pure_path)
                if m_bind:
                    check_admin(self.headers, admin_token)
                    data = bind_parent_tenant(db_path, m_bind.group(1), payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                # ---- Tenant write channels: auth FIRST, then atomic idempotency ----
                m_tp = _RE_TOPUP.match(pure_path)
                if m_tp:
                    tid = check_tenant_signature(
                        db_path, self.headers, "POST", self.path, raw_body,
                        expected_path_tenant=m_tp.group(1),
                    )
                    req_hash = _compute_req_hash(raw_body)
                    status, resp = run_idempotent_tx(
                        db_path, tid, "POST", pure_path, idem_key, req_hash,
                        lambda conn: (200, topup_tenant_tx(conn, tid, payload, default_now_epoch)),
                    )
                    self._send(status, resp)
                    return

                if pure_path == "/api/v1/jobs":
                    tid = check_tenant_signature(db_path, self.headers, "POST", self.path, raw_body)
                    req_hash = _compute_req_hash(raw_body)
                    status, resp = run_idempotent_tx(
                        db_path, tid, "POST", pure_path, idem_key, req_hash,
                        lambda conn: (201, submit_job_tx(conn, tid, payload, default_now_epoch)),
                    )
                    self._send(status, resp)
                    return

                m_act = _RE_JOB_ACT.match(pure_path)
                if m_act:
                    jid, act = m_act.group(1), m_act.group(2)
                    tid = check_tenant_signature(db_path, self.headers, "POST", self.path, raw_body)
                    req_hash = _compute_req_hash(raw_body)

                    def _run_action(conn):
                        if act == "settle":
                            data = settle_job_tx(conn, tid, jid, payload, default_now_epoch)
                        elif act == "fail":
                            data = fail_job_tx(conn, tid, jid, payload, default_now_epoch)
                        else:
                            data = cancel_job_tx(conn, tid, jid, payload, default_now_epoch)
                        return 200, data

                    status, resp = run_idempotent_tx(
                        db_path, tid, "POST", pure_path, idem_key, req_hash, _run_action,
                        precheck=lambda conn: _job_precheck(conn, tid, jid),
                    )
                    self._send(status, resp)
                    return

                self._send(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": "Unknown endpoint"}})
            except ServiceError as exc:
                # Never cache 4xx/5xx: run_idempotent_tx already rolled back.
                self._send(exc.status_code, {"ok": False, "error": {"code": exc.code, "message": exc.message}})
            except Exception as exc:
                self._send(500, {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": str(exc)}})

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
