# -*- coding: utf-8 -*-
"""OmniSync 后端入口（``python -m omnisync.app``）。

启动参数（命令行优先级高于环境变量）：
    --db       SQLite 数据库路径（不存在则建表；已存在则**无损平滑迁移**）
    --gateway  三平台模拟网关基地址
    --host/--port  监听地址
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# 保证可以从包目录上 level 导入 gateway_sdk（标准库 only）
_PKG_PARENT = str(Path(__file__).resolve().parent.parent)
if _PKG_PARENT not in sys.path:
    sys.path.insert(0, _PKG_PARENT)

from omnisync.api import create_server  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="OmniSync Inventory Sync Backend")
    ap.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    ap.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "htt<REDACTED_PATH>"))
    ap.add_argument("--host", default=os.environ.get("OMNISYNC_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("OMNISYNC_PORT", "8974")))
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
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
