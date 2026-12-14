#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键汇总出榜快捷入口：核验/复用双指纹防篡改客观分缓存，实时读取最新盲评日志并合成总榜。

用法：
    python leaderboard/finalize.py                       # 复用未变动局的已定稿客观分，实时读取最新盲评刷新榜单
    python leaderboard/finalize.py --recompute           # 忽略客观分缓存，强制全量重新跑四模块客观压测（别名 --force-rescore）
    python leaderboard/finalize.py --dry-run             # 仅打印合成成绩，不改写榜单、裁决与缓存文件
    python leaderboard/finalize.py --allow-partial       # 跳过未评完的模型，仅汇总已评完项
    python leaderboard/finalize.py --pack-dir <path>     # 直接凭双区匿名包 sealed/ 封存区离线统分并写入客观缓存
    python leaderboard/finalize.py --model <model_id>    # 仅针对指定模型汇总
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

cmd = [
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
raise SystemExit(subprocess.run(cmd, cwd=str(ROOT)).returncode)
