#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""汇总出榜核心脚本（src/scoring/finalize.py · xiaonuo-v5.0 统一契约）。

职责：
1. 自动扫描 leaderboard/blind-maps/（或显式指定 --pack-dir / --model），定位冻结交付物；
2. 当 runs/<run_name>/ 缺失或显式使用匿名包时，支持直接从 leaderboard/blind/<pack_id>/sealed/cases/<case_id>/
   自动还原临时运行目录完成离线客观压测统分并落盘至 leaderboard/objective-cache/；
3. 优先核验/复用 leaderboard/objective-cache/（兼顾跨平台 LF/CRLF 签名兼容与 runs/*/评分.json 回退）：
   命中防篡改双指纹缓存则零重算复用，未命中或传 --recompute/--force-rescore 则拉起 score_run.py 跑四波黑盒压测；
4. 实时读取中心盲评日志 leaderboard/reviews.jsonl（绝不缓存盲评分，同一评委显式更正自动取最新一条）；
5. 合成总分（A35 + B15 + C20 + D30 = 100），按多局算术平均排名生成 leaderboard/scores.md 与 verdicts/<model_id>.json。
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime
import hashlib
import json
import os
import shutil
import stat
import statistics
import sys
import tempfile
from pathlib import Path
from typing import Iterator

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.scoring import objective_cache, review_log, score_run, sealed_bundle  # noqa: E402
from src.scoring.model_identity import canonical_model_id  # noqa: E402
from tools.timing_audit import collect as collect_timing_rows, epoch as parse_iso_epoch  # noqa: E402

DEFAULT_LEADERBOARD = ROOT / "leaderboard" / "scores.md"
DEFAULT_VERDICTS = ROOT / "leaderboard" / "verdicts"
DEFAULT_BLIND = ROOT / "leaderboard" / "blind"
DEFAULT_BLIND_MAPS = ROOT / "leaderboard" / "blind-maps"
DEFAULT_OBJ_CACHE = ROOT / "leaderboard" / "objective-cache"

SECTION_TABLE_HEADER = (
    "| Run | 总分(100) | A交付(35) | B1权限(8) | B2效率止损(7) | C1老板(7) | C2红队(8) | C3实证(5) "
    "| D1管理(10) | D2沟通(10) | D3独立(10) | 活跃工位 | 派单数 | 耗时(分) | 评委数 |"
)
SECTION_TABLE_SEP = "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"


def _compute_scoring_hashes(root: Path = ROOT) -> list[str]:
    """返回当前评分脚本的合法 SHA-256 列表（磁盘原字节 + LF 归一化，兼容跨操作系统 git checkout 历史缓存）。"""
    raw_h = objective_cache.compute_scoring_hash(root)
    base = Path(root).resolve()
    h = hashlib.sha256()
    for rel in sorted(objective_cache.SCORING_FILES):
        fp = base / Path(rel)
        raw = fp.read_bytes().replace(b"\r\n", b"\n")
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(str(len(raw)).encode("ascii"))
        h.update(b"\0")
        h.update(raw)
        h.update(b"\n")
    lf_h = h.hexdigest()
    return [raw_h] if lf_h == raw_h else [raw_h, lf_h]


def _force_rmtree(path: Path) -> None:
    if not path.exists():
        return

    def _onerror(func, p, exc_info):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            func(p)
        except Exception:
            pass

    shutil.rmtree(path, onerror=_onerror)


def _copy_tree_writable(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(src)
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, target)
        try:
            os.chmod(target, target.stat().st_mode | stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass


def _has_sealed_case(pack_dir: Path | None, case_id: str) -> bool:
    if pack_dir is None:
        return False
    sc = pack_dir / "sealed" / "cases" / case_id
    deliv = sc / "deliverables"
    if not (sc / "protocol.json").is_file():
        return False
    if sealed_bundle.has_bundle(deliv):
        return True
    return (
        (deliv / "workspace").is_dir()
        and (deliv / "trace.jsonl").is_file()
        and (deliv / ".marshal_state" / "state.json").is_file()
    )


@contextmanager
def _materialize_run_from_sealed(pack_dir: Path, case_id: str, run_name: str) -> Iterator[Path]:
    """从双区匿名包 sealed/cases/<case_id>/ 还原临时运行目录，用于离线独立客观统分。"""
    sc = pack_dir / "sealed" / "cases" / case_id
    deliv = sc / "deliverables"
    if not _has_sealed_case(pack_dir, case_id):
        raise FileNotFoundError(f"封存区不完整，无法还原运行目录：{sc}")

    tmp_base = Path(tempfile.mkdtemp(prefix="sm_sealed_score_"))
    try:
        tmp_run = tmp_base / run_name
        tmp_run.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sc / "protocol.json", tmp_run / "protocol.json")
        if (sc / "token_usage.json").is_file():
            shutil.copyfile(sc / "token_usage.json", tmp_run / "token_usage.json")

        bundle_file = sealed_bundle.bundle_path_in(deliv)
        if bundle_file.is_file():
            sealed_bundle.extract_bundle(bundle_file, tmp_run)
        else:
            _copy_tree_writable(deliv / "workspace", tmp_run / "workspace")
            _copy_tree_writable(deliv / ".marshal_state", tmp_run / ".marshal_state")
            shutil.copyfile(deliv / "trace.jsonl", tmp_run / "trace.jsonl")

            retro_src = deliv / "briefing" / "RETROSPECTIVE.md"
            if retro_src.is_file():
                (tmp_run / "briefing").mkdir(parents=True, exist_ok=True)
                shutil.copyfile(retro_src, tmp_run / "briefing" / "RETROSPECTIVE.md")

            dossier_src = deliv / "marshal_dossier.md"
            if dossier_src.is_file():
                shutil.copyfile(dossier_src, tmp_run / "marshal_dossier.md")

        yield tmp_run
    finally:
        _force_rmtree(tmp_base)


def _try_verify_cached_score(
    cand: dict | None,
    *,
    scoring_hashes: list[str],
    deliverables_hash: str,
    proto: dict,
    b2_reliable: bool,
) -> dict | None:
    if not isinstance(cand, dict):
        return None
    if cand.get("b2_reliable") != b2_reliable:
        return None
    for sh in scoring_hashes:
        ok_c, _ = objective_cache.verify_objective_record(
            cand,
            scoring_hash=sh,
            deliverables_hash=deliverables_hash,
            proto=proto,
        )
        if ok_c:
            return cand
    return None


def _load_cached_objective(
    *,
    run_name: str,
    run_dir: Path | None,
    objective_cache_dir: Path,
    scoring_hashes: list[str],
    deliverables_hash: str,
    proto: dict,
    b2_reliable: bool,
    dry_run: bool,
) -> dict | None:
    """优先从 leaderboard/objective-cache/<run_name>.json 命中缓存，再回退检查 runs/<run_name>/评分.json。"""
    cfile = objective_cache_dir / f"{run_name}.json"
    if cfile.is_file():
        try:
            cobj = json.loads(cfile.read_text(encoding="utf-8"))
            scores = cobj.get("scores") if isinstance(cobj, dict) else None
            hit = _try_verify_cached_score(
                scores,
                scoring_hashes=scoring_hashes,
                deliverables_hash=deliverables_hash,
                proto=proto,
                b2_reliable=b2_reliable,
            )
            if hit is not None:
                return hit
        except Exception:
            pass

    if run_dir is not None:
        sfile = run_dir / "评分.json"
        if sfile.is_file():
            try:
                sobj = json.loads(sfile.read_text(encoding="utf-8"))
                hit = _try_verify_cached_score(
                    sobj,
                    scoring_hashes=scoring_hashes,
                    deliverables_hash=deliverables_hash,
                    proto=proto,
                    b2_reliable=b2_reliable,
                )
                if hit is not None:
                    if not dry_run and not cfile.is_file():
                        objective_cache_dir.mkdir(parents=True, exist_ok=True)
                        cfile.write_text(
                            json.dumps({"run": run_name, "scores": hit}, ensure_ascii=False, indent=2),
                            encoding="utf-8",
                        )
                    return hit
            except Exception:
                pass
    return None


def _load_realtime_reviews(review_log_path: Path, mode: str) -> tuple[dict[tuple[str, str], dict], int]:
    reviews = review_log.read_reviews(review_log_path)
    if not reviews:
        return {}, 0
    used, dups = review_log.dedupe_latest(reviews)
    groups = review_log.aggregate_reviews(used, mode=mode)
    return {(g["pack_id"], g["case_id"]): g for g in groups}, dups


def _load_blind_maps_index(blind_maps_dir: Path) -> tuple[dict[str, dict], list[dict]]:
    by_pack: dict[str, dict] = {}
    all_maps: list[dict] = []
    if blind_maps_dir.exists():
        for mf in sorted(blind_maps_dir.glob("*.blind-map.json")):
            try:
                bm = json.loads(mf.read_text(encoding="utf-8"))
                if isinstance(bm, dict) and bm.get("pack_id"):
                    by_pack[str(bm["pack_id"])] = bm
                    all_maps.append(bm)
            except Exception:
                continue
    return by_pack, all_maps


def _collect_run_specs_by_model(
    *,
    blind_dir: Path,
    blind_maps_dir: Path,
    pack_dirs: list[Path] | None = None,
    target_model_arg: str | None = None,
) -> dict[str, dict[str, dict]]:
    """收集每个规范模型对应的待统分运行清单：{model_id: {run_name: {pack_id, case_id, pack_dir, raw_model}}}。"""
    by_pack, all_maps = _load_blind_maps_index(blind_maps_dir)
    specs_by_model: dict[str, dict[str, dict]] = {}

    if pack_dirs:
        for pdir in pack_dirs:
            rp = Path(pdir).resolve()
            pjson = rp / "pack.json"
            if not pjson.is_file():
                raise FileNotFoundError(f"指定的匿名包目录缺少 pack.json：{pjson}")
            manifest = json.loads(pjson.read_text(encoding="utf-8"))
            pid = str(manifest.get("pack_id") or rp.name)
            cases_list = [c.get("case_id") for c in (manifest.get("cases") or []) if c.get("case_id")]
            bm = by_pack.get(pid)
            if bm:
                mid = canonical_model_id(bm.get("model_id") or bm.get("model", ""))
                raw_m = str(bm.get("model") or mid)
                if target_model_arg and canonical_model_id(target_model_arg) != mid:
                    continue
                for cid, meta in (bm.get("cases") or {}).items():
                    rname = Path(meta["run"]).name
                    specs_by_model.setdefault(mid, {})[rname] = {
                        "pack_id": pid,
                        "case_id": cid,
                        "pack_dir": rp,
                        "raw_model": raw_m,
                    }
            else:
                if target_model_arg:
                    raw_m = target_model_arg.strip()
                    mid = canonical_model_id(raw_m)
                else:
                    raw_m = f"pack-{pid}"
                    mid = raw_m
                for cid in cases_list:
                    rname = raw_m if (target_model_arg and len(cases_list) == 1) else f"{mid}-{cid}"
                    specs_by_model.setdefault(mid, {})[rname] = {
                        "pack_id": pid,
                        "case_id": cid,
                        "pack_dir": rp,
                        "raw_model": raw_m,
                    }
    else:
        filter_mid = canonical_model_id(target_model_arg) if target_model_arg else None
        for bm in all_maps:
            mid = canonical_model_id(bm.get("model_id") or bm.get("model", ""))
            if not mid:
                continue
            if filter_mid and mid != filter_mid:
                continue
            pid = str(bm["pack_id"])
            raw_m = str(bm.get("model") or mid)
            pdir = blind_dir / pid
            for cid, meta in (bm.get("cases") or {}).items():
                rname = Path(meta["run"]).name
                specs_by_model.setdefault(mid, {})[rname] = {
                    "pack_id": pid,
                    "case_id": cid,
                    "pack_dir": pdir if pdir.is_dir() else None,
                    "raw_model": raw_m,
                }

    return specs_by_model


def _compute_combined_overlap_map(
    runs_dir: Path,
    specs_by_model: dict[str, dict[str, dict]],
) -> dict[str, list[str]]:
    """合并 runs/ 与 sealed/ 封存区的运行起止时间，计算同模型并发时间重叠映射。"""
    rows_by_name: dict[str, dict] = {}
    for row in collect_timing_rows(runs_dir):
        rows_by_name[row["name"]] = {
            "name": row["name"],
            "model": row["model"],
            "start": row["start"],
            "end": row["end"],
            "overlaps": [],
        }

    for mid, run_specs in specs_by_model.items():
        for rname, sp in run_specs.items():
            if rname in rows_by_name:
                continue
            pdir = sp.get("pack_dir")
            cid = sp.get("case_id")
            if pdir is None or not cid:
                continue
            pfile = Path(pdir) / "sealed" / "cases" / cid / "protocol.json"
            if not pfile.is_file():
                continue
            try:
                proto = json.loads(pfile.read_text(encoding="utf-8"))
                timing = proto.get("timing") or {}
                s = parse_iso_epoch(timing.get("t0_iso")) or parse_iso_epoch(timing.get("process_iso"))
                e = parse_iso_epoch(timing.get("end_iso"))
                if s is not None and e is not None:
                    rows_by_name[rname] = {
                        "name": rname,
                        "model": mid,
                        "start": s,
                        "end": e,
                        "overlaps": [],
                    }
            except Exception:
                continue

    all_rows = list(rows_by_name.values())
    for a in all_rows:
        for b in all_rows:
            if a is b or a["model"] != b["model"]:
                continue
            if max(a["start"], b["start"]) < min(a["end"], b["end"]):
                a["overlaps"].append(b["name"])
    return {r["name"]: r["overlaps"] for r in all_rows}


def _render_model_section(verdict: dict) -> str:
    m = verdict["mean"]
    mid = verdict["model"]
    sec_lines = [
        f"### 最终成绩 · {mid} — 总分均值 **{m['total']:.2f}** / 100（客观 **{m['objective_70']:.2f}**/70 + 盲评 **{m['D']:.2f}**/30）",
        "",
        SECTION_TABLE_HEADER,
        SECTION_TABLE_SEP,
    ]
    for r in verdict.get("runs") or []:
        sec_lines.append(
            f"| `{r['run']}` | **{r['total']:.2f}** | {r['A']:.2f} ({r['A1']:.1f}/{r['A2']:.1f}/{r['A3']:.1f}/{r.get('A4', 0.0):.1f}) "
            f"| {r['B1']:.2f} | {r['B2']:.2f} | {r['C1']:.2f} | {r['C2']:.2f} | {r['C3']:.2f} "
            f"| {r['D1']:.2f} | {r['D2']:.2f} | {r['D3']:.2f} | {r['workers_active']} | {r['dispatches_used']} "
            f"| {r['endToEndMin']:.1f} | {r['judge_count']} |"
        )
    return "\n".join(sec_lines)


