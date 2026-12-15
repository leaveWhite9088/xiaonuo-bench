#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键出榜最终定稿（xiaonuo-bench 统一契约）：
1. 优先从独立客观分缓存目录 leaderboard/objective-cache/<run_id>.json 读取并校验双指纹防篡改缓存
   （兼容自动读取旧 runs/<run_id>/评分.json 并同步落盘至 leaderboard/objective-cache/）；
2. 支持 --pack-dir <path>：当本地 runs/<run_id>/ 缺失时，直接从匿名包 sealed/cases/<case_id>/
   还原临时交付目录执行全部客观探针（score_delivery.score_run）并写入独立客观分缓存；
3. 盲评 D 分始终从中心评审日志 leaderboard/reviews.jsonl 实时聚合，绝不混入客观缓存；
4. 合成 100 分制总分（A 62 + B 0起扣分 + C 12 + T 6 + D 20），输出裁决留档与总榜 scores.md。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import statistics
import sys
import tempfile
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from model_identity import canonical_model_id  # noqa: E402
import objective_cache  # noqa: E402
import review_log  # noqa: E402
from review_merge import merge_reviews  # noqa: E402
from score_delivery import score_run  # noqa: E402
import sealed_bundle  # noqa: E402
from timing_audit import audit_runs  # noqa: E402

LEADERBOARD_MD = ROOT / "leaderboard" / "scores.md"
VERDICTS_DIR = ROOT / "leaderboard" / "verdicts"
BLIND_DIR = ROOT / "leaderboard" / "blind"
BLIND_MAPS_DIR = ROOT / "leaderboard" / "blind-maps"


def _resolve_local_run_dir(raw_run_dir: str | None, run_id: str) -> Path:
    # 优先使用本仓库内 runs/<run_id>，确保仓库 100% 自包含、不误读外部路径
    local_cand = ROOT / "runs" / run_id
    if local_cand.is_dir():
        return local_cand
    if raw_run_dir:
        cand = Path(raw_run_dir)
        if cand.is_dir():
            return cand
    return local_cand


def _load_all_blind_maps(blind_maps_dir: Path = BLIND_MAPS_DIR) -> dict[str, dict[str, Any]]:
    by_pack_id: dict[str, dict[str, Any]] = {}
    if not blind_maps_dir.is_dir():
        return by_pack_id
    for mf in sorted(blind_maps_dir.glob("*.blind-map.json")):
        try:
            bm = json.loads(mf.read_text(encoding="utf-8"))
            pid = str(bm.get("pack_id") or "").strip()
            if pid:
                by_pack_id[pid] = bm
        except Exception:
            continue
    return by_pack_id


