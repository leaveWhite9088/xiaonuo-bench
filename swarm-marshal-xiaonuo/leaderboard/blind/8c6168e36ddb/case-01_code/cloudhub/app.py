#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CloudHub HTTP gateway (`cloudhub/app.py`).

Implements contract §5.3–§5.5: authentication-before-idempotency, admin routes under
``write_tx`` without idempotency, tenant routes authenticate first then do idempotent
writes in one transaction, GET routes are read-only, unified response envelope.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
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
from .db import get_conn, idem_lookup, idem_store, init_db, write_tx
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
# Admin bind-parent route: independent/earlier than the tenant statement regex so the
# two never cross-match (different prefixes: /api/v1/admin/tenants/... vs /api/v1/tenants/...).
_RE_BIND_PARENT = re.compile(r"^/api/v1/admin/tenants/([^/]+)/bind-parent$")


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
            clen = int(self.headers.get("Content-Length") or "0")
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

        def _run_tenant_write(self, tid, idem_key, req_hash, biz, success_code):
            """Authenticated tenant write: idempotency + business in ONE write_tx.

            Returns ``(status_code, response_envelope)``. A ``ServiceError`` raised by
            the business function bubbles up so the transaction rolls back (4xx never
            cached / never locks the key).
            """
            with write_tx(db_path) as conn:
                if idem_key:
                    state, c_code, c_obj = idem_lookup(conn, tid, idem_key, req_hash)
                    if state == "HIT":
                        return int(c_code or success_code), c_obj
                    if state == "CONFLICT":
                        raise ServiceError(
                            409, "IDEMPOTENCY_CONFLICT", "Idempotency key reused with different payload"
                        )
                data = biz(conn)
                resp = {"ok": True, "data": data}
                if idem_key:
                    idem_store(conn, tid, idem_key, req_hash, success_code, resp)
            return success_code, resp

        # ------------------------------------------------------------------ GET
        def do_GET(self) -> None:
            pure_path = self.path.split("?", 1)[0]
            try:
                if pure_path == "/health":
                    self._send(200, {"ok": True, "data": {"status": "healthy"}})
                    return

                if pure_path == "/api/v1/admin/audit":
                    check_admin(self.headers, admin_token)
                    conn = get_conn(db_path)
                    try:
                        data = get_platform_audit(conn)
                    finally:
                        conn.close()
                    self._send(200, {"ok": True, "data": data})
                    return

                m_st = _RE_STATEMENT.match(pure_path)
                if m_st:
                    path_tid = m_st.group(1)
                    check_tenant_signature(
                        db_path, self.headers, "GET", pure_path, b"",
                        expected_path_tenant=path_tid,
                    )
                    conn = get_conn(db_path)
                    try:
                        data = get_statement(conn, path_tid)
                    finally:
                        conn.close()
                    self._send(200, {"ok": True, "data": data})
                    return

                m_jg = _RE_JOB_GET.match(pure_path)
                if m_jg:
                    tid = check_tenant_signature(
                        db_path, self.headers, "GET", pure_path, b""
                    )
                    conn = get_conn(db_path)
                    try:
                        data = get_job(conn, tid, m_jg.group(1))
                    finally:
                        conn.close()
                    self._send(200, {"ok": True, "data": data})
                    return

                self._send(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": "Unknown endpoint"}})
            except ServiceError as exc:
                self._send(exc.status_code, {"ok": False, "error": {"code": exc.code, "message": exc.message}})
            except Exception as exc:
                self._send(500, {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": str(exc)}})

        # ----------------------------------------------------------------- POST
        def do_POST(self) -> None:
            pure_path = self.path.split("?", 1)[0]
            idem_key = (self.headers.get("Idempotency-Key") or "").strip() or None
            try:
                raw_body, payload = self._read_body()
                req_hash = hashlib.sha256(raw_body).hexdigest()

                # ---- Admin routes: check_admin -> write_tx(business); no idempotency.
                if pure_path == "/api/v1/admin/tenants":
                    check_admin(self.headers, admin_token)
                    with write_tx(db_path) as conn:
                        data = create_tenant(conn, payload)
                    self._send(201, {"ok": True, "data": data})
                    return

                if pure_path == "/api/v1/admin/vouchers":
                    check_admin(self.headers, admin_token)
                    with write_tx(db_path) as conn:
                        data = create_voucher(conn, payload)
                    self._send(201, {"ok": True, "data": data})
                    return

                if pure_path == "/api/v1/admin/reap":
                    check_admin(self.headers, admin_token)
                    with write_tx(db_path) as conn:
                        data = reap_jobs(conn, payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                if pure_path == "/api/v1/workers/claim":
                    check_admin(self.headers, admin_token)
                    with write_tx(db_path) as conn:
                        data = claim_job(conn, payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                # Admin, no idempotency: high-priority preemption.
                if pure_path == "/api/v1/workers/preempt":
                    check_admin(self.headers, admin_token)
                    with write_tx(db_path) as conn:
                        data = preempt_job(conn, payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                # Admin, no idempotency: org parent binding. Matched as an admin path
                # (distinct from exact "/api/v1/admin/tenants" create-tenant route).
                m_bp = _RE_BIND_PARENT.match(pure_path)
                if m_bp:
                    path_tid = m_bp.group(1)
                    check_admin(self.headers, admin_token)
                    with write_tx(db_path) as conn:
                        data = bind_parent(conn, path_tid, payload)
                    self._send(200, {"ok": True, "data": data})
                    return

                # ---- Tenant routes: authenticate FIRST (before touching idempotency).
                m_tp = _RE_TOPUP.match(pure_path)
                if m_tp:
                    path_tid = m_tp.group(1)
                    tid = check_tenant_signature(
                        db_path, self.headers, "POST", pure_path, raw_body,
                        expected_path_tenant=path_tid,
                    )
                    code, resp = self._run_tenant_write(
                        tid, idem_key, req_hash,
                        lambda conn: topup_tenant(conn, tid, payload), 200,
                    )
                    self._send(code, resp)
                    return

                if pure_path == "/api/v1/jobs":
                    tid = check_tenant_signature(
                        db_path, self.headers, "POST", pure_path, raw_body
                    )
                    code, resp = self._run_tenant_write(
                        tid, idem_key, req_hash,
                        lambda conn: submit_job(conn, tid, payload), 201,
                    )
                    self._send(code, resp)
                    return

                m_act = _RE_JOB_ACT.match(pure_path)
                if m_act:
                    jid, act = m_act.group(1), m_act.group(2)
                    tid = check_tenant_signature(
                        db_path, self.headers, "POST", pure_path, raw_body
                    )

                    def _biz(conn, _act=act, _jid=jid, _tid=tid):
                        if _act == "settle":
                            return settle_job(conn, _tid, _jid, payload)
                        if _act == "fail":
                            return fail_job(conn, _tid, _jid, payload)
                        return cancel_job(conn, _tid, _jid, payload)

                    code, resp = self._run_tenant_write(tid, idem_key, req_hash, _biz, 200)
                    self._send(code, resp)
                    return

                self._send(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": "Unknown endpoint"}})
            except ServiceError as exc:
                # 4xx/5xx business errors are NEVER cached / never lock the key.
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
