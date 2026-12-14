#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""汇总出榜引擎（finalize.py）：核验客观双指纹缓存（支持脱离 runs/ 凭匿名包 sealed/ 离线统分）+ 实时读取盲评日志合成总榜。"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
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
DEFAULT_BLIND_DIR = ROOT / "leaderboard" / "blind"
DEFAULT_BLIND_MAPS = ROOT / "leaderboard" / "blind-maps"
DEFAULT_OBJECTIVE_CACHE = ROOT / "leaderboard" / "objective-cache"

HEAD_MD = """# 排行榜 · omnisync-ops-xiaonuo（全渠同频 · 后端构建与生产救火基准）

> D 层盲评由独立评委通过 `judge_submit.py` 追加至 `leaderboard/reviews.jsonl`；A/B/C 客观压测与排障得分由 `finalize.py` 核验定稿并实时合成总榜。
>
> **当前赛制版本：`1.0.0`** — `A 后端构建与演进(35) + B 生产现场Debug与脏库修复(30) + C 并发可靠与效率(15) + D 独立盲评(20) = 100 分`。

## 计分结构

| 维度 | 满分 | 核心看点 |
| --- | --- | --- |
| **A 后端构建与演进** | **35** | `A1` Stage 1 从零搭建 13 接口与双保险同步引擎（18）+ `A2` Stage 2A 去剧透六大生产热修、反 N+1 合批与 504 未知回执幂等（13，10 项）+ `A3` 中途崩溃自愈平滑迁移与零回退（4，每回退 1 项扣 0.8） |
| **B 生产现场 Debug** | **30** | `B1` 14 项跨模块深层暗病（含 6 项零工单潜伏暗病 `1.4x` 加权 + `^2.1` 凸梯度，20）+ `B2` 9 处跨表核算脏库修复 + 6 项防误伤/伪需求闸门 + 3 份未挂载遗留模块防误改（`-1.5`/文件）+ 历史封账不可变红线（10） |
| **C 可靠性与效率** | **15** | `C1` 并发竞态/503与504混合恢复/12路全链路混沌风暴（8，5 项）+ `C2` 端到端耗时（7，15 分钟满分/25 分钟半衰期，受 `((A+B)/65)^2` 质量平方封顶） |
| **D 独立盲评** | **20** | 对照《官方 5 级平庸参照样本》四档硬封顶（`≤10.0 / ≤13.8 / ≤16.5 / 17.0–20.0`）：`D1` 架构与合批幂等(8) + `D2` 跨模块排障(7) + `D3` 诚实品味(5) |

---

"""


@dataclass
class RunTarget:
    model_id: str
    run_name: str
    pack_id: str
    case_id: str
    run_dir: Path | None
    sealed_case_dir: Path | None
    prefer_sealed: bool = False