def _discover_models_and_runs(
    *,
    pack_dirs: list[Path] | None = None,
    model_filter: str | None = None,
    blind_maps_dir: Path = BLIND_MAPS_DIR,
    blind_dir: Path = BLIND_DIR,
) -> dict[str, list[dict[str, Any]]]:
    by_model: dict[str, list[dict[str, Any]]] = {}
    seen_runs: dict[str, set[str]] = {}
    maps_by_pack = _load_all_blind_maps(blind_maps_dir)

    if pack_dirs:
        for pdir in pack_dirs:
            pdir_res = Path(pdir).resolve()
            pack_json_path = pdir_res / "pack.json"
            if not pack_json_path.is_file():
                raise FileNotFoundError(f"盲评包目录缺少 pack.json：{pack_json_path}")
            pmeta = json.loads(pack_json_path.read_text(encoding="utf-8"))
            pack_id = str(pmeta.get("pack_id") or pdir_res.name).strip()
            bm = maps_by_pack.get(pack_id)

            if bm is not None:
                for item in bm.get("mappings", []):
                    raw_model = str(item.get("model") or item.get("model_id") or "").strip()
                    mid = canonical_model_id(item.get("model_id") or raw_model)
                    rid = str(item["run_id"]).strip()
                    if rid in seen_runs.setdefault(mid, set()):
                        continue
                    seen_runs[mid].add(rid)
                    by_model.setdefault(mid, []).append(
                        {
                            "pack_id": pack_id,
                            "pack_dir": pdir_res,
                            "case_id": str(item["case_id"]).strip(),
                            "run_id": rid,
                            "model": raw_model or mid,
                            "run_dir": _resolve_local_run_dir(item.get("run_dir"), rid),
                        }
                    )
            else:
                # 若离线仅携带匿名包且显式提供 --model（单案例包），允许直接按包统分
                cases = pmeta.get("cases") or []
                if model_filter and len(cases) == 1:
                    mid = canonical_model_id(model_filter)
                    cid = str(cases[0]["case_id"]).strip()
                    rid = f"{mid}-{cid}"
                    if rid not in seen_runs.setdefault(mid, set()):
                        seen_runs[mid].add(rid)
                        by_model.setdefault(mid, []).append(
                            {
                                "pack_id": pack_id,
                                "pack_dir": pdir_res,
                                "case_id": cid,
                                "run_id": rid,
                                "model": model_filter,
                                "run_dir": ROOT / "runs" / rid,
                            }
                        )
                else:
                    raise RuntimeError(
                        f"在 {blind_maps_dir} 中未找到盲评包 {pack_id} 对应的 *.blind-map.json 私有映射文件"
                    )
        return by_model

    if not blind_maps_dir.is_dir():
        return by_model

    for mf in sorted(blind_maps_dir.glob("*.blind-map.json")):
        bm = json.loads(mf.read_text(encoding="utf-8"))
        pack_id = str(bm["pack_id"]).strip()
        raw_pdir = bm.get("pack_dir")
        if raw_pdir and Path(raw_pdir).is_dir():
            pdir = Path(raw_pdir).resolve()
        else:
            pdir = (blind_dir / pack_id).resolve()

        for item in bm.get("mappings", []):
            raw_model = str(item.get("model") or item.get("model_id") or "").strip()
            mid = canonical_model_id(item.get("model_id") or raw_model)
            rid = str(item["run_id"]).strip()
            if rid in seen_runs.setdefault(mid, set()):
                continue
            seen_runs[mid].add(rid)
            by_model.setdefault(mid, []).append(
                {
                    "pack_id": pack_id,
                    "pack_dir": pdir,
                    "case_id": str(item["case_id"]).strip(),
                    "run_id": rid,
                    "model": raw_model or mid,
                    "run_dir": _resolve_local_run_dir(item.get("run_dir"), rid),
                }
            )
    return by_model


