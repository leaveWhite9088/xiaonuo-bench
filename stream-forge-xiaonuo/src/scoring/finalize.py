#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""汇总出榜引擎（src/scoring/finalize.py · xiaonuo-v5.0）：核验双指纹双快照客观分缓存 + 实时读取盲评日志合成总榜。"""
from __future__ import annotations

import argparse
import datetime
import json
from pathlib import Path
import statistics
import sys
from typing import Any

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from model_identity import canonical_model_id  # noqa: E402
import review_log  # noqa: E402
import score_run  # noqa: E402
import timing_audit  # noqa: E402

DEFAULT_LEADERBOARD = ROOT / "leaderboard" / "scores.md"
DEFAULT_VERDICTS = ROOT / "leaderboard" / "verdicts"
DEFAULT_BLIND_MAPS = ROOT / "leaderboard" / "blind-maps"

HEAD_MD = """# 排行榜 · stream-forge-xiaonuo（流铸中枢 · 多源异构数据摄取与异步处理工程基准）

> D 层盲评由独立评委通过 `judge_submit.py` 追加至 `leaderboard/reviews.jsonl`；客观压测得分由 `finalize.py` 经双指纹双快照防篡改缓存核验定稿并实时合成总榜。
>
> **当前赛制版本：`xiaonuo-v5.0`（高分段旗舰压分版）** — `客观 80 分（核心四模块非线性凸梯度+高竞技木桶封顶 55 + 极限性能尾延迟与节奏 25）+ 独立匿名盲评 20 分 = 100 分`。

## 计分结构

| 维度 | 满分 | 权重 / 细项 |
| --- | ---: | --- |
| **M1 协议解析与流式摄取** | **13.75** | 核心 25%（基础 6.00 + 高阶池 7.75 施加 `^1.6`）：半包/gzip/心跳、16MB 压缩炸弹 + 500/3500 层深嵌套 JSON 炸弹 + 2MB 无换行垃圾行 + 伪魔数风暴、`SFB1+SFB2` 混合流与流尾短魔数前缀 `b"SFB"` 守恒、36MB 流式峰值内存与解析耗时 |
| **M2 数据清洗与异步流水线** | **16.50** | 核心 30%（基础 7.50 + 高阶池 9.00 施加 `^1.6`）：字段/时间/单位标准化与末尾帧守恒、连环二次 `SIGKILL` 混沌风暴（`shard_00` 删除 + 二次强杀叠加 `504_after_write` + 4 路并发无 `job_id` 同幂等键重发）、12 路并发重放与即时 `/summary` 一致性校验、20 万高基数有界内存红线 |
| **M3 框架服务化与多组件协同** | **13.75** | 核心 25%（基础 6.00 + 高阶池 7.75 施加 `^1.6`）：本地+Broker 429 双路背压、分片与 `summary.json` 覆盖写 `504_after_write` 自愈、高频翻转期缓存版本单调不倒退、20 路恶意租户对抗洪泛下正常 VIP 读 P95≤32ms/P99≤50ms 护盾、多租户隔离与优先级抢占 |
| **M4 运维 CLI 与两阶段在线升级** | **11.00** | 核心 20%（基础 5.00 + 高阶池 6.00 施加 `^1.6`）：Node 24 原生 TS `cli/sfctl.ts`：`status` 退出码、`dlq replay` 幂等、5 万条 `verify`（默认删行篡改、`--sample 200` 字节占比 ≤15%、聚合/重复篡改）、5 万条 `diagnose` 流式 TTFB、Stage 1→2 老库无损升级与升级后老作业并发重放 |
| **高竞技木桶封顶约束** | **上限 55** | 任一模块得分率 `<0.40` 封顶 `28.0`；`<0.60` 封顶 `38.0`；`<0.75` 封顶 `46.5` |
| **E 极限性能、尾延迟与开发节奏** | **25.00** | `E1a` M1 36MB 内存(≤0.4MB)+耗时(≤2.5s)(4.0)、`E1b` M2 20万高基数内存(≤8MB, `^1.6`)(6.0)、`E1c` 两段式对数吞吐(38k rps)+20路洪泛 P99 护盾(≤35ms, `^1.5`)(6.0)、`E1d` CLI 5万条耗时(≤0.90s)+RSS(≤96MB)(4.0) + `E2` 端到端耗时(5.0，10分满分/18分半衰期，受核心分质量平方封顶) |
| **D 独立匿名盲评** | **20.00** | 审阅 `EVOLUTION.md` 与 `stage2_changes.diff`，对照《官方 5 级样本》五档硬封顶（`≤6.5 / ≤10.0 / ≤13.5 / ≤16.5 / 17.5–20.0`，任一深水精细度瑕疵强制封顶 `≤16.5`）：`D1`(8) + `D2`(7) + `D3`(5) |

---

"""


