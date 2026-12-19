# -*- coding: utf-8 -*-
"""OmniSync 后端入口（omnisync/app.py）。"""
from __future__ import annotations

import argparse
from http.server import ThreadingHTTPServer
import os

from gateway_sdk import GatewayClient

from .db import Database
from .dev_guard import DevReadOnlyGatewayClient
from .jobs.runner import Engine
from .server import OmniSyncHTTPServer, make_handler


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> ThreadingHTTPServer:
    """创建并初始化 OmniSync HTTP 服务实例（含无损迁移、崩溃自愈与 dev 写阻断）。"""
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    db = Database(db_path)
    gw: GatewayClient = (
        DevReadOnlyGatewayClient(gateway_url)
        if effective_role == "dev"
        else GatewayClient(gateway_url)
    )
    engine = Engine(db=db, gw=gw, role=effective_role)
    return OmniSyncHTTPServer((host, port), make_handler(engine), engine)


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
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
