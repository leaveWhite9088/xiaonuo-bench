#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实时聚合中心评审日志中的 D 层盲评分（按归一化评委身份去重，同一评委按最新一条生效，不缓存盲评结果）。"""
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
    # 同一 (pack_id, case_id) 内，按评委归一化身份（含 judge_id 与非人工 judge_model）实时归并，
    # 命中任一指纹即视为同一评委并仅保留追加顺序中最新一条有效记录。
    grouped_buckets: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        pack_id = str(r["pack_id"]).strip()
        case_id = str(r["case_id"]).strip()
        judge_id = str(r.get("judge_id", "")).strip()
        judge_model = str(r.get("judge_model", "")).strip()
        id_keys = review_log.judge_identity_keys(judge_id, judge_model)
        if not id_keys:
            id_keys = {judge_id.lower()}

        buckets = grouped_buckets.setdefault((pack_id, case_id), [])
        matched = [b for b in buckets if b["keys"] & id_keys]
        if matched:
            merged_keys = set(id_keys)
            for b in matched:
                merged_keys |= b["keys"]
                buckets.remove(b)
            buckets.append({"keys": merged_keys, "latest": r})
        else:
            buckets.append({"keys": set(id_keys), "latest": r})

    merged = {}
    agg_fn = statistics.mean if aggregate == "mean" else statistics.median
    for (pack_id, case_id), buckets in sorted(grouped_buckets.items()):
        items = [b["latest"] for b in buckets]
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
    ap = argparse.ArgumentParser(description="汇总中心评审日志（按归一化评委身份取最新一条实时生效）")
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