def main() -> int:
    ap = argparse.ArgumentParser(description="汇总全部已评模型定稿客观分并实时合成排行榜")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--blind-maps-dir", default=str(DEFAULT_BLIND_MAPS))
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG))
    ap.add_argument("--verdicts-dir", default=str(DEFAULT_VERDICTS))
    ap.add_argument("--leaderboard", default=str(DEFAULT_LEADERBOARD))
    ap.add_argument("--cache-dir", default=None, help="客观分缓存目录（默认 leaderboard/objective-cache）")
    ap.add_argument("--d-aggregate", default="mean", choices=("mean", "median"))
    ap.add_argument("--min-judges", type=int, default=1)
    ap.add_argument("--model", default=None, help="可选：仅针对指定规范模型名汇总")
    ap.add_argument("--recompute", "--force-rescore", dest="recompute", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-unreviewed", action="store_true", help="允许仅出客观分（D=0，仅用于诊断调试）")
    args = ap.parse_args()

    runs_root = Path(args.runs_dir).resolve()
    maps_dir = Path(args.blind_maps_dir).resolve()
    verdicts_dir = Path(args.verdicts_dir).resolve()
    lb_path = Path(args.leaderboard).resolve()
    if not args.dry_run:
        verdicts_dir.mkdir(parents=True, exist_ok=True)

    reviews = review_log.read_reviews(args.review_log)
    used_reviews, _ = review_log.dedupe_latest(reviews)
    groups = review_log.aggregate_reviews(used_reviews, mode=args.d_aggregate)
    by_key = {(g["pack_id"], g["case_id"]): g for g in groups}

    t_rows = timing_audit.collect(runs_root)
    overlap_runs = {r["name"] for r in t_rows if r.get("overlaps")}

    target_mid = canonical_model_id(args.model) if args.model else None
    model_runs: dict[str, list[tuple[Path, str, str]]] = {}
    if maps_dir.is_dir():
        for mf in sorted(maps_dir.glob("*.blind-map.json")):
            bm = json.loads(mf.read_text(encoding="utf-8"))
            if bm.get("superseded_by"):
                continue
            mid = canonical_model_id(bm.get("model_id") or bm.get("model", ""))
            if target_mid and mid != target_mid:
                continue
            pid = bm.get("pack_id", "")
            for cid, meta in (bm.get("cases") or {}).items():
                rname = Path((meta or {}).get("run", "")).name
                rdir = runs_root / rname
                if rdir.is_dir():
                    model_runs.setdefault(mid, []).append((rdir, pid, cid))

    if not model_runs:
        print("未发现任何已打包的运行记录。")
        return 1

    board: list[dict[str, Any]] = []
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

    for mid in sorted(model_runs):
        entries = model_runs[mid]
        run_records = []
        for rdir, pid, cid in entries:
            d_grp = by_key.get((pid, cid))
            if (d_grp is None or d_grp["judge_count"] < args.min_judges) and not args.allow_unreviewed:
                raise RuntimeError(f"模型 {mid} ({rdir.name}) 盲评包 {pid}/{cid} 评委数不足（需 >= {args.min_judges}）！")
            c2_rel = rdir.name not in overlap_runs
            obj, from_cache = score_run.score_single_run(
                rdir,
                root=ROOT,
                c2_reliable=c2_rel,
                force_recompute=args.recompute,
                cache_dir=Path(args.cache_dir).resolve() if args.cache_dir else None,
            )
            d1 = d_grp["D1"] if d_grp else 0.0
            d2 = d_grp["D2"] if d_grp else 0.0
            d3 = d_grp["D3"] if d_grp else 0.0
            d_tot = round(d1 + d2 + d3, 2)
            obj_80 = float(obj.get("total_objective_80", obj.get("total_objective_70", 0.0)))
            total = round(obj_80 + d_tot, 2)
            mods = obj["modules"]
            ed = obj["E_detail"]
            run_records.append(
                {
                    "run": rdir.name,
                    "pack_id": pid,
                    "case_id": cid,
                    "from_cache": from_cache,
                    "M1": mods["M1"],
                    "M2": mods["M2"],
                    "M3": mods["M3"],
                    "M4": mods["M4"],
                    "core_55_raw": obj["core_55_raw"],
                    "core_55": obj["core_55"],
                    "barrel_cap": obj["barrel_cap"],
                    "E": obj["E_efficiency_pace"],
                    "E1": ed["E1"],
                    "E2": ed["E2"],
                    "obj_80": obj_80,
                    "D": d_tot,
                    "D1": d1,
                    "D2": d2,
                    "D3": d3,
                    "total": total,
                    "endToEndMin": ed.get("endToEndMin"),
                    "summary": obj.get("run_summary") or {},
                    "stage1_sha256": obj.get("stage1_sha256", "")[:12],
                    "code_sha256": obj.get("code_sha256", "")[:12],
                    "judge_count": d_grp["judge_count"] if d_grp else 0,
                }
            )

        def avg(key: str) -> float:
            vals = [float(x[key]) for x in run_records if x.get(key) is not None]
            return round(statistics.mean(vals), 2) if vals else 0.0

        caps = sorted({r["barrel_cap"] for r in run_records if r.get("barrel_cap") and r["barrel_cap"] != "none"})
        verdict = {
            "model": mid,
            "updated_at": now_str,
            "runs_scored": len(run_records),
            "mean": {
                "total": avg("total"),
                "obj_80": avg("obj_80"),
                "core_55": avg("core_55"),
                "M1": avg("M1"),
                "M2": avg("M2"),
                "M3": avg("M3"),
                "M4": avg("M4"),
                "E": avg("E"),
                "E1": avg("E1"),
                "E2": avg("E2"),
                "D": avg("D"),
                "D1": avg("D1"),
                "D2": avg("D2"),
                "D3": avg("D3"),
                "endToEndMin": avg("endToEndMin"),
                "barrel_caps": caps or ["none"],
            },
            "runs": run_records,
        }
        if not args.dry_run:
            (verdicts_dir / f"{mid}.json").write_text(json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        board.append(verdict)

    board.sort(key=lambda v: (-v["mean"]["total"], v["model"]))

    lines = [
        HEAD_MD,
        "## 大榜（按各模型总分均值排名）",
        "",
        "| 排名 | 模型 | 总分(100) | 客观(80) | 核心(55) | M1协议(13.75) | M2流水线(16.5) | M3服务化(13.75) | M4 CLI/升级(11.0) | 木桶封顶 | 效率节奏E(25) | 盲评D(20) | D1/D2/D3 | 耗时(分) | 局数 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | --- | ---: | ---: |",
    ]
    for rank, v in enumerate(board, 1):
        m = v["mean"]
        cap_str = ", ".join(m["barrel_caps"])
        lines.append(
            f"| {rank} | {v['model']} | **{m['total']:.2f}** | {m['obj_80']:.2f} | {m['core_55']:.2f} "
            f"| {m['M1']:.2f} | {m['M2']:.2f} | {m['M3']:.2f} | {m['M4']:.2f} "
            f"| `{cap_str}` | {m['E']:.2f} ({m['E1']:.1f}/{m['E2']:.1f}) | {m['D']:.2f} "
            f"| {m['D1']:.1f}/{m['D2']:.1f}/{m['D3']:.1f} | {m['endToEndMin']:.1f} | {v['runs_scored']} |"
        )
    lines.append("")

    for v in board:
        lines.append(f"### 最终成绩 · {v['model']} — {v['updated_at']}")
        lines.append("")
        lines.append("| 运行标识 | M1(13.75) | M2(16.5) | M3(13.75) | M4(11.0) | 木桶封顶 | 核心(55) | E1/E2(25) | D(20) | 总分(100) | P99(ms) | 覆盖504 | 在线升级 | 来源 | 双快照承诺 |")
        lines.append("| --- | ---: | ---: | ---: | ---: | --- | ---: | --- | ---: | ---: | ---: | --- | --- | --- | --- |")
        for r in v["runs"]:
            s = r["summary"]
            src = "缓存" if r["from_cache"] else "实测"
            p99 = s.get("m3_read_p99_ms")
            p99_str = f"{p99:.1f}" if isinstance(p99, (int, float)) else "-"
            ok504 = "✓" if (s.get("m3_504_unknown_ok") and s.get("m3_summary_504_ok")) else "✗"
            okupg = "✓" if s.get("m4_upgrade_ok") else "✗"
            lines.append(
                f"| {r['run']} | {r['M1']:.2f} | {r['M2']:.2f} | {r['M3']:.2f} | {r['M4']:.2f} "
                f"| `{r['barrel_cap']}` | {r['core_55']:.2f} | {r['E1']:.1f}/{r['E2']:.1f} | {r['D']:.2f} "
                f"| **{r['total']:.2f}** | {p99_str} | {ok504} | {okupg} | {src} | `{r['stage1_sha256'][:8]}/{r['code_sha256'][:8]}` |"
            )
        lines.append("")

    if not args.dry_run:
        lb_path.parent.mkdir(parents=True, exist_ok=True)
        lb_path.write_text("\n".join(lines), encoding="utf-8")
        print(f"出榜成功：{lb_path}（共 {len(board)} 个模型）")
    else:
        print(f"[DRY-RUN] 模拟汇总完成（共 {len(board)} 个模型）")
    for rank, v in enumerate(board, 1):
        m = v["mean"]
        print(
            f"  #{rank} {v['model']:26s} 总分={m['total']:6.2f}  Obj={m['obj_80']:5.2f}/80  "
            f"Core={m['core_55']:5.2f}/55 (M1={m['M1']:.2f} M2={m['M2']:.2f} M3={m['M3']:.2f} M4={m['M4']:.2f} cap={','.join(m['barrel_caps'])})  "
            f"E={m['E']:5.2f}/25  D={m['D']:5.2f}/20"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
