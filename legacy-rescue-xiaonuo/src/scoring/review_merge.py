#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实时聚合中心评审日志中的 D 层盲评分（同一评委同一案例按最新一条生效，不缓存盲评结果）。"""
import argparse
import json
from pathlib import Path
import statistics
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
import review_log  # noqa: E402


def merge_reviews(log_path: str | Path = review_log.DEFAULT_LOG, aggregate: str = "mean") -> dict:
    rows = review_log.read_reviews(log_path)
    # 同一 (pack_id, case_id, judge_id) 按追加顺序保留最新一条有效记录；
    # 中心日志保持只追加、不覆写历史行，此处实时归并计算各独立评委的有效分。
    latest_by_judge: dict[tuple[str, str], dict[str, dict]] = {}
    for r in rows:
        pack_id = str(r["pack_id"]).strip()
        case_id = str(r["case_id"]).strip()
        judge_id = str(r["judge_id"]).strip()
        latest_by_judge.setdefault((pack_id, case_id), {})[judge_id] = r

    merged = {}
    agg_fn = statistics.mean if aggregate == "mean" else statistics.median
    for (pack_id, case_id), judge_map in sorted(latest_by_judge.items()):
        items = list(judge_map.values())
        d1 = round(agg_fn([float(x["D1"]) for x in items]), 3)
        d2 = round(agg_fn([float(x["D2"]) for x in items]), 3)
        d3 = round(agg_fn([float(x["D3"]) for x in items]), 3)
        merged[f"{pack_id}/{case_id}"] = {
            "pack_id": pack_id,
            "case_id": case_id,
            "judge_count": len(items),
            "D1": d1,
            "D2": d2,
            "D3": d3,
            "D_total": round(d1 + d2 + d3, 3),
        }
    return {"aggregate": aggregate, "cases": merged}


def main() -> int:
    ap = argparse.ArgumentParser(description="汇总中心评审日志（按同评委最新一条实时生效）")
    ap.add_argument("--log", default=str(review_log.DEFAULT_LOG))
    ap.add_argument("--out", default=str(ROOT / "leaderboard" / "reviews.merged.json"))
    ap.add_argument("--aggregate", choices=("mean", "median"), default="mean")
    args = ap.parse_args()

    res = merge_reviews(args.log, aggregate=args.aggregate)
    Path(args.out).write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已聚合 {len(res['cases'])} 个盲评 case -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
