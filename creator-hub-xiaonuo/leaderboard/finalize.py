#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键出榜快捷入口：对 leaderboard/blind-maps/ 下发现的全部已盲评模型运行 src/scoring/finalize.py。

用法：
    python leaderboard/finalize.py                            # 全部模型出榜（优先命中 leaderboard/objective-cache/）
    python leaderboard/finalize.py --dry-run                  # 只打印成绩表，不改写 scores.md、verdicts 与缓存
    python leaderboard/finalize.py --model Demo               # 只汇总指定模型
    python leaderboard/finalize.py --pack-dir <匿名包目录>    # 直接凭双区匿名包 sealed/ 离线统分
    python leaderboard/finalize.py --recompute                # 忽略缓存强制重跑无头浏览器客观评测
    其他参数（--allow-partial / --d-aggregate median / --min-judges / --objective-cache-dir 等）原样转发。
"""
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

args = [
    sys.executable,
    str(ROOT / "src" / "scoring" / "finalize.py"),
    "--review-log",
    str(ROOT / "leaderboard" / "reviews.jsonl"),
    "--d-aggregate",
    "mean",
    "--min-judges",
    "1",
    *sys.argv[1:],
]
raise SystemExit(subprocess.run(args, cwd=str(ROOT)).returncode)
