#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务入口（初始骨架，请按 CONTRACT.md 实现）。"""
from __future__ import annotations

import argparse
import sys


def main() -> int:
    ap = argparse.ArgumentParser(description="StreamForge Hub Server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--broker-url", required=True)
    ap.add_argument("--cache-url", required=True)
    ap.add_argument("--objectstore-url", required=True)
    ap.add_argument("--bucket", default="streamforge")
    ap.add_argument("--max-concurrency", type=int, default=4)
    ap.add_argument("--queue-capacity", type=int, default=16)
    ap.parse_args()
    print("尚未实现 streamforge.server，请按 CONTRACT.md 完成模块三服务化实现。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
