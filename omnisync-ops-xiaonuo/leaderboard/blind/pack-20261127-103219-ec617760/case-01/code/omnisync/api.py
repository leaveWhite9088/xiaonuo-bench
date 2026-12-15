# -*- coding: utf-8 -*-
"""HTTP 服务层：统一响应包络、路由分发与虚拟时钟注入。"""
from __future__ import annotations

import json
import re
import sqlite3
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import jobs, ledger, recovery, store, tasks, util
from .jobs import Context


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class OmniSyncHandler(BaseHTTPRequestHandler):
    server_version = "OmniSync/1.0"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------------
    @property
    def ctx(self) -> Context:
        return self.server.ctx  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _read_body(self) -> dict[str, Any] | None:
        length = int(self.headers.get("Content-Length") or "0" or 0)
        if length <= 0:
            return None
        raw = self.rfile.read(length)
        if not raw:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        return data

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _ok(self, data: Any, status: int = 200) -> None:
        self._send(status, {"code": 0, "data": data})

    def _err(self, status: int, message: str) -> None:
        self._send(status, {"code": status, "error": message})

    # ------------------------------------------------------------------
    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)
        mock_now = self.headers.get("X-Mock-Now")
        util.set_now(util.parse_dt(mock_now))
        try:
            body = self._read_body()
            status, payload = self._route(method, path, query, body)
            self._send(status, payload)
        except ApiError as exc:
            self._err(exc.status, exc.message)
        except store.ValidationError as exc:
            self._err(exc.status, exc.message)
        except KeyError as exc:
            self._err(404, f"资源不存在：{exc}")
        except Exception as exc:  # noqa: BLE001
            self._err(500, f"{type(exc).__name__}: {exc}")
        finally:
            util.set_now(None)

    # ------------------------------------------------------------------
    def _route(
        self, method: str, path: str, query: dict[str, list[str]], body: dict[str, Any] | None
    ) -> tuple[int, dict[str, Any]]:
        ctx = self.ctx
        conn = ctx.conn()

        if method == "GET" and path == "/api/health":
            return 200, {
                "code": 0,
                "data": {"ok": True, "role": ctx.role, "db_ready": True},
            }

        if path == "/api/config":
            if method == "GET":
                return 200, {"code": 0, "data": store.get_config(conn)}
            if method == "PUT":
                config = store.update_config(conn, body or {})
                return 200, {"code": 0, "data": config}

        if path == "/api/store-groups":
            if method == "GET":
                return 200, {"code": 0, "data": {"items": store.list_stores(conn)}}
            if method == "POST":
                item = store.create_store(conn, body or {}, ctx.now())
                return 200, {"code": 0, "data": item}

        match = re.fullmatch(r"/api/store-groups/([^/]+)", path)
        if match and method == "PATCH":
            item = store.patch_store(conn, urllib.parse.unquote(match.group(1)), body or {})
            return 200, {"code": 0, "data": item}

        if path == "/api/write-allowlist":
            if method == "GET":
                return 200, {"code": 0, "data": store.get_allowlist(conn)}
            if method == "PUT":
                data = store.set_allowlist(conn, body or {}, ctx.now())
                return 200, {"code": 0, "data": data}

        if method == "GET" and path == "/api/overview":
            return 200, {"code": 0, "data": jobs.build_overview(ctx)}

        if method == "POST" and path == "/api/overview/attention/ack":
            payload = body or {}
            ack_key = str(payload.get("ackKey") or "")
            ack_revision = str(payload.get("ackRevision") or "")
            if not ack_key or not ack_revision:
                raise ApiError(400, "ackKey 与 ackRevision 必填")
            try:
                data = jobs.ack_attention(ctx, ack_key, ack_revision)
            except KeyError:
                raise ApiError(404, f"告警不存在或版本已变化：{ack_key}")
            return 200, {"code": 0, "data": data}

        if method == "GET" and path == "/api/tasks":
            items = tasks.list_tasks(
                conn,
                type_=_single(query, "type"),
                status=_single(query, "status"),
                platform=_single(query, "platform"),
                barcode=_single(query, "barcode"),
                trigger=_single(query, "trigger"),
                limit=_int(_single(query, "limit"), 200),
            )
            return 200, {"code": 0, "data": {"items": items, "total": len(items)}}

        match = re.fullmatch(r"/api/tasks/([^/]+)/items", path)
        if match and method == "GET":
            task_id = urllib.parse.unquote(match.group(1))
            if tasks.get_task(conn, task_id) is None:
                raise ApiError(404, f"任务不存在：{task_id}")
            return 200, {"code": 0, "data": {"items": tasks.task_items(conn, task_id)}}

        match = re.fullmatch(r"/api/tasks/([^/]+)/retry", path)
        if match and method == "POST":
            task_id = urllib.parse.unquote(match.group(1))
            if tasks.get_task(conn, task_id) is None:
                raise ApiError(404, f"任务不存在：{task_id}")
            with ctx.lock:
                summary = recovery.retry_task(conn, ctx.gateway, task_id, ctx.now(), role=ctx.role)
            return 200, {"code": 0, "data": summary}

        if method == "GET" and path == "/api/write-ledger":
            return 200, {"code": 0, "data": {"items": ledger.list_ledger(conn)}}

        if method == "GET" and path == "/api/write-intents":
            return 200, {"code": 0, "data": {"items": ledger.list_intents(conn)}}

        match = re.fullmatch(r"/api/jobs/([^/]+)/(run|pause|resume)", path)
        if match:
            job_id = urllib.parse.unquote(match.group(1))
            action = match.group(2)
            if job_id not in jobs.JOB_IDS:
                raise ApiError(404, f"未知作业：{job_id}")
            if action == "run":
                payload = body or {}
                trigger = str(payload.get("trigger") or "manual")
                if trigger not in ("manual", "schedule"):
                    raise ApiError(400, "trigger 只能是 manual 或 schedule")
                force = bool(payload.get("force"))
                budget = payload.get("budget_sec")
                budget_val = None
                if budget is not None:
                    try:
                        budget_val = float(budget)
                    except (TypeError, ValueError):
                        raise ApiError(400, "budget_sec 必须是数字")
                result = jobs.run_job(
                    ctx, job_id, trigger=trigger, force=force, budget_sec=budget_val
                )
                if budget_val is not None:
                    result["budget_sec"] = budget_val
                return 200, {"code": 0, "data": result}
            enabled = action == "resume"
            data = jobs.set_enabled(ctx, job_id, enabled)
            return 200, {"code": 0, "data": data}

        raise ApiError(404, f"未知路由：{method} {path}")


def _single(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    if not values:
        return None
    value = str(values[0]).strip()
    return value or None


class OmniSyncServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], ctx: Context) -> None:
        super().__init__(addr, OmniSyncHandler)
        self.ctx = ctx


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> OmniSyncServer:
    """创建 HTTP 服务实例（含数据库初始化与平滑迁移）。"""
    from . import db

    effective_role = (role or "prod").strip().lower()
    conn = db.init_db(db_path)
    jobs.ensure_jobs(conn)
    ctx = Context(db_path, gateway_url, effective_role)

    # 启动即收敛任何异常中断遗留的在途状态（零双写、零丢单）
    try:
        recovery.recover_on_startup(conn, ctx.gateway, util.now_iso(), role=ctx.role)
    except Exception:
        pass

    return OmniSyncServer((host, int(port)), ctx)
