#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""汇总出榜引擎（src/scoring/finalize.py · xiaonuo-v5.0）：核验双指纹双快照客观分缓存 + 实时读取盲评日志合成总榜。"""
from __future__ import annotations

import argparse
import datetime
import json
from pathlib import Path
import shutil
import statistics
import sys
import tempfile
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
import objective_cache  # noqa: E402
import review_log  # noqa: E402
import score_run  # noqa: E402
import timing_audit  # noqa: E402

DEFAULT_LEADERBOARD = ROOT / "leaderboard" / "scores.md"
DEFAULT_VERDICTS = ROOT / "leaderboard" / "verdicts"
DEFAULT_BLIND = ROOT / "leaderboard" / "blind"
DEFAULT_BLIND_MAPS = ROOT / "leaderboard" / "blind-maps"
DEFAULT_OBJECTIVE_CACHE = ROOT / "leaderboard" / "objective-cache"

HEAD_MD = """# 排行榜 · stream-forge-xiaonuo（流铸中枢 · 多源异构数据摄取与异步处理工程基准）

> D 层盲评由独立评委通过 `judge_submit.py` 追加至 `leaderboard/reviews.jsonl`；客观压测得分由 `finalize.py` 经双指纹双快照防篡改缓存核验定稿并实时合成总榜。
>
> **当前赛制版本：`1.0.0`（高分段旗舰压分版）** — `客观 80 分（核心四模块非线性凸梯度+高竞技木桶封顶 55 + 极限性能尾延迟与节奏 25）+ 独立匿名盲评 20 分 = 100 分`。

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


def restore_run_dir_from_sealed(
    sealed_case_dir: Path,
    temp_root: Path,
    *,
    run_name: str,
    model_id: str,
    seq: int = 1,
) -> Path:
    """从匿名包封存区 sealed/cases/<case_id>/ 还原标准临时运行目录，用于离线独立压测与缓存命中。"""
    sc_dir = Path(sealed_case_dir).resolve()
    proto_src = sc_dir / "protocol.json"
    deliv_src = sc_dir / "deliverables"
    s1_src = deliv_src / "snapshots" / "stage1"
    ws_src = deliv_src / "workspace"
    if not proto_src.is_file() or not s1_src.is_dir() or not ws_src.is_dir():
        raise FileNotFoundError(
            f"封存区 {sc_dir} 缺少离线统分所需文件（需含 protocol.json、deliverables/snapshots/stage1/ 与 deliverables/workspace/）"
        )

    dst = temp_root / f"sealed_{seq:03d}" / run_name
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(s1_src, dst / "snapshots" / "stage1", dirs_exist_ok=True)
    shutil.copytree(ws_src, dst / "workspace", dirs_exist_ok=True)
    tu_src = sc_dir / "token_usage.json"
    if tu_src.is_file():
        shutil.copy2(tu_src, dst / "token_usage.json")

    proto = json.loads(proto_src.read_text(encoding="utf-8"))
    proto["run_name"] = run_name
    proto["model_id"] = model_id
    (dst / "protocol.json").write_text(json.dumps(proto, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return dst


def _try_read_objective_cache(
    run_dir: Path,
    *,
    root: Path,
    c2_reliable: bool,
    cache_root: Path,
) -> dict[str, Any] | None:
    """纯只读校验客观分缓存（用于 --dry-run，绝不写盘）。"""
    rdir = Path(run_dir).resolve()
    proto_path = rdir / "protocol.json"
    if not proto_path.is_file():
        raise FileNotFoundError(f"缺少 protocol.json：{rdir}")
    proto = json.loads(proto_path.read_text(encoding="utf-8"))
    if proto.get("status") != "packed" or not (proto.get("timing") or {}).get("end_iso"):
        raise RuntimeError(f"运行 {rdir.name} 尚未执行 judge_pack.py 冻结打包，拒绝定稿客观分！")

    services_sha = objective_cache.compute_services_sha256(root)
    if proto.get("services_sha256") and proto["services_sha256"] != services_sha:
        raise RuntimeError(f"运行 {rdir.name} 检测到官方只读组件 src/services/ 哈希与开局承诺不一致，拒绝计分！")

    scoring_hash = objective_cache.compute_scoring_hash(root)
    deliv_hash, s1_sha, ws_sha = objective_cache.compute_deliverables_hash(rdir)
    s1_meta = proto.get("stage1_snapshot") or {}
    if s1_meta.get("sha256") and s1_meta["sha256"] != s1_sha:
        raise RuntimeError(f"运行 {rdir.name} 的 Stage 1 归档快照在冻结后被篡改！")
    if proto.get("code_sha256") and proto["code_sha256"] != ws_sha:
        raise RuntimeError(f"运行 {rdir.name} 在冻结 t1 后篡改了沙盒代码！")

    cache_file = cache_root / f"{rdir.name}.json"
    score_path = rdir / "评分.json"
    for cand_path in (cache_file, score_path):
        if cand_path.is_file():
            try:
                cached = json.loads(cand_path.read_text(encoding="utf-8"))
                ok, _ = objective_cache.verify_objective_cache(
                    cached,
                    expected_stage1_sha256=s1_sha,
                    expected_code_sha256=ws_sha,
                    scoring_hash=scoring_hash,
                    deliverables_hash=deliv_hash,
                )
                if ok and bool(cached.get("c2_reliable")) == bool(c2_reliable):
                    return cached
            except Exception:
                pass
    return None


def _compute_overlap_runs(runs_root: Path, extra_run_dirs: list[Path]) -> set[str]:
    """综合 runs/ 目录与封存区还原目录计算同模型墙钟重叠集合。"""
    rows_by_name: dict[str, dict[str, Any]] = {}
    for row in timing_audit.collect(runs_root):
        rows_by_name[row["name"]] = {
            "name": row["name"],
            "model": row["model"],
            "start": row["start"],
            "end": row["end"],
        }
    for rdir in extra_run_dirs:
        if rdir.name in rows_by_name:
            continue
        for row in timing_audit.collect(rdir):
            rows_by_name[row["name"]] = {
                "name": row["name"],
                "model": row["model"],
                "start": row["start"],
                "end": row["end"],
            }
    rows = list(rows_by_name.values())
    overlaps: set[str] = set()
    for a in rows:
        for b in rows:
            if a is b or a["model"] != b["model"]:
                continue
            if max(a["start"], b["start"]) < min(a["end"], b["end"]):
                overlaps.add(a["name"])
    return overlaps


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="汇总全部已评模型定稿客观分并实时合成排行榜（支持凭封存区离线统分）")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--blind-dir", default=str(DEFAULT_BLIND))
    ap.add_argument("--blind-maps-dir", default=str(DEFAULT_BLIND_MAPS))
    ap.add_argument("--pack-dir", action="append", default=None, help="可选：指定一个或多个匿名包目录，直接凭封存区 sealed/ 离线统分")
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG))
    ap.add_argument("--verdicts-dir", default=str(DEFAULT_VERDICTS))
    ap.add_argument("--leaderboard", default=str(DEFAULT_LEADERBOARD))
    ap.add_argument(
        "--objective-cache-dir",
        "--cache-dir",
        dest="objective_cache_dir",
        default=str(DEFAULT_OBJECTIVE_CACHE),
        help="客观分缓存目录（默认 leaderboard/objective-cache）",
    )
    ap.add_argument("--d-aggregate", default="mean", choices=("mean", "median"))
    ap.add_argument("--min-judges", type=int, default=1)
    ap.add_argument("--model", default=None, help="可选：仅针对指定规范模型名汇总")
    ap.add_argument("--allow-partial", action="store_true", help="跳过未评完的批次/模型，仅汇总已评完项")
    ap.add_argument("--recompute", "--force-rescore", dest="recompute", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-unreviewed", action="store_true", help="允许仅出客观分（D=0，仅用于诊断调试）")
    args = ap.parse_args(argv)

    runs_root = Path(args.runs_dir).resolve()
    blind_root = Path(args.blind_dir).resolve()
    maps_dir = Path(args.blind_maps_dir).resolve()
    verdicts_dir = Path(args.verdicts_dir).resolve()
    lb_path = Path(args.leaderboard).resolve()
    cache_root = Path(args.objective_cache_dir).resolve()
    if not args.dry_run:
        verdicts_dir.mkdir(parents=True, exist_ok=True)

    reviews = review_log.read_reviews(args.review_log)
    used_reviews, _ = review_log.dedupe_latest(reviews)
    groups = review_log.aggregate_reviews(used_reviews, mode=args.d_aggregate)
    by_key = {(g["pack_id"], g["case_id"]): g for g in groups}

    target_mid = canonical_model_id(args.model) if args.model else None

    all_maps_by_pack: dict[str, dict[str, Any]] = {}
    active_maps: list[dict[str, Any]] = []
    if maps_dir.is_dir():
        for mf in sorted(maps_dir.glob("*.blind-map.json")):
            bm = json.loads(mf.read_text(encoding="utf-8"))
            pid = bm.get("pack_id", "")
            if pid:
                all_maps_by_pack[pid] = bm
            if not bm.get("superseded_by"):
                active_maps.append(bm)

    temp_ctx = tempfile.TemporaryDirectory(prefix="sf_finalize_sealed_")
    try:
        temp_root = Path(temp_ctx.name)
        restored_dirs: list[Path] = []
        restore_seq = 0
        # model_id -> list of (run_dir, pack_id, case_id, source_kind)
        model_runs: dict[str, list[tuple[Path, str, str, str]]] = {}

        if args.pack_dir:
            for p_str in args.pack_dir:
                pdir = Path(p_str).resolve()
                pack_json_path = pdir / "pack.json"
                if not pack_json_path.is_file():
                    raise FileNotFoundError(f"--pack-dir 缺少 pack.json：{pack_json_path}")
                pack_meta = json.loads(pack_json_path.read_text(encoding="utf-8"))
                pid = str(pack_meta.get("pack_id") or pdir.name).strip()
                bm = all_maps_by_pack.get(pid)
                if bm:
                    mid = canonical_model_id(bm.get("model_id") or bm.get("model", ""))
                    if target_mid and mid != target_mid:
                        continue
                    for cid, meta in (bm.get("cases") or {}).items():
                        rname = Path((meta or {}).get("run", "")).name
                        sealed_case = pdir / "sealed" / "cases" / cid
                        if (sealed_case / "protocol.json").is_file():
                            restore_seq += 1
                            rdir = restore_run_dir_from_sealed(
                                sealed_case, temp_root, run_name=rname, model_id=mid, seq=restore_seq
                            )
                            restored_dirs.append(rdir)
                            model_runs.setdefault(mid, []).append((rdir, pid, cid, "sealed"))
                        elif (runs_root / rname / "protocol.json").is_file():
                            model_runs.setdefault(mid, []).append((runs_root / rname, pid, cid, "runs"))
                        else:
                            raise FileNotFoundError(f"匿名包 {pid}/{cid} 既缺少 sealed/ 封存区，也找不到运行目录 runs/{rname}")
                else:
                    mid = target_mid or canonical_model_id(pid)
                    for c_item in (pack_meta.get("cases") or []):
                        cid = str((c_item or {}).get("case_id") or "").strip()
                        if not cid:
                            continue
                        rname = f"{pid}-{cid}"
                        sealed_case = pdir / "sealed" / "cases" / cid
                        if not (sealed_case / "protocol.json").is_file():
                            raise FileNotFoundError(f"匿名包 {pid}/{cid} 缺少 sealed/ 封存区，无法离线统分")
                        restore_seq += 1
                        rdir = restore_run_dir_from_sealed(
                            sealed_case, temp_root, run_name=rname, model_id=mid, seq=restore_seq
                        )
                        restored_dirs.append(rdir)
                        model_runs.setdefault(mid, []).append((rdir, pid, cid, "sealed"))
        else:
            for bm in active_maps:
                mid = canonical_model_id(bm.get("model_id") or bm.get("model", ""))
                if target_mid and mid != target_mid:
                    continue
                pid = bm.get("pack_id", "")
                for cid, meta in (bm.get("cases") or {}).items():
                    rname = Path((meta or {}).get("run", "")).name
                    rdir = runs_root / rname
                    if rdir.is_dir() and (rdir / "protocol.json").is_file():
                        model_runs.setdefault(mid, []).append((rdir, pid, cid, "runs"))
                    else:
                        sealed_case = blind_root / pid / "sealed" / "cases" / cid
                        if (sealed_case / "protocol.json").is_file():
                            restore_seq += 1
                            restored = restore_run_dir_from_sealed(
                                sealed_case, temp_root, run_name=rname, model_id=mid, seq=restore_seq
                            )
                            restored_dirs.append(restored)
                            model_runs.setdefault(mid, []).append((restored, pid, cid, "sealed"))

        if not model_runs:
            print("未发现任何已打包的运行记录。")
            return 1

        overlap_runs = _compute_overlap_runs(runs_root, restored_dirs)
        board: list[dict[str, Any]] = []
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        dry_run_cache_dir = temp_root / "dry_run_cache"

        for mid in sorted(model_runs):
            entries = model_runs[mid]
            incomplete_msg: str | None = None
            if not args.allow_unreviewed:
                for rdir, pid, cid, _src in entries:
                    d_grp = by_key.get((pid, cid))
                    j_cnt = d_grp["judge_count"] if d_grp else 0
                    if j_cnt < args.min_judges:
                        incomplete_msg = (
                            f"模型 {mid} ({rdir.name}) 盲评包 {pid}/{cid} 评委数不足（当前 {j_cnt} < {args.min_judges}）！"
                        )
                        break
            if incomplete_msg:
                if args.allow_partial:
                    print(f"[跳过] {incomplete_msg}")
                    continue
                raise RuntimeError(incomplete_msg)

            run_records = []
            for rdir, pid, cid, src_kind in entries:
                d_grp = by_key.get((pid, cid))
                c2_rel = rdir.name not in overlap_runs
                if args.dry_run:
                    cached_obj = None
                    if not args.recompute:
                        cached_obj = _try_read_objective_cache(
                            rdir,
                            root=ROOT,
                            c2_reliable=c2_rel,
                            cache_root=cache_root,
                        )
                    if cached_obj is not None:
                        obj, from_cache = cached_obj, True
                    else:
                        if src_kind == "sealed":
                            score_target = rdir
                        else:
                            restore_seq += 1
                            score_target = temp_root / f"dry_{restore_seq:03d}" / rdir.name
                            shutil.copytree(rdir, score_target)
                        obj, from_cache = score_run.score_single_run(
                            score_target,
                            root=ROOT,
                            c2_reliable=c2_rel,
                            force_recompute=args.recompute,
                            cache_dir=dry_run_cache_dir,
                        )
                else:
                    obj, from_cache = score_run.score_single_run(
                        rdir,
                        root=ROOT,
                        c2_reliable=c2_rel,
                        force_recompute=args.recompute,
                        cache_dir=cache_root,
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
                        "source_kind": src_kind,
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

        if not board:
            print("未发现满足条件的已评模型，无法生成排行榜。")
            return 1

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
            cache_tag = "缓存" if all(r["from_cache"] for r in v["runs"]) else "实测"
            print(
                f"  #{rank} {v['model']:26s} 总分={m['total']:6.2f}  Obj={m['obj_80']:5.2f}/80  "
                f"Core={m['core_55']:5.2f}/55 (M1={m['M1']:.2f} M2={m['M2']:.2f} M3={m['M3']:.2f} M4={m['M4']:.2f} cap={','.join(m['barrel_caps'])})  "
                f"E={m['E']:5.2f}/25  D={m['D']:5.2f}/20  [{cache_tag}]"
            )
        return 0
    finally:
        temp_ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
