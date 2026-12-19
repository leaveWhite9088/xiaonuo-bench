# -*- coding: utf-8 -*-
"""OmniSync 后端入口与 HTTP 运维路由层（omnisync/app.py）。"""
from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import re
import urllib.parse
from typing import Any

from gateway_sdk import GatewayClient

from .db import Database
from .engine import SyncEngine
from .utils import format_iso_utc, resolve_now

_RE_STORE_PATCH = re.compile(r"^/api/store-groups/([^/]+)$")
_RE_TASK_ITEMS = re.compile(r"^/api/tasks/([^/]+)/items$")
_RE_TASK_RETRY = re.compile(r"^/api/tasks/([^/]+)/retry$")
_RE_JOB_ACTION = re.compile(r"^/api/jobs/([^/]+)/(run|pause|resume)$")


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> ThreadingHTTPServer:
    """创建并返回 OmniSync HTTP 服务实例。"""
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    db = Database(db_path)
    gw = GatewayClient(gateway_url)
    engine = SyncEngine(db, gw, role=effective_role)

    class OmniSyncHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _now(self):
            return resolve_now(self.headers.get("X-Mock-Now"))

        def _read_json(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0") or "0"
            n = int(raw_len)
            if n <= 0:
                return {}
            raw = self.rfile.read(n).decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("JSON 请求体必须为对象")
            return data

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def _ok(self, data: Any, status: int = 200) -> None:
            self._send_json(status, {"code": 0, "data": data})

        def _err(self, status: int, msg: str) -> None:
            self._send_json(status, {"code": status, "error": str(msg)})

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path == "/api/health":
                    self._ok({"ok": True, "role": effective_role, "db_ready": True})
                    return

                if path == "/api/config":
                    self._ok(db.get_config())
                    return

                if path == "/api/store-groups":
                    self._ok({"items": db.list_stores()})
                    return

                if path == "/api/write-allowlist":
                    self._ok(db.get_allowlist())
                    return

                if path == "/api/overview":
                    self._ok(db.get_overview(effective_role))
                    return

                if path == "/api/tasks":
                    t_type = qs.get("type", [None])[0]
                    t_status = qs.get("status", [None])[0]
                    t_platform = qs.get("platform", [None])[0]
                    t_barcode = qs.get("barcode", [None])[0]
                    t_trigger = qs.get("trigger", [None])[0]
                    self._ok(
                        db.query_tasks(
                            task_type=t_type,
                            status=t_status,
                            platform=t_platform,
                            barcode=t_barcode,
                            trigger=t_trigger,
                        )
                    )
                    return

                m_items = _RE_TASK_ITEMS.match(path)
                if m_items:
                    tid = urllib.parse.unquote(m_items.group(1))
                    self._ok({"items": db.get_task_items(tid)})
                    return

                if path == "/api/write-ledger":
                    self._ok({"items": db.list_write_ledger()})
                    return

                self._err(404, f"未知路由: GET {path}")
            except LookupError as e:
                self._err(404, str(e))
            except ValueError as e:
                self._err(400, str(e))
            except Exception as e:
                self._err(500, f"内部错误: {e}")

        def do_PUT(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            now_dt = self._now()
            now_iso = format_iso_utc(now_dt)

            try:
                body = self._read_json()
                if path == "/api/config":
                    self._ok(db.update_config(body))
                    return

                if path == "/api/write-allowlist":
                    if "barcodes" not in body:
                        raise ValueError("缺少 barcodes 字段")
                    res = db.put_allowlist(body["barcodes"], body.get("operator"), now_iso)
                    self._ok(res)
                    return

                self._err(404, f"未知路由: PUT {path}")
            except ValueError as e:
                self._err(400, str(e))
            except LookupError as e:
                self._err(404, str(e))
            except Exception as e:
                self._err(500, f"内部错误: {e}")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            now_dt = self._now()
            now_iso = format_iso_utc(now_dt)

            try:
                body = self._read_json()

                if path == "/api/store-groups":
                    created = db.create_store(body, now_iso)
                    self._ok(created, status=200)
                    return

                if path == "/api/overview/attention/ack":
                    ack_key = str(body.get("ackKey") or "").strip()
                    ack_rev = str(body.get("ackRevision") or "").strip()
                    db.ack_alert(ack_key, ack_rev, now_iso)
                    self._ok({"ok": True, "ackKey": ack_key, "ackRevision": ack_rev})
                    return

                m_retry = _RE_TASK_RETRY.match(path)
                if m_retry:
                    tid = urllib.parse.unquote(m_retry.group(1))
                    updated_task = engine.retry_task(tid, now_dt)
                    self._ok(updated_task)
                    return

                m_job = _RE_JOB_ACTION.match(path)
                if m_job:
                    jid = urllib.parse.unquote(m_job.group(1))
                    act = m_job.group(2)
                    if jid not in engine.supported_jobs:
                        raise LookupError(f"未知 job_id: {jid}")
                    if act == "pause":
                        info = db.set_job_enabled(jid, False)
                        self._ok(info)
                        return
                    if act == "resume":
                        info = db.set_job_enabled(jid, True)
                        self._ok(info)
                        return
                    if act == "run":
                        trig = str(body.get("trigger") or "manual").strip()
                        if trig not in ("manual", "schedule"):
                            raise ValueError("trigger 必须为 manual 或 schedule")
                        budget = float(body["budget_sec"]) if body.get("budget_sec") is not None else None
                        force = bool(body.get("force", False))
                        res = engine.run_job(jid, trigger=trig, budget_sec=budget, force=force, now_dt=now_dt)
                        self._ok(res)
                        return

                self._err(404, f"未知路由: POST {path}")
            except KeyError as e:
                self._err(409, str(e))
            except LookupError as e:
                self._err(404, str(e))
            except ValueError as e:
                self._err(400, str(e))
            except Exception as e:
                self._err(500, f"内部错误: {e}")

        def do_PATCH(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"

            try:
                body = self._read_json()
                m_patch = _RE_STORE_PATCH.match(path)
                if m_patch:
                    scode = urllib.parse.unquote(m_patch.group(1))
                    updated = db.patch_store(scode, body)
                    self._ok(updated)
                    return

                self._err(404, f"未知路由: PATCH {path}")
            except LookupError as e:
                self._err(404, str(e))
            except ValueError as e:
                self._err(400, str(e))
            except Exception as e:
                self._err(500, f"内部错误: {e}")

    srv = ThreadingHTTPServer((host, port), OmniSyncHandler)
    srv.daemon_threads = True
    return srv


def main() -> int:
    ap = argparse.ArgumentParser(description="OmniSync Inventory Sync Backend")
    ap.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    ap.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "http://127.0.0.1:8973"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8974)
    ap.add_argument("--role", default=os.environ.get("OMNISYNC_ROLE", "prod"))
    args = ap.parse_args()

    srv = create_server(args.db, args.gateway, host=args.host, port=args.port, role=args.role)
    print(f"OmniSync backend listening on http://{args.host}:{srv.server_address[1]} (role={args.role})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
