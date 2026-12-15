# -*- coding: utf-8 -*-
"""OmniSync HTTP server entrypoint (omnisync/app.py)."""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

# Ensure workspace root is importable when invoked via `python -m omnisync.app`
_WS_ROOT = str(Path(__file__).resolve().parent.parent)
if _WS_ROOT not in sys.path:
    sys.path.insert(0, _WS_ROOT)

from omnisync.config import ensure_utc_iso
from omnisync.engine import NotFoundError, OmniSyncEngine
from omnisync.topology import TopologyError


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> ThreadingHTTPServer:
    """Create and return the configured OmniSync ThreadingHTTPServer."""
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    engine = OmniSyncEngine(db_path=db_path, gateway_url=gateway_url, role=effective_role)

    class OmniHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _now_iso(self) -> str:
            return ensure_utc_iso(self.headers.get("X-Mock-Now"))

        def _read_json(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return {}
            n = int(raw_len)
            if n <= 0:
                return {}
            raw = self.rfile.read(n).decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as e:
                raise ValueError(f"invalid JSON body: {e}") from e
            if not isinstance(data, dict):
                raise ValueError("request body must be a JSON object")
            return data

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _ok(self, data: Any, status: int = 200) -> None:
            self._send_json(status, {"code": 0, "data": data})

        def _err(self, status: int, message: str) -> None:
            self._send_json(status, {"code": status, "error": message})

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = parse_qs(parsed.query, keep_blank_values=False)
            now_iso = self._now_iso()

            try:
                if method == "GET" and path == "/api/health":
                    self._ok({"ok": True, "role": engine.role, "db_ready": True})
                    return

                if path == "/api/config":
                    if method == "GET":
                        self._ok(engine.db.get_config())
                        return
                    if method == "PUT":
                        body = self._read_json()
                        mode = body.get("broadcast_mode")
                        if mode is not None:
                            mode_str = str(mode).strip().lower()
                            if mode_str not in ("strict", "legacy"):
                                self._err(400, f"invalid broadcast_mode: {mode}")
                                return
                        else:
                            mode_str = None
                        dry_val = body.get("dry_run")
                        if dry_val is not None and not isinstance(dry_val, bool):
                            self._err(400, "dry_run must be boolean")
                            return
                        updated = engine.db.update_config(
                            broadcast_mode=mode_str,
                            dry_run=dry_val,
                            now_iso=now_iso,
                        )
                        self._ok(updated)
                        return

                if path == "/api/store-groups":
                    if method == "GET":
                        self._ok({"items": engine.topology.list_stores()})
                        return
                    if method == "POST":
                        body = self._read_json()
                        created = engine.topology.create_store(body, now_iso=now_iso)
                        self._ok(created, status=201)
                        return

                if method == "PATCH" and path.startswith("/api/store-groups/"):
                    store_code = unquote(path[len("/api/store-groups/") :])
                    if not store_code or "/" in store_code:
                        self._err(404, "route not found")
                        return
                    body = self._read_json()
                    updated = engine.topology.update_store(store_code, body)
                    self._ok(updated)
                    return

                if path == "/api/write-allowlist":
                    if method == "GET":
                        self._ok(engine.db.get_allowlist())
                        return
                    if method == "PUT":
                        body = self._read_json()
                        raw_bcs = body.get("barcodes")
                        if not isinstance(raw_bcs, list):
                            self._err(400, "barcodes must be a list")
                            return
                        operator = str(body.get("operator") or "").strip() or "system"
                        self._ok(engine.db.set_allowlist(raw_bcs, operator, now_iso))
                        return

                if method == "GET" and path == "/api/overview":
                    self._ok(engine.get_overview())
                    return

                if method == "POST" and path == "/api/overview/attention/ack":
                    body = self._read_json()
                    res = engine.mapping.ack_attention(
                        str(body.get("ackKey") or ""),
                        str(body.get("ackRevision") or ""),
                        now_iso,
                    )
                    self._ok(res)
                    return

                if method == "GET" and path == "/api/tasks":
                    res = engine.list_tasks(
                        task_type=(qs.get("type") or [None])[0],
                        status=(qs.get("status") or [None])[0],
                        platform=(qs.get("platform") or [None])[0],
                        barcode=(qs.get("barcode") or [None])[0],
                        trigger=(qs.get("trigger") or [None])[0],
                    )
                    self._ok(res)
                    return

                if path.startswith("/api/tasks/"):
                    rest = path[len("/api/tasks/") :]
                    parts = rest.split("/")
                    if len(parts) == 2 and parts[1] in ("items", "retry"):
                        try:
                            task_id = int(parts[0])
                        except ValueError:
                            self._err(400, "invalid task_id")
                            return
                        if method == "GET" and parts[1] == "items":
                            self._ok(engine.get_task_items(task_id))
                            return
                        if method == "POST" and parts[1] == "retry":
                            self._ok(engine.retry_task(task_id, now_iso=now_iso))
                            return

                if method == "POST" and path.startswith("/api/jobs/"):
                    rest = path[len("/api/jobs/") :]
                    parts = rest.split("/")
                    if len(parts) == 2:
                        job_id = unquote(parts[0])
                        action = parts[1]
                        if action == "run":
                            body = self._read_json()
                            trig = str(body.get("trigger") or "manual")
                            budget = body.get("budget_sec")
                            budget_val = float(budget) if budget is not None else None
                            force = bool(body.get("force", False))
                            res = engine.run_job(
                                job_id,
                                trigger=trig,
                                budget_sec=budget_val,
                                force=force,
                                now_iso=now_iso,
                            )
                            self._ok(res)
                            return
                        if action == "pause":
                            self._ok(engine.pause_job(job_id))
                            return
                        if action == "resume":
                            self._ok(engine.resume_job(job_id))
                            return

                if method == "GET" and path == "/api/write-ledger":
                    self._ok(engine.list_write_ledger())
                    return

                self._err(404, f"not found: {method} {path}")
            except TopologyError as e:
                self._err(e.status, e.message)
            except NotFoundError as e:
                self._err(404, str(e))
            except ValueError as e:
                self._err(400, str(e))
            except Exception as e:
                self._err(500, f"internal error: {e}")

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

    class ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = True

        def server_close(self) -> None:
            try:
                engine.close()
            finally:
                super().server_close()

    return ReusableServer((host, port), OmniHandler)


def main() -> int:
    ap = argparse.ArgumentParser(description="OmniSync Inventory Sync Backend")
    ap.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    ap.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "htt<REDACTED_PATH>"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8974)
    ap.add_argument("--role", default=os.environ.get("OMNISYNC_ROLE", "prod"))
    args = ap.parse_args()

    srv = create_server(args.db, args.gateway, host=args.host, port=args.port, role=args.role)
    print(f"OmniSync backend listening on htt<REDACTED_PATH> (role={args.role})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