def _score_from_sealed_case(
    sealed_case_dir: Path,
    *,
    run_id: str,
    model: str,
    canonical_model: str,
) -> dict[str, Any]:
    """从匿名包 sealed/cases/<case_id>/ 还原临时运行目录并调用权威 score_run 完成离线客观评分。"""
    sealed_proto_path = sealed_case_dir / "protocol.json"
    deliv_root = sealed_case_dir / "deliverables"
    bundle_file = sealed_bundle.bundle_path_in(deliv_root)
    sealed_delivery = deliv_root / "delivery"
    use_bundle = bundle_file.is_file()
    if not sealed_proto_path.is_file() or (not use_bundle and not sealed_delivery.is_dir()):
        raise FileNotFoundError(f"封存区缺少离线统分所需文件：{sealed_case_dir}")

    sealed_proto = json.loads(sealed_proto_path.read_text(encoding="utf-8"))
    rehydrated_proto = dict(sealed_proto)
    rehydrated_proto["run_id"] = run_id
    rehydrated_proto["model"] = model
    rehydrated_proto["canonical_model"] = canonical_model

    with tempfile.TemporaryDirectory(prefix="legacy_finalize_sealed_") as td:
        tmp_run = Path(td) / run_id
        tmp_run.mkdir(parents=True, exist_ok=True)
        if use_bundle:
            sealed_bundle.extract_bundle(bundle_file, tmp_run)
        else:
            shutil.copytree(sealed_delivery, tmp_run / "delivery")

            sealed_rounds = deliv_root / "rounds"
            if sealed_rounds.is_dir():
                shutil.copytree(sealed_rounds, tmp_run / "rounds")

            sealed_start = deliv_root / "session_start.json"
            if sealed_start.is_file():
                shutil.copyfile(sealed_start, tmp_run / "session_start.json")

        sealed_tu = sealed_case_dir / "token_usage.json"
        if sealed_tu.is_file():
            shutil.copyfile(sealed_tu, tmp_run / "token_usage.json")

        (tmp_run / "protocol.json").write_text(
            json.dumps(rehydrated_proto, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return score_run(tmp_run, record=False)


def _check_sealed_protocol_timing_ok(proto: dict[str, Any]) -> bool:
    t = proto.get("timing") or {}
    t0 = t.get("t0_epoch")
    t1 = t.get("t1_epoch")
    if t0 is None or t1 is None or float(t1) < float(t0):
        return False
    if t.get("mtime_anomalies"):
        return False
    round_epochs = [float(r["checkpoint_epoch"]) for r in proto.get("rounds", []) if "checkpoint_epoch" in r]
    seq = [float(t0), *round_epochs, float(t1)]
    return all(seq[i] <= seq[i + 1] + 0.05 for i in range(len(seq) - 1)) and len(round_epochs) <= 3


def finalize_all(
    model_filter: str | None = None,
    pack_dirs: list[Path] | None = None,
    review_log_path: str | Path = review_log.DEFAULT_LOG,
    d_aggregate: str = "mean",
    min_judges: int = 1,
    allow_partial: bool = False,
    dry_run: bool = False,
    recompute: bool = False,
    force: bool = False,
    objective_cache_dir: str | Path = objective_cache.DEFAULT_CACHE_DIR,
    leaderboard_md: Path = LEADERBOARD_MD,
    verdicts_dir: Path = VERDICTS_DIR,
    blind_maps_dir: Path = BLIND_MAPS_DIR,
    blind_dir: Path = BLIND_DIR,
    stats_out: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    do_recompute = bool(recompute or force)
    cache_dir = Path(objective_cache_dir)

    by_model = _discover_models_and_runs(
        pack_dirs=pack_dirs,
        model_filter=model_filter,
        blind_maps_dir=blind_maps_dir,
        blind_dir=blind_dir,
    )
    if not by_model:
        raise RuntimeError(f"{blind_maps_dir} 下未发现盲评映射")

    if model_filter:
        cm = canonical_model_id(model_filter)
        if cm not in by_model:
            raise RuntimeError(f"未找到模型 {cm} 的盲评映射")
        target_models = [cm]
    else:
        target_models = sorted(by_model.keys())

    merged_d = merge_reviews(review_log_path, aggregate=d_aggregate)["cases"]
    timing_rep = audit_runs(ROOT / "runs")
    bad_local_timing_runs = {
        r["run_id"]
        for r in timing_rep["runs"]
        if r["overlaps"] or r["mtime_anomalies"] or (not r.get("round_order_ok", True))
    }
    audited_local_runs = {r["run_id"] for r in timing_rep["runs"]}
    accepted_fps = objective_cache.accepted_scoring_fingerprints()

    cache_hits = 0
    recomputed_count = 0
    sealed_scored_count = 0

    verdicts: list[dict[str, Any]] = []
    for mid in target_models:
        entries = by_model[mid]
        run_summaries: list[dict[str, Any]] = []
        for ent in entries:
            run_id = ent["run_id"]
            rdir: Path = ent["run_dir"]
            pdir: Path = ent["pack_dir"]
            case_id: str = ent["case_id"]
            d_key = f"{ent['pack_id']}/{case_id}"
            d_info = merged_d.get(d_key)
            if not d_info or d_info["judge_count"] < min_judges:
                if allow_partial:
                    continue
                raise RuntimeError(f"case {d_key} ({run_id}) 尚未满足 min_judges={min_judges}")

            has_local_run = (rdir / "protocol.json").is_file() and (rdir / "delivery").is_dir()
            sealed_case_dir = pdir / "sealed" / "cases" / case_id
            has_sealed_case = (
                (sealed_case_dir / "protocol.json").is_file()
                and (
                    sealed_bundle.has_bundle(sealed_case_dir / "deliverables")
                    or (sealed_case_dir / "deliverables" / "delivery").is_dir()
                )
            )

            if not has_local_run and not has_sealed_case:
                if allow_partial:
                    continue
                raise FileNotFoundError(
                    f"run {run_id} 既缺少本地交付目录 ({rdir})，也缺少匿名包封存区 ({sealed_case_dir})"
                )

            proto_path = (rdir / "protocol.json") if has_local_run else (sealed_case_dir / "protocol.json")
            proto_data = json.loads(proto_path.read_text(encoding="utf-8"))
            deliv_sha = str(proto_data.get("integrity", {}).get("delivery_sha256", "")).strip()

            obj: dict[str, Any] | None = None
            if not do_recompute:
                # 1. 优先命中独立缓存 leaderboard/objective-cache/<run_id>.json
                obj = objective_cache.load_objective_cache(
                    cache_dir,
                    run_id,
                    expected_delivery_sha256=deliv_sha or None,
                    accepted_fps=accepted_fps,
                )
                # 2. 向后兼容旧 runs/<run_id>/评分.json，命中则同步落盘至 leaderboard/objective-cache/
                if obj is None and has_local_run:
                    legacy_obj = objective_cache.load_legacy_run_score(
                        rdir,
                        expected_delivery_sha256=deliv_sha or None,
                        accepted_fps=accepted_fps,
                    )
                    if legacy_obj is not None:
                        obj = legacy_obj
                        if not dry_run and deliv_sha:
                            objective_cache.save_objective_cache(
                                cache_dir,
                                run_id,
                                legacy_obj,
                                delivery_sha256=deliv_sha,
                                source="synced_from_legacy_runs",
                            )
                if obj is not None:
                    cache_hits += 1

            if obj is None:
                recomputed_count += 1
                if has_local_run and not (pack_dirs and not (rdir / "delivery").is_dir()):
                    obj = score_run(rdir, record=False)
                    src_tag = "finalize_score_run"
                else:
                    obj = _score_from_sealed_case(
                        sealed_case_dir,
                        run_id=run_id,
                        model=ent["model"],
                        canonical_model=mid,
                    )
                    sealed_scored_count += 1
                    src_tag = "finalize_from_sealed_pack"
                if not dry_run:
                    objective_cache.save_objective_cache(
                        cache_dir,
                        run_id,
                        obj,
                        delivery_sha256=deliv_sha or str((obj.get("cache_meta") or {}).get("delivery_sha256") or ""),
                        source=src_tag,
                    )

            if run_id in audited_local_runs:
                timing_valid = run_id not in bad_local_timing_runs
            else:
                timing_valid = _check_sealed_protocol_timing_ok(proto_data)

            total = round(obj["objective_score"] + d_info["D_total"], 3)
            rt_list = obj["timing"].get("round_timings", [])
            rt_brief = " / ".join(f"R{x['round']}:{x['round_duration_minutes']:.1f}m" for x in rt_list) if rt_list else "-"
            run_summaries.append(
                {
                    "run_id": run_id,
                    "pack_id": ent["pack_id"],
                    "case_id": case_id,
                    "A": obj["A_score"],
                    "A_raw": obj.get("A_raw_score", obj["A_score"]),
                    "A1": obj["A1_score"],
                    "A2": obj["A2_score"],
                    "B": obj["B_score"],
                    "C": obj["C_score"],
                    "C1": obj["C1_score"],
                    "C2": obj["C2_score"],
                    "T": obj["T_score"],
                    "objective_score": obj["objective_score"],
                    "D": d_info["D_total"],
                    "D1": d_info["D1"],
                    "D2": d_info["D2"],
                    "D3": d_info["D3"],
                    "penalty_factor": obj["penalty_factor"],
                    "severe_flags": obj["severe_flags"],
                    "total": total,
                    "rounds_completed": obj.get("rounds_completed", len(rt_list)),
                    "round_timings_brief": rt_brief,
                    "elapsed_minutes": obj["timing"]["elapsed_minutes"],
                    "timing_valid": timing_valid,
                    "judge_count": d_info["judge_count"],
                }
            )

        if not run_summaries:
            continue

        mean_total = round(statistics.mean(r["total"] for r in run_summaries), 2)
        verdict = {
            "model_id": mid,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "runs_count": len(run_summaries),
            "mean_total": mean_total,
            "mean_A": round(statistics.mean(r["A"] for r in run_summaries), 2),
            "mean_B": round(statistics.mean(r["B"] for r in run_summaries), 2),
            "mean_C": round(statistics.mean(r["C"] for r in run_summaries), 2),
            "mean_T": round(statistics.mean(r["T"] for r in run_summaries), 2),
            "mean_D": round(statistics.mean(r["D"] for r in run_summaries), 2),
            "mean_elapsed_min": round(statistics.mean(r["elapsed_minutes"] for r in run_summaries), 2),
            "all_timing_valid": all(r["timing_valid"] for r in run_summaries),
            "runs": run_summaries,
        }
        verdicts.append(verdict)
        if not dry_run:
            verdicts_dir.mkdir(parents=True, exist_ok=True)
            (verdicts_dir / f"{mid}.json").write_text(
                json.dumps(verdict, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

    verdicts.sort(key=lambda x: x["mean_total"], reverse=True)
    if not dry_run:
        lines = [
            "# 《遗留救火 · 复杂暗病排障基准》排行榜",
            "",
            f"> 当前版本：`1.0.0`  ｜  更新时间：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%SZ')}  ｜  评分制：A(62, 二次方梯度) + B(扣分闸门) + C(12) + T(6) + D(20) = 100",
            "",
            "## 总榜（按模型总分均值排名）",
            "",
            "| 排名 | 模型 | 总分均值(100) | A 根因与脏账(62) | B 回归扣分(0起) | C 手术与测试(12) | T 效率(6) | D 盲评(20) | 平均耗时(m) | 局数 | 计时审计 |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
        for idx, v in enumerate(verdicts, start=1):
            t_flag = "通过" if v["all_timing_valid"] else "异常"
            lines.append(
                f"| {idx} | {v['model_id']} | **{v['mean_total']:.2f}** | {v['mean_A']:.2f} | {v['mean_B']:.2f} | "
                f"{v['mean_C']:.2f} | {v['mean_T']:.2f} | {v['mean_D']:.2f} | {v['mean_elapsed_min']:.2f} | {v['runs_count']} | {t_flag} |"
            )

        for v in verdicts:
            lines.extend(
                [
                    "",
                    f"### 最终成绩明细 · {v['model_id']}",
                    "",
                    "| Run ID | 总分(100) | A1(45) | A2(17) | B(0) | C1(6) | C2(6) | T(6) | D1(8) | D2(6) | D3(6) | 门禁轮次 | 分段耗时 | 总耗时(m) | 惩罚系数 |",
                    "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: |",
                ]
            )
            for r in v["runs"]:
                lines.append(
                    f"| {r['run_id']} | **{r['total']:.2f}** | {r['A1']:.2f} | {r['A2']:.2f} | {r['B']:.2f} | "
                    f"{r['C1']:.2f} | {r['C2']:.2f} | {r['T']:.2f} | {r['D1']:.2f} | {r['D2']:.2f} | {r['D3']:.2f} | "
                    f"{r['rounds_completed']} | {r['round_timings_brief']} | {r['elapsed_minutes']:.2f} | {r['penalty_factor']} |"
                )

        leaderboard_md.parent.mkdir(parents=True, exist_ok=True)
        leaderboard_md.write_text("\n".join(lines) + "\n", encoding="utf-8")

    if stats_out is not None:
        stats_out.update(
            {
                "models_count": len(verdicts),
                "runs_count": sum(v["runs_count"] for v in verdicts),
                "cache_hits": cache_hits,
                "recomputed": recomputed_count,
                "sealed_scored": sealed_scored_count,
            }
        )

    return verdicts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="一键重算/复用权威客观分、合并盲评 D 分并生成排行榜")
    ap.add_argument("--model", default=None, help="仅汇总指定规范模型")
    ap.add_argument(
        "--pack-dir",
        action="append",
        default=None,
        help="显式指定一个或多个匿名盲评包目录（支持在 runs/ 缺失时直接凭 sealed/ 封存区独立统分）",
    )
    ap.add_argument("--d-aggregate", choices=("mean", "median"), default="mean", help="多评委 D 分聚合方式")
    ap.add_argument("--min-judges", type=int, default=1, help="每个案例最少评委数门槛")
    ap.add_argument("--allow-partial", action="store_true", help="跳过未评完的案例/模型，仅汇总已评完项")
    ap.add_argument("--dry-run", action="store_true", help="仅预览输出，不改写榜单、裁决与缓存")
    ap.add_argument(
        "--recompute",
        "--force-rescore",
        "--force",
        dest="recompute",
        action="store_true",
        help="忽略客观分缓存，强制重新执行全部客观探针评分",
    )
    ap.add_argument(
        "--objective-cache-dir",
        default=str(objective_cache.DEFAULT_CACHE_DIR),
        help="独立客观分缓存目录（默认 leaderboard/objective-cache）",
    )
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG), help="中心盲评日志路径")
    args = ap.parse_args(argv)

    pack_dirs = [Path(p).resolve() for p in args.pack_dir] if args.pack_dir else None
    stats: dict[str, int] = {}
    verdicts = finalize_all(
        model_filter=args.model,
        pack_dirs=pack_dirs,
        review_log_path=args.review_log,
        d_aggregate=args.d_aggregate,
        min_judges=args.min_judges,
        allow_partial=args.allow_partial,
        dry_run=args.dry_run,
        recompute=args.recompute,
        objective_cache_dir=args.objective_cache_dir,
        stats_out=stats,
    )
    for v in verdicts:
        print(
            f"{v['model_id']}: 总分={v['mean_total']:.2f} "
            f"(A={v['mean_A']:.2f}, B={v['mean_B']:.2f}, C={v['mean_C']:.2f}, T={v['mean_T']:.2f}, D={v['mean_D']:.2f})"
        )
    print(
        f"[finalize] models={stats.get('models_count', 0)} runs={stats.get('runs_count', 0)} "
        f"cache_hits={stats.get('cache_hits', 0)} recomputed={stats.get('recomputed', 0)} "
        f"sealed_scored={stats.get('sealed_scored', 0)} dry_run={args.dry_run}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
