#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中心评审日志聚合预览工具（src/scoring/review_merge.py）。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import review_log  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default=str(review_log.DEFAULT_LOG))
    ap.add_argument("--out", default=None)
    ap.add_argument("--aggregate", default="mean", choices=("mean", "median"))
    args = ap.parse_args()
    rows = review_log.read_reviews(args.log)
    used, dups = review_log.dedupe_latest(rows)
    groups = review_log.aggregate_reviews(used, mode=args.aggregate)
    payload = {"total_records": len(rows), "superseded": dups, "groups": groups}
    txt = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(txt + "\n", encoding="utf-8")
    print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