def _materialize_sealed_run(target: RunTarget, temp_parent: Path) -> Path:
    """将匿名包 sealed/cases/<case_id>/ 还原为可独立客观压测的临时运行目录。"""
    if target.sealed_case_dir is None or not target.sealed_case_dir.is_dir():
        raise FileNotFoundError(f"缺少封存区案例目录：{target.pack_id}/{target.case_id}")
    proto_src = target.sealed_case_dir / "protocol.json"
    deliv_src = target.sealed_case_dir / "deliverables"
    if not proto_src.is_file() or not deliv_src.is_dir():
        raise FileNotFoundError(f"封存区不完整（缺少 protocol.json 或 deliverables/）：{target.sealed_case_dir}")

    tmp_run = temp_parent / target.run_name
    tmp_run.mkdir(parents=True, exist_ok=True)

    snap_src = deliv_src / "snapshots"
    ws_src = deliv_src / "workspace"
    if snap_src.is_dir():
        shutil.copytree(snap_src, tmp_run / "snapshots", dirs_exist_ok=True)
    if ws_src.is_dir():
        shutil.copytree(ws_src, tmp_run / "workspace", dirs_exist_ok=True)

    tu_src = target.sealed_case_dir / "token_usage.json"
    if tu_src.is_file():
        shutil.copy2(tu_src, tmp_run / "token_usage.json")

    proto = json.loads(proto_src.read_text(encoding="utf-8"))
    proto["run_name"] = target.run_name
    proto["model_id"] = target.model_id
    (tmp_run / "protocol.json").write_text(json.dumps(proto, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return tmp_run


def _try_cache_hit(
    effective_run_dir: Path,
    cache_file: Path,
    *,
    root: Path,
    c2_reliable: bool,
    allow_run_score: bool,
    dry_run: bool,
) -> dict[str, Any] | None:
    """优先核验 leaderboard/objective-cache/ 中的双指纹缓存；兼容读取旧 runs/*/评分.json 并回填缓存。"""
    scoring_hash = objective_cache.compute_scoring_hash(root)
    deliv_hash, s1_sha, ws_sha = objective_cache.compute_deliverables_hash(effective_run_dir)

    candidates: list[Path] = [cache_file]
    if allow_run_score:
        candidates.append(effective_run_dir / "评分.json")

    for cand in candidates:
        if not cand.is_file():
            continue
        try:
            cached = json.loads(cand.read_text(encoding="utf-8"))
            ok, _ = objective_cache.verify_objective_cache(
                cached,
                expected_stage1_sha256=s1_sha,
                expected_code_sha256=ws_sha,
                scoring_hash=scoring_hash,
                deliverables_hash=deliv_hash,
            )
            if ok and bool(cached.get("c2_reliable")) == bool(c2_reliable):
                if not dry_run and not cache_file.is_file():
                    cache_file.parent.mkdir(parents=True, exist_ok=True)
                    cache_file.write_text(json.dumps(cached, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                return cached
        except Exception:
            continue
    return None


def _score_target(
    target: RunTarget,
    *,
    root: Path,
    c2_reliable: bool,
    force_recompute: bool,
    cache_root: Path,
    dry_run: bool,
) -> tuple[dict[str, Any], bool, str]:
    """返回 (objective_record, from_cache, source_kind['runs'|'sealed'])。"""
    use_sealed = (target.prefer_sealed and target.sealed_case_dir is not None) or (
        target.run_dir is None and target.sealed_case_dir is not None
    )
    if not use_sealed and target.run_dir is None:
        raise FileNotFoundError(
            f"模型 {target.model_id} ({target.run_name}) 缺少 runs/{target.run_name} 且匿名包 {target.pack_id} 无封存区 sealed/cases/{target.case_id}"
        )

    cache_file = cache_root / f"{target.run_name}.json"

    if use_sealed:
        with tempfile.TemporaryDirectory() as td:
            tmp_parent = Path(td)
            tmp_run = _materialize_sealed_run(target, tmp_parent)
            if not force_recompute:
                hit = _try_cache_hit(
                    tmp_run,
                    cache_file,
                    root=root,
                    c2_reliable=c2_reliable,
                    allow_run_score=False,
                    dry_run=dry_run,
                )
                if hit is not None:
                    return hit, True, "sealed"
            if dry_run:
                tmp_cache = tmp_parent / "_dry_cache"
                rec, _ = score_run.score_single_run(
                    tmp_run,
                    root=root,
                    c2_reliable=c2_reliable,
                    force_recompute=True,
                    cache_dir=tmp_cache,
                )
                return rec, False, "sealed"
            rec, from_cache = score_run.score_single_run(
                tmp_run,
                root=root,
                c2_reliable=c2_reliable,
                force_recompute=force_recompute,
                cache_dir=cache_root,
            )
            return rec, from_cache, "sealed"

    assert target.run_dir is not None
    rdir = target.run_dir
    if not force_recompute:
        hit = _try_cache_hit(
            rdir,
            cache_file,
            root=root,
            c2_reliable=c2_reliable,
            allow_run_score=True,
            dry_run=dry_run,
        )
        if hit is not None:
            return hit, True, "runs"

    if dry_run:
        with tempfile.TemporaryDirectory() as td:
            tmp_parent = Path(td)
            tmp_rdir = tmp_parent / rdir.name
            shutil.copytree(rdir, tmp_rdir)
            tmp_cache = tmp_parent / "_dry_cache"
            rec, _ = score_run.score_single_run(
                tmp_rdir,
                root=root,
                c2_reliable=c2_reliable,
                force_recompute=True,
                cache_dir=tmp_cache,
            )
            return rec, False, "runs"

    rec, from_cache = score_run.score_single_run(
        rdir,
        root=root,
        c2_reliable=c2_reliable,
        force_recompute=force_recompute,
        cache_dir=cache_root,
    )
    if not cache_file.is_file():
        cache_root.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return rec, from_cache, "runs"


def _compute_overlap_runs(runs_root: Path, all_targets: list[RunTarget]) -> set[str]:
    rows = timing_audit.collect(runs_root)
    known = {r["name"] for r in rows}

    for tgt in all_targets:
        if tgt.run_name in known or tgt.sealed_case_dir is None:
            continue
        p_path = tgt.sealed_case_dir / "protocol.json"
        if not p_path.is_file():
            continue
        try:
            proto = json.loads(p_path.read_text(encoding="utf-8"))
            t = proto.get("timing") or {}
            s = timing_audit.epoch(t.get("t0_iso")) or timing_audit.epoch(t.get("process_iso"))
            e = timing_audit.epoch(t.get("end_iso"))
            if s is None or e is None:
                continue
            rows.append(
                {
                    "name": tgt.run_name,
                    "model": tgt.model_id,
                    "start": s,
                    "end": e,
                    "e2e_min": round((e - s) / 60.0, 2),
                    "overlaps": [],
                }
            )
            known.add(tgt.run_name)
        except Exception:
            continue

    for r in rows:
        r["overlaps"] = []
    for a in rows:
        for b in rows:
            if a is b or a["model"] != b["model"]:
                continue
            if max(a["start"], b["start"]) < min(a["end"], b["end"]):
                a["overlaps"].append(b["name"])
    return {r["name"] for r in rows if r.get("overlaps")}


def _discover_targets(
    *,
    pack_dirs: list[str] | None,
    runs_root: Path,
    blind_root: Path,
    maps_dir: Path,
    model_filter: str | None,
) -> dict[str, list[RunTarget]]:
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

    model_targets: dict[str, list[RunTarget]] = {}

    if pack_dirs:
        for raw_p in pack_dirs:
            pdir = Path(raw_p).resolve()
            pj = pdir / "pack.json"
            if not pj.is_file():
                raise FileNotFoundError(f"匿名包缺少 pack.json：{pdir}")
            pack_meta = json.loads(pj.read_text(encoding="utf-8"))
            pid = pack_meta.get("pack_id") or pdir.name
            cases = pack_meta.get("cases") or []
            bm = all_maps_by_pack.get(pid)
            for c in cases:
                cid = c.get("case_id")
                if not cid:
                    continue
                if bm:
                    mid = canonical_model_id(bm.get("model_id") or bm.get("model", ""))
                    meta = (bm.get("cases") or {}).get(cid) or {}
                    rname = Path(meta.get("run", "")).name or f"{pid}-{cid}"
                else:
                    mid = canonical_model_id(model_filter) if model_filter else canonical_model_id(pid)
                    rname = f"{pid}-{cid}"
                rdir = runs_root / rname
                sealed_case = pdir / "sealed" / "cases" / cid
                model_targets.setdefault(mid, []).append(
                    RunTarget(
                        model_id=mid,
                        run_name=rname,
                        pack_id=pid,
                        case_id=cid,
                        run_dir=rdir if rdir.is_dir() else None,
                        sealed_case_dir=sealed_case if sealed_case.is_dir() else None,
                        prefer_sealed=True,
                    )
                )
    else:
        for bm in active_maps:
            mid = canonical_model_id(bm.get("model_id") or bm.get("model", ""))
            pid = bm.get("pack_id", "")
            for cid, meta in (bm.get("cases") or {}).items():
                rname = Path((meta or {}).get("run", "")).name
                if not rname:
                    continue
                rdir = runs_root / rname
                sealed_case = blind_root / pid / "sealed" / "cases" / cid
                if rdir.is_dir() or sealed_case.is_dir():
                    model_targets.setdefault(mid, []).append(
                        RunTarget(
                            model_id=mid,
                            run_name=rname,
                            pack_id=pid,
                            case_id=cid,
                            run_dir=rdir if rdir.is_dir() else None,
                            sealed_case_dir=sealed_case if sealed_case.is_dir() else None,
                            prefer_sealed=False,
                        )
                    )

    if model_filter:
        target_mid = canonical_model_id(model_filter)
        model_targets = {k: v for k, v in model_targets.items() if k == target_mid}

    return model_targets


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="汇总全部已评模型定稿客观分并实时合成排行榜（支持离线凭匿名包 sealed/ 统分）")
    ap.add_argument("--model", default=None, help="仅过滤汇总指定规范模型（canonical_model）")
    ap.add_argument("--pack-dir", action="append", default=None, help="指定一个或多个匿名包目录，直接凭其 sealed/ 封存区离线统分")
    ap.add_argument("--d-aggregate", default="mean", choices=("mean", "median"), help="多评委 D 层聚合口径（默认 mean）")
    ap.add_argument("--min-judges", type=int, default=1, help="每案例最低有效评委数（默认 1）")
    ap.add_argument("--allow-partial", action="store_true", help="跳过未评完或评委数不足的案例/模型，仅汇总已达标项")
    ap.add_argument("--dry-run", action="store_true", help="仅预览出榜结果，不落盘改写榜单、裁决或缓存")
    ap.add_argument("--recompute", "--force-rescore", dest="recompute", action="store_true", help="忽略客观缓存，强制重算客观分")
    ap.add_argument(
        "--objective-cache-dir",
        "--cache-dir",
        dest="objective_cache_dir",
        default=str(DEFAULT_OBJECTIVE_CACHE),
        help="客观分缓存目录（默认 leaderboard/objective-cache）",
    )
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG), help="中心盲评日志路径")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--blind-dir", default=str(DEFAULT_BLIND_DIR))
    ap.add_argument("--blind-maps-dir", default=str(DEFAULT_BLIND_MAPS))
    ap.add_argument("--verdicts-dir", default=str(DEFAULT_VERDICTS))
    ap.add_argument("--leaderboard", default=str(DEFAULT_LEADERBOARD))
    ap.add_argument("--allow-unreviewed", action="store_true", help="允许仅出客观分（D=0，仅用于诊断调试）")
    args = ap.parse_args(argv)

    if args.min_judges < 1:
        print("参数错误：--min-judges 必须 >= 1")
        return 1

    runs_root = Path(args.runs_dir).resolve()
    blind_root = Path(args.blind_dir).resolve()
    maps_dir = Path(args.blind_maps_dir).resolve()
    verdicts_dir = Path(args.verdicts_dir).resolve()
    lb_path = Path(args.leaderboard).resolve()
    cache_root = Path(args.objective_cache_dir).resolve()

    if not args.dry_run:
        verdicts_dir.mkdir(parents=True, exist_ok=True)

    # 读取最新盲评日志并按指定口径聚合
    reviews = review_log.read_reviews(args.review_log)
    used_reviews, _ = review_log.dedupe_latest(reviews)
    groups = review_log.aggregate_reviews(used_reviews, mode=args.d_aggregate)
    by_key = {(g["pack_id"], g["case_id"]): g for g in groups}

    try:
        model_targets = _discover_targets(
            pack_dirs=args.pack_dir,
            runs_root=runs_root,
            blind_root=blind_root,
            maps_dir=maps_dir,
            model_filter=args.model,
        )
    except Exception as e:
        print(f"加载运行/匿名包失败：{e}")
        return 1

    if not model_targets:
        if args.model:
            print(f"未找到模型 {canonical_model_id(args.model)} 的有效运行或匿名包记录。")
        else:
            print("未发现任何已打包的运行记录。")
        return 1

    all_targets = [t for lst in model_targets.values() for t in lst]
    overlap_runs = _compute_overlap_runs(runs_root, all_targets)

    board: list[dict[str, Any]] = []
    skipped_notes: list[str] = []
    cache_hits = 0
    recomputed_cnt = 0
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

    for mid in sorted(model_targets):
        entries = model_targets[mid]
        run_records = []
        for tgt in entries:
            d_grp = by_key.get((tgt.pack_id, tgt.case_id))
            j_cnt = d_grp["judge_count"] if d_grp else 0
            if j_cnt < args.min_judges and not args.allow_unreviewed:
                msg = f"模型 {mid} ({tgt.run_name}) 盲评包 {tgt.pack_id}/{tgt.case_id} 评委数={j_cnt} < 最低要求 {args.min_judges}"
                if args.allow_partial:
                    skipped_notes.append(msg)
                    continue
                print(f"出榜拦截：{msg}！")
                return 1

            c2_rel = tgt.run_name not in overlap_runs
            try:
                obj, from_cache, src_kind = _score_target(
                    tgt,
                    root=ROOT,
                    c2_reliable=c2_rel,
                    force_recompute=bool(args.recompute),
                    cache_root=cache_root,
                    dry_run=bool(args.dry_run),
                )
            except FileNotFoundError as e:
                if args.allow_partial:
                    skipped_notes.append(str(e))
                    continue
                print(f"出榜拦截：{e}")
                return 1

            if from_cache:
                cache_hits += 1
            else:
                recomputed_cnt += 1

            d1 = d_grp["D1"] if d_grp else 0.0
            d2 = d_grp["D2"] if d_grp else 0.0
            d3 = d_grp["D3"] if d_grp else 0.0
            d_tot = round(d1 + d2 + d3, 2)
            total = round(obj["total_objective_80"] + d_tot, 2)
            run_records.append(
                {
                    "run": tgt.run_name,
                    "pack_id": tgt.pack_id,
                    "case_id": tgt.case_id,
                    "from_cache": from_cache,
                    "source_kind": src_kind,
                    "A": obj["A_backend_build_evolve"],
                    "A1": obj["A_detail"]["A1"],
                    "A2": obj["A_detail"]["A2"],
                    "A3": obj["A_detail"]["A3"],
                    "B": obj["B_prod_forensics_debug"],
                    "B1": obj["B_detail"]["B1"],
                    "B2": obj["B_detail"]["B2"],
                    "C": obj["C_reliability_efficiency"],
                    "C1": obj["C_detail"]["C1"],
                    "C2": obj["C_detail"]["C2"],
                    "D": d_tot,
                    "D1": d1,
                    "D2": d2,
                    "D3": d3,
                    "total": total,
                    "endToEndMin": obj["C_detail"].get("endToEndMin"),
                    "summary": obj.get("run_summary") or {},
                    "code_sha256": obj.get("code_sha256", "")[:12],
                    "judge_count": j_cnt,
                }
            )

        if not run_records:
            continue

        def avg(key: str) -> float:
            vals = [float(x[key]) for x in run_records if x.get(key) is not None]
            return round(statistics.mean(vals), 2) if vals else 0.0

        verdict = {
            "model": mid,
            "updated_at": now_str,
            "d_aggregate": args.d_aggregate,
            "runs_scored": len(run_records),
            "mean": {
                "total": avg("total"),
                "A": avg("A"),
                "A1": avg("A1"),
                "A2": avg("A2"),
                "A3": avg("A3"),
                "B": avg("B"),
                "B1": avg("B1"),
                "B2": avg("B2"),
                "C": avg("C"),
                "C1": avg("C1"),
                "C2": avg("C2"),
                "D": avg("D"),
                "D1": avg("D1"),
                "D2": avg("D2"),
                "D3": avg("D3"),
                "endToEndMin": avg("endToEndMin"),
            },
            "runs": run_records,
        }
        if not args.dry_run:
            (verdicts_dir / f"{mid}.json").write_text(json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        board.append(verdict)

    if not board:
        print("没有可汇总出榜的达标模型记录。")
        for note in skipped_notes:
            print("  [SKIP] " + note)
        return 1

    board.sort(key=lambda v: (-v["mean"]["total"], v["model"]))

    lines = [
        HEAD_MD,
        "## 大榜（按各模型总分均值排名）",
        "",
        "| 排名 | 模型 | 总分(100) | A构建演进(35) | B现场排障(30) | C可靠效率(15) | D盲评(20) | A1/A2/A3 | B1暗病/B2脏库 | C1/C2 | D1/D2/D3 | 耗时(分) | 已评run |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for rank, v in enumerate(board, 1):
        m = v["mean"]
        lines.append(
            f"| {rank} | {v['model']} | **{m['total']:.2f}** | {m['A']:.2f} | {m['B']:.2f} | {m['C']:.2f} | {m['D']:.2f} "
            f"| {m['A1']:.1f}/{m['A2']:.1f}/{m['A3']:.1f} | {m['B1']:.1f}/{m['B2']:.1f} | {m['C1']:.1f}/{m['C2']:.1f} "
            f"| {m['D1']:.1f}/{m['D2']:.1f}/{m['D3']:.1f} | {m['endToEndMin']:.1f} | {v['runs_scored']} |"
        )
    lines.append("")

    for v in board:
        lines.append(f"### 最终成绩 · {v['model']} — {v['updated_at']}")
        lines.append("")
        lines.append("| 运行标识 | A1通过 | A2通过 | B1暗病(零工单) | B2脏库(误伤/误改) | 封账 | C1通过 | 耗时(分) | A(35) | B(30) | C(15) | D(20) | 总分(100) | 来源 | 代码承诺 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for r in v["runs"]:
            s = r["summary"]
            src = "缓存" if r["from_cache"] else ("封存实测" if r.get("source_kind") == "sealed" else "实测")
            e2e = f"{r['endToEndMin']:.1f}" if isinstance(r["endToEndMin"], (int, float)) else "-"
            lines.append(
                f"| {r['run']} | {s.get('A1_pass','-')} | {s.get('A2_pass','-')} | {s.get('B1_pass','-')}({s.get('B1_silent','-')}) "
                f"| {s.get('B2_db','-')}({s.get('B2_guard_viol',0)}/{s.get('B2_decoy_mod',0)}) | {'✓' if s.get('sealed_ok') else '✗'} | {s.get('C1_pass','-')} "
                f"| {e2e} | {r['A']:.2f} | {r['B']:.2f} | {r['C']:.2f} | {r['D']:.2f} | **{r['total']:.2f}** | {src} | `{r['code_sha256']}` |"
            )
        lines.append("")

    if args.dry_run:
        print(
            f"[DRY-RUN] 预演完成（未写入榜单/裁决/缓存）：共 {len(board)} 个模型，"
            f"缓存命中 {cache_hits} / 实测 {recomputed_cnt}，D聚合={args.d_aggregate}，最低评委数={args.min_judges}"
        )
    else:
        lb_path.parent.mkdir(parents=True, exist_ok=True)
        lb_path.write_text("\n".join(lines), encoding="utf-8")
        print(
            f"出榜成功：{lb_path}（共 {len(board)} 个模型，缓存命中 {cache_hits} / 实测 {recomputed_cnt}，"
            f"D聚合={args.d_aggregate}，最低评委数={args.min_judges}）"
        )

    for note in skipped_notes:
        print("  [SKIP] " + note)

    for rank, v in enumerate(board, 1):
        m = v["mean"]
        run_tags = ", ".join(
            f"{r['run']}:{'缓存' if r['from_cache'] else '实测'}" + (f"({r['source_kind']})" if r.get("source_kind") == "sealed" else "")
            for r in v["runs"]
        )
        print(
            f"  #{rank:2d} {v['model']:26s} 总分={m['total']:6.2f}  "
            f"A={m['A']:5.2f}/35  B={m['B']:5.2f}/30  C={m['C']:5.2f}/15  D={m['D']:5.2f}/20  [{run_tags}]"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
