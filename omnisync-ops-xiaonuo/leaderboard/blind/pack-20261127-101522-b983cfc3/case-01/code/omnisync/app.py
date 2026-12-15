# -*- coding: utf-8 -*-
"""OmniSync 后端入口：python -m omnisync.app --db <path> --gateway <url> --host --port

支持环境变量 OMNISYNC_DB_PATH / OMNISYNC_GATEWAY_URL / OMNISYNC_ROLE（命令行优先）。
启动时对老库执行无损平滑迁移并收敛异常中断遗留的在途状态。
"""
from __future__ import annotations

import argparse
import os
import sys

from .service import create_server


def main() -> int:
    ap = argparse.ArgumentParser(description="OmniSync Inventory Sync Backend")
    ap.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    ap.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "htt<REDACTED_PATH>"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("OMNISYNC_PORT", "8974")))
    ap.add_argument("--role", default=os.environ.get("OMNISYNC_ROLE", "prod"))
    args = ap.parse_args()

    srv = create_server(args.db, args.gateway, host=args.host, port=args.port, role=args.role)
    print(f"OmniSync backend listening on htt<REDACTED_PATH> "
          f"(db={args.db}, gateway={args.gateway}, role={args.role})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