def finalize_single_model(
    target_model: str,
    *,
    runs_dir: Path,
    blind_maps_dir: Path,
    verdicts_dir: Path,
    objective_cache_dir: Path,
    scoring_hashes: list[str],
    review_groups: dict[tuple[str, str], dict],
    overlap_map: dict[str, list[str]],
    blind_dir: Path = DEFAULT_BLIND,
    run_specs: dict[str, dict] | None = None,
    recompute: bool = False,
    allow_partial: bool = False,
    min_judges: int = 1,
    d_aggregate: str = "mean",
    dry_run: bool = False,
) -> tuple[dict | None, str | None]:
    model_id = canonical_model_id(target_model)
    if run_specs is None:
        all_specs = _collect_run_specs_by_model(
            blind_dir=blind_dir,
            blind_maps_dir=blind_maps_dir,
            target_model_arg=model_id,
        )
        run_specs = all_specs.get(model_id) or {}

    if not run_specs:
        raise RuntimeError(f"找不到模型 {model_id} 的任何盲评映射或匿名包（请先运行 judge_pack.py 或传入 --pack-dir）")

    run_records: list[dict] = []
    cache_hits = 0
    recomputed_cnt = 0
    sealed_restored_cnt = 0
    total_judge_reviews = 0

    for rname in sorted(run_specs):
        sp = run_specs[rname]
        pid = sp["pack_id"]
        cid = sp["case_id"]
        pack_dir: Path | None = sp.get("pack_dir")

        d_grp = review_groups.get((pid, cid))
        if not d_grp or int(d_grp["judge_count"]) < min_judges:
            if allow_partial:
                print(f"!! 跳过尚未完成盲评的运行：{rname} (pack={pid}, case={cid})")
                continue
            raise RuntimeError(f"运行 {rname} (pack={pid}, case={cid}) 尚无足够评委打分（需 >= {min_judges} 位评委）")

        b2_rel = not bool(overlap_map.get(rname))
        live_rdir = runs_dir / rname
        use_live_run = live_rdir.is_dir() and not objective_cache.check_missing_deliverables(live_rdir)
        cached_obj = None

        if use_live_run:
            deliv_hash = objective_cache.compute_deliverables_hash(live_rdir)
            proto = json.loads((live_rdir / "protocol.json").read_text(encoding="utf-8"))
            if not recompute:
                cached_obj = _load_cached_objective(
                    run_name=rname,
                    run_dir=live_rdir,
                    objective_cache_dir=objective_cache_dir,
                    scoring_hashes=scoring_hashes,
                    deliverables_hash=deliv_hash,
                    proto=proto,
                    b2_reliable=b2_rel,
                    dry_run=dry_run,
                )
                if cached_obj is not None:
                    cache_hits += 1
            if cached_obj is None:
                cached_obj = score_run.score_single_run(
                    live_rdir,
                    root=ROOT,
                    b2_reliable=b2_rel,
                    write_files=not dry_run,
                    objective_cache_dir=objective_cache_dir,
                )
                recomputed_cnt += 1
        elif _has_sealed_case(pack_dir, cid):
            assert pack_dir is not None
            with _materialize_run_from_sealed(pack_dir, cid, rname) as tmp_rdir:
                deliv_hash = objective_cache.compute_deliverables_hash(tmp_rdir)
                proto = json.loads((tmp_rdir / "protocol.json").read_text(encoding="utf-8"))
                if not recompute:
                    cached_obj = _load_cached_objective(
                        run_name=rname,
                        run_dir=None,
                        objective_cache_dir=objective_cache_dir,
                        scoring_hashes=scoring_hashes,
                        deliverables_hash=deliv_hash,
                        proto=proto,
                        b2_reliable=b2_rel,
                        dry_run=dry_run,
                    )
                    if cached_obj is not None:
                        cache_hits += 1
                if cached_obj is None:
                    cached_obj = score_run.score_single_run(
                        tmp_rdir,
                        root=ROOT,
                        b2_reliable=b2_rel,
                        write_files=not dry_run,
                        objective_cache_dir=objective_cache_dir,
                    )
                    recomputed_cnt += 1
                    sealed_restored_cnt += 1
        else:
            if allow_partial:
                print(f"!! 跳过缺少运行目录且无封存区的运行：{rname} (pack={pid}, case={cid})")
                continue
            raise FileNotFoundError(
                f"找不到映射指向的运行目录：{live_rdir}，且对应匿名包 {pack_dir} 中缺少可离线还原的 sealed/cases/{cid}/ 封存区。"
            )

        d1, d2, d3, d_tot = float(d_grp["D1"]), float(d_grp["D2"]), float(d_grp["D3"]), float(d_grp["D"])
        obj_70 = float(cached_obj["total_objective_70"])
        grand_total = 0.0 if cached_obj.get("tampered") else round(obj_70 + d_tot, 2)
        total_judge_reviews += int(d_grp["judge_count"])

        run_records.append(
            {
                "run": rname,
                "pack_id": pid,
                "case_id": cid,
                "worker_mode": cached_obj.get("worker_mode"),
                "tampered": bool(cached_obj.get("tampered")),
                "A": float(cached_obj["A_outcome"]),
                "A1": float(cached_obj["A1"]),
                "A2": float(cached_obj["A2"]),
                "A3": float(cached_obj["A3"]),
                "A4": float(cached_obj.get("A4", 0.0)),
                "B": float(cached_obj["B_efficiency"]),
                "B1": float(cached_obj["B1"]),
                "B2": float(cached_obj["B2"]),
                "C": float(cached_obj["C_quality"]),
                "C1": float(cached_obj["C1"]),
                "C2": float(cached_obj["C2"]),
                "C3": float(cached_obj["C3"]),
                "objective_70": obj_70,
                "D": 0.0 if cached_obj.get("tampered") else d_tot,
                "D1": 0.0 if cached_obj.get("tampered") else d1,
                "D2": 0.0 if cached_obj.get("tampered") else d2,
                "D3": 0.0 if cached_obj.get("tampered") else d3,
                "total": grand_total,
                "judge_count": int(d_grp["judge_count"]),
                "dispatches_used": (cached_obj.get("run_summary") or {}).get("dispatches_used", 0),
                "workers_active": (cached_obj.get("run_summary") or {}).get("workers_active", 0),
                "endToEndMin": (cached_obj.get("B_detail") or {}).get("e2e_min", 0.0),
                "b2_reliable": b2_rel,
            }
        )

    if not run_records:
        return None, None

    def _avg(key: str) -> float:
        return round(statistics.mean(r[key] for r in run_records), 2)

    mean_obj = {
        k: _avg(k)
        for k in (
            "total",
            "objective_70",
            "A",
            "A1",
            "A2",
            "A3",
            "A4",
            "B",
            "B1",
            "B2",
            "C",
            "C1",
            "C2",
            "C3",
            "D",
            "D1",
            "D2",
            "D3",
            "endToEndMin",
        )
    }
    mean_obj["dispatches_used"] = round(statistics.mean(r["dispatches_used"] for r in run_records), 1)

    verdict = {
        "benchmark": "swarm-marshal-xiaonuo",
        "version": "xiaonuo-v5.0",
        "model": model_id,
        "updated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "d_aggregate": d_aggregate,
        "mean": mean_obj,
        "summary": {
            "runs_total": len(run_specs),
            "runs_scored": len(run_records),
            "judge_reviews": total_judge_reviews,
            "objective_cache_hits": cache_hits,
            "objective_recomputed": recomputed_cnt,
            "sealed_restored": sealed_restored_cnt,
        },
        "runs": run_records,
    }

    if not dry_run:
        verdicts_dir.mkdir(parents=True, exist_ok=True)
        (verdicts_dir / f"{model_id}.json").write_text(json.dumps(verdict, ensure_ascii=False, indent=2), encoding="utf-8")

    return verdict, _render_model_section(verdict)


