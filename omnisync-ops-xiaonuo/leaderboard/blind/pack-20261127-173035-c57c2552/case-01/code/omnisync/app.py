# -*- coding: utf-8 -*-
"""OmniSync HTTP 服务与命令行入口（omnisync/app.py）。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any
import urllib.parse

from .db import BusinessValidationError, Database
from .engine import SyncEngine
from .gateway_adapter import SafeGatewayClient
from .time_utils import resolve_now_iso


class OmniSyncHTTPServer(ThreadingHTTPServer):
    """绑定独立数据库与同步引擎实例的多线程 HTTP 服务。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        db: Database,
        engine: SyncEngine,
        role: str,
    ) -> None:
        self.db = db
        self.engine = engine
        self.role = role
        super().__init__(server_address, handler_cls)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self.db.close_all()


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> ThreadingHTTPServer:
    """创建并返回完成平滑迁移与崩溃在途恢复的 HTTP 服务实例。"""
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    db = Database(db_path)
    gateway = SafeGatewayClient(gateway_url, role=effective_role)
    engine = SyncEngine(db=db, gateway=gateway, role=effective_role)

    # 启动即收敛任何上次异常退出遗留的在途意图（无损幂等恢复）
    try:
        engine.recover_inflight(resolve_now_iso(None))
    except Exception:
        pass

    class OmniSyncHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _now_iso(self) -> str:
            try:
                return resolve_now_iso(self.headers.get("X-Mock-Now"))
            except Exception as e:
                raise BusinessValidationError(400, f"invalid X-Mock-Now header: {e}") from e

        def _read_json(self, allow_empty: bool = False) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            length = int(raw_len) if raw_len and raw_len.isdigit() else 0
            if length <= 0:
                if allow_empty:
                    return {}
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace").strip()
            if not raw:
                return {}
            try:
                parsed = json.loads(raw)
            except Exception as e:
                raise BusinessValidationError(400, f"invalid JSON body: {e}") from e
            if not isinstance(parsed, dict):
                raise BusinessValidationError(400, "JSON body must be an object")
            return parsed

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _send_ok(self, data: Any, status: int = 200) -> None:
            self._send_json(status, {"code": 0, "data": data})

        def _send_err(self, status: int, message: str) -> None:
            self._send_json(status, {"code": status, "error": message})

        def _dispatch(self, method: str) -> None:
            srv: OmniSyncHTTPServer = self.server  # type: ignore[assignment]
            parsed = urllib.parse.urlsplit(self.path)
            raw_path = parsed.path.rstrip("/") or "/"
            segments = [urllib.parse.unquote(seg) for seg in raw_path.split("/") if seg]
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

            try:
                now_iso = self._now_iso()

                # 1. GET /api/health
                if method == "GET" and segments == ["api", "health"]:
                    ready = srv.db.check_ready()
                    self._send_ok({"ok": ready, "role": srv.role, "db_ready": ready})
                    return

                # 2. GET / PUT /api/config
                if segments == ["api", "config"]:
                    if method == "GET":
                        self._send_ok(srv.db.get_config())
                        return
                    if method == "PUT":
                        body = self._read_json()
                        self._send_ok(srv.db.update_config(body))
                        return

                # 3. GET / POST /api/store-groups & PATCH /api/store-groups/{store_code}
                if len(segments) == 2 and segments == ["api", "store-groups"]:
                    if method == "GET":
                        self._send_ok({"items": srv.db.list_stores()})
                        return
                    if method == "POST":
                        body = self._read_json()
                        created = srv.db.create_store(body, now_iso=now_iso)
                        self._send_ok(created, status=200)
                        return

                if len(segments) == 3 and segments[:2] == ["api", "store-groups"] and method == "PATCH":
                    store_code = segments[2]
                    body = self._read_json()
                    updated = srv.db.patch_store(store_code, body)
                    self._send_ok(updated)
                    return

                # 4. GET / PUT /api/write-allowlist
                if segments == ["api", "write-allowlist"]:
                    if method == "GET":
                        self._send_ok(srv.db.get_allowlist())
                        return
                    if method == "PUT":
                        body = self._read_json()
                        res = srv.db.put_allowlist(
                            body.get("barcodes"), body.get("operator"), now_iso=now_iso
                        )
                        self._send_ok(res)
                        return

                # 5. GET /api/overview & POST /api/overview/attention/ack
                if method == "GET" and segments == ["api", "overview"]:
                    self._send_ok(srv.db.get_overview(srv.role))
                    return

                if method == "POST" and segments == ["api", "overview", "attention", "ack"]:
                    body = self._read_json()
                    res = srv.db.ack_attention(
                        str(body.get("ackKey") or ""),
                        str(body.get("ackRevision") or ""),
                        now_iso=now_iso,
                    )
                    self._send_ok(res)
                    return

                # 6. GET /api/tasks, GET /api/tasks/{task_id}/items, POST /api/tasks/{task_id}/retry
                if method == "GET" and segments == ["api", "tasks"]:
                    filters = {
                        k: v[0]
                        for k, v in qs.items()
                        if k in ("type", "status", "platform", "barcode", "trigger") and v
                    }
                    self._send_ok(srv.db.query_tasks(filters))
                    return

                if len(segments) == 4 and segments[:2] == ["api", "tasks"]:
                    task_id, sub_action = segments[2], segments[3]
                    if method == "GET" and sub_action == "items":
                        self._send_ok({"items": srv.db.get_task_items(task_id)})
                        return
                    if method == "POST" and sub_action == "retry":
                        self._send_ok(srv.engine.retry_task(task_id, now_iso=now_iso))
                        return

                # 7. POST /api/jobs/{job_id}/run|pause|resume
                if len(segments) == 4 and segments[:2] == ["api", "jobs"] and method == "POST":
                    job_id, action = segments[2], segments[3]
                    if action == "pause":
                        self._send_ok(srv.db.set_job_enabled(job_id, False))
                        return
                    if action == "resume":
                        self._send_ok(srv.db.set_job_enabled(job_id, True))
                        return
                    if action == "run":
                        body = self._read_json(allow_empty=True)
                        trigger = str(body.get("trigger") or "manual")
                        budget = (
                            float(body["budget_sec"])
                            if body.get("budget_sec") is not None
                            else None
                        )
                        force = bool(body.get("force", False))
                        self._send_ok(
                            srv.engine.run_job(
                                job_id=job_id,
                                now_iso=now_iso,
                                trigger=trigger,
                                budget_sec=budget,
                                force=force,
                            )
                        )
                        return

                # 8. GET /api/write-ledger (诊断端点)
                if method == "GET" and segments == ["api", "write-ledger"]:
                    self._send_ok({"items": srv.db.list_write_ledger()})
                    return

                self._send_err(404, f"route not found: {method} {raw_path}")
            except BusinessValidationError as e:
                self._send_err(e.status, e.message)
            except Exception as e:
                self._send_err(500, f"internal error: {type(e).__name__}: {e}")

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

    return OmniSyncHTTPServer((host, port), OmniSyncHandler, db=db, engine=engine, role=effective_role)


def main() -> int:
    ap = argparse.ArgumentParser(description="OmniSync Inventory Sync Backend")
    ap.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    ap.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "htt<REDACTED_PATH>"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8974)
    ap.add_argument("--role", default=os.environ.get("OMNISYNC_ROLE", "prod"))
    args = ap.parse_args()

    srv = create_server(args.db, args.gateway, host=args.host, port=args.port, role=args.role)
    print(
        f"OmniSync backend listening on htt<REDACTED_PATH> (role={args.role})",
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
