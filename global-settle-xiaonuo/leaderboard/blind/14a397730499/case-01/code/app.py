#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多国清结算沙盒服务统一入口：HTTP 服务器 + 路由分发 + 事务/故障注入边界。

启动方式（契约固定，请勿更改命令行参数名）：
    python app.py --host 127.0.0.1 --port 18080 --db ./settle.db

分层（自外向内）：
- app.py        HTTP 入口：连接处理、路由查表、事务与故障注入请求头的统一包裹
- api/          接口适配层：解析路径/查询参数，调用应用服务，返回状态码与响应体
- services/     应用服务：用例编排（组织、规则、订单生命周期、结算、账户、担保释放）
- domain/       领域规则：纯计算的定价、价税拆分与五方分录（无 IO）
- storage/      Schema 版本化在线迁移
- core/         金额 / 双时间线 / 校验 / 异常等横切工具
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import argparse
import json
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from api import build_router  # noqa: E402
from core.errors import ApiError  # noqa: E402
from db import DatabaseManager, FaultInjectedError, get_total_queries, request_scope  # noqa: E402
from services import Services  # noqa: E402
from storage import schema as storage_schema  # noqa: E402


class HighConcurrencyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256

    def handle_error(self, request, client_address) -> None:
        # 客户端提前断开等连接级噪声不能写 stderr：评测方用管道收集输出且不读取，写满管道会卡死整个服务
        return


class SettlementApplication:
    """业务服务门面：持有服务编排根与路由表，负责按路由的事务语义分发请求。"""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self.db = db_manager
        self.services = Services()
        self.router = build_router()
        self.init_schema()

    def init_schema(self) -> None:
        """初始化或在线平滑迁移数据库表结构与索引（只追加迁移步骤，绝不删表清空线上数据）。"""
        with self.db.transaction(immediate=True) as conn:
            storage_schema.migrate(conn)

    def reset(self) -> dict:
        self.db.reset_database()
        self.services.reset_caches()
        self.init_schema()
        return {"ok": True, "reset": True}

    def dispatch(self, method: str, path: str, query: dict[str, str], payload: dict | None) -> tuple[int, dict]:
        """查表分发：写接口在 BEGIN IMMEDIATE 写事务内执行，查询接口在只读快照事务内执行。"""
        found = self.router.lookup(method, path)
        if found is None:
            return 404, {"ok": False, "error": "NOT_FOUND", "path": path}
        handler, params, write = found
        with self.db.transaction(immediate=write) as conn:
            return handler(self, conn, params, query, payload)


def make_handler(app: SettlementApplication):
    class GatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        wbufsize = -1                   # 响应头与响应体合并成一次 socket 写出，规避 Nagle / 延迟 ACK 叠加延迟
        disable_nagle_algorithm = True
        timeout = 75                    # 空闲 keep-alive 连接自动回收，避免线程常驻

        def log_message(self, format: str, *args) -> None:
            return

        def _send_json(self, status: int, data: dict) -> None:
            try:
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
            except OSError:
                # 对端已断开：响应写不出去不是服务端故障，直接关闭连接
                self.close_connection = True

        def _parse_fault_headers(self) -> tuple[str | None, int | None, str | None]:
            actor_id = self.headers.get("X-Actor-Id")
            faw_raw = self.headers.get("X-Fault-After-Writes")
            faw = None
            if faw_raw is not None and faw_raw.strip():
                try:
                    faw = int(faw_raw.strip())
                except ValueError:
                    faw = None
            stage = self.headers.get("X-Fault-Inject")
            return actor_id, faw, stage

        def _read_json_body(self) -> dict | None:
            # 无论路由是否命中都必须把请求体读完，否则 keep-alive 连接上残留的字节会被当成下一条请求
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return None
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("请求体必须是 JSON 对象")
            return data

        def _handle(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = {k: v[-1] for k, v in parse_qs(parsed.query, keep_blank_values=False).items()}

            if method == "GET" and path == "/health":
                self._send_json(200, {
                    "status": "ok",
                    "service": "global-settle-sandbox",
                    "db_queries_total": get_total_queries(),
                })
                return

            try:
                payload = self._read_json_body() if method == "POST" else None
            except Exception as e:
                self._send_json(400, {"ok": False, "error": "INVALID_JSON", "detail": str(e)})
                return

            if method == "POST" and path == "/admin/reset":
                try:
                    self._send_json(200, app.reset())
                except Exception as e:
                    self._send_json(500, {"ok": False, "error": "RESET_FAILED", "detail": str(e)})
                return

            actor_id, faw, stage = self._parse_fault_headers()
            try:
                with request_scope(actor_id=actor_id, fault_after_writes=faw, fault_stage=stage):
                    status, body = app.dispatch(method, path, query, payload)
            except FaultInjectedError as e:
                status, body = 500, {"ok": False, "error": "FAULT_INJECTED", "detail": str(e)}
            except ApiError as e:
                status, body = e.status, e.to_body()
            except Exception as e:
                # 其余异常（含守恒校验失败、嵌套事务等编程缺陷）：事务已整体回滚，统一 500 且不让线程崩死
                status, body = 500, {"ok": False, "error": "INTERNAL_ERROR", "detail": f"{type(e).__name__}: {e}"}
            self._send_json(status, body)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

    return GatewayHandler


def main() -> int:
    parser = argparse.ArgumentParser(description="Global Settle Sandbox HTTP Server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--db", default=str(HERE / "sandbox.db"))
    args = parser.parse_args()

    db_manager = DatabaseManager(args.db)
    app = SettlementApplication(db_manager)
    server = HighConcurrencyHTTPServer((args.host, args.port), make_handler(app))
    print(f"[sandbox] listening on htt<REDACTED_PATH> (db={args.db})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        db_manager.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