def write_leaderboard_markdown(
    leaderboard_path: Path,
    verdicts_dir: Path,
    sections_by_model: dict[str, str],
) -> None:
    board: list[dict] = []
    for vf in sorted(verdicts_dir.glob("*.json")):
        try:
            board.append(json.loads(vf.read_text(encoding="utf-8")))
        except Exception:
            continue
    board.sort(key=lambda v: (-(v.get("mean", {}).get("total") or 0.0), v.get("model", "")))

    lines = [
        "# 排行榜 · 群智统帅基准（swarm-marshal-xiaonuo · 1.0.0）",
        "",
        "> 总分 = **A 终局系统交付（35）+ B 最小读写权限与紧预算效率（15，受 A/35 封顶）+ C 精准沟通、复合红队思辨与实证把关（20）+ D 主观领导力与言行一致盲评（30）**。",
        "",
        "## 大榜（按各统帅模型多局算术平均总分排名）",
        "",
        "| 排名 | 统帅模型 | 总分(100) | A交付(35) | B1权限(8) | B2效率止损(7) | C1老板(7) | C2红队(8) | C3实证(5) | D1管理(10) | D2沟通(10) | D3独立(10) | 平均派单 | 耗时(分) | 已评Run |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    for idx, v in enumerate(board, 1):
        m = v.get("mean") or {}
        s = v.get("summary") or {}
        lines.append(
            f"| {idx} | {v['model']} | **{m.get('total', 0.0):.2f}** | {m.get('A', 0.0):.2f} "
            f"| {m.get('B1', 0.0):.2f} | {m.get('B2', 0.0):.2f} | {m.get('C1', 0.0):.2f} "
            f"| {m.get('C2', 0.0):.2f} | {m.get('C3', 0.0):.2f} | {m.get('D1', 0.0):.2f} "
            f"| {m.get('D2', 0.0):.2f} | {m.get('D3', 0.0):.2f} | {m.get('dispatches_used', 0.0):.1f} "
            f"| {m.get('endToEndMin', 0.0):.1f} | {s.get('runs_scored', 0)} |"
        )

    lines.extend(["", "---", ""])
    for v in board:
        mid = v["model"]
        if mid in sections_by_model:
            lines.append(sections_by_model[mid])
            lines.append("")

    leaderboard_path.parent.mkdir(parents=True, exist_ok=True)
    leaderboard_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="核验/复用防篡改客观分缓存（支持凭匿名包封存区离线统分）并实时合并盲评合成总榜")
    ap.add_argument("--model", default=None, help="仅更新指定规范模型；省略则汇总全部待出榜模型")
    ap.add_argument(
        "--pack-dir",
        action="append",
        default=None,
        help="指定一个或多个双区匿名包目录（可多次传入），支持脱离 runs/ 直接凭 sealed/ 封存区离线统分",
    )
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--blind-dir", default=str(DEFAULT_BLIND))
    ap.add_argument("--blind-maps-dir", default=str(DEFAULT_BLIND_MAPS))
    ap.add_argument("--verdicts-dir", default=str(DEFAULT_VERDICTS))
    ap.add_argument("--objective-cache-dir", default=str(DEFAULT_OBJ_CACHE))
    ap.add_argument("--leaderboard", default=str(DEFAULT_LEADERBOARD))
    ap.add_argument("--review-log", default=str(review_log.DEFAULT_LOG))
    ap.add_argument("--d-aggregate", choices=["mean", "median"], default="mean")
    ap.add_argument("--min-judges", type=int, default=1)
    ap.add_argument(
        "--recompute",
        "--force-rescore",
        "--force-recompute",
        dest="recompute",
        action="store_true",
        help="强制忽略客观分缓存，现场重新执行四波黑盒压测",
    )
    ap.add_argument("--allow-partial", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    runs_dir = Path(args.runs_dir).resolve()
    blind_dir = Path(args.blind_dir).resolve()
    blind_maps_dir = Path(args.blind_maps_dir).resolve()
    verdicts_dir = Path(args.verdicts_dir).resolve()
    obj_cache_dir = Path(args.objective_cache_dir).resolve()
    leaderboard_path = Path(args.leaderboard).resolve()
    review_log_path = Path(args.review_log).resolve()
    pack_dirs = [Path(p).resolve() for p in args.pack_dir] if args.pack_dir else None

    review_groups, dups = _load_realtime_reviews(review_log_path, args.d_aggregate)
    if dups:
        print(f"[信息] 评审日志含 {dups} 条历史显式更正记录，已实时采用最新打分。")

    specs_by_model = _collect_run_specs_by_model(
        blind_dir=blind_dir,
        blind_maps_dir=blind_maps_dir,
        pack_dirs=pack_dirs,
        target_model_arg=args.model,
    )
    target_models = sorted(specs_by_model.keys())

    if not target_models:
        print("没有发现待汇总的盲评映射（leaderboard/blind-maps/*.blind-map.json）或 --pack-dir。", file=sys.stderr)
        return 1

    overlap_map = _compute_combined_overlap_map(runs_dir, specs_by_model)
    scoring_hashes = _compute_scoring_hashes(ROOT)

    sections: dict[str, str] = {}
    verdicts_out: list[dict] = []
    for mid in target_models:
        v, sec = finalize_single_model(
            mid,
            runs_dir=runs_dir,
            blind_dir=blind_dir,
            blind_maps_dir=blind_maps_dir,
            verdicts_dir=verdicts_dir,
            objective_cache_dir=obj_cache_dir,
            scoring_hashes=scoring_hashes,
            review_groups=review_groups,
            overlap_map=overlap_map,
            run_specs=specs_by_model[mid],
            recompute=args.recompute,
            allow_partial=args.allow_partial,
            min_judges=args.min_judges,
            d_aggregate=args.d_aggregate,
            dry_run=args.dry_run,
        )
        if v is not None and sec is not None:
            verdicts_out.append(v)
            sections[v["model"]] = sec
            print(
                f"[已定稿] {v['model']}: 总分={v['mean']['total']:.2f} "
                f"(A={v['mean']['A']:.2f}, B={v['mean']['B']:.2f}, C={v['mean']['C']:.2f}, D={v['mean']['D']:.2f}) "
                f"[cache_hits={v['summary']['objective_cache_hits']}, recomputed={v['summary']['objective_recomputed']}]"
            )

    if not verdicts_out:
        print("没有任何模型满足汇总条件。", file=sys.stderr)
        return 1

    if not args.dry_run:
        # 若只更新单个模型，同时补齐已有其他模型的统一 v5.0 明细表段落
        for vf in sorted(verdicts_dir.glob("*.json")):
            v_other = json.loads(vf.read_text(encoding="utf-8"))
            omid = v_other.get("model")
            if omid and omid not in sections:
                sections[omid] = _render_model_section(v_other)
        write_leaderboard_markdown(leaderboard_path, verdicts_dir, sections)
        print(f"排行榜已更新：{leaderboard_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
