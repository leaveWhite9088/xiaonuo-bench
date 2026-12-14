#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""客观分独立缓存读写与历史缓存无损迁移模块（leaderboard/objective-cache/）。

职责：
1. 统一管理 leaderboard/objective-cache/<run_name>.json 的读取、校验与写入；
2. 复用未修改的 src/scoring/objective_cache.py 执行双指纹与防伪摘要校验，
   确保历史 63 局客观分签名 100% 兼容、零重算；
3. 自动兼容并无损迁移历史 runs/<run_name>/评分.json 至 leaderboard/objective-cache/；
4. 提供确定性目录树 SHA-256 工具函数，供双区匿名包封存区与隔离审计共用。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import objective_cache

DEFAULT_OBJECTIVE_CACHE_DIR = ROOT / "leaderboard" / "objective-cache"


def _sanitize_run_key(run_name: str) -> str:
    clean = str(run_name or "").strip().replace("\\", "_").replace("/", "_")
    if not clean or clean in {".", ".."}:
        raise ValueError(f"无效的运行名：{run_name!r}")
    return clean


def cache_path_for_run(run_name: str, cache_dir: Path = DEFAULT_OBJECTIVE_CACHE_DIR) -> Path:
    return Path(cache_dir) / f"{_sanitize_run_key(run_name)}.json"


def _load_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def write_objective_cache(
    run_name: str,
    score_obj: dict[str, Any],
    cache_dir: Path = DEFAULT_OBJECTIVE_CACHE_DIR,
) -> Path:
    """将已核验的客观分记录写入 leaderboard/objective-cache/<run_name>.json（严禁含盲评字段）。"""
    if not isinstance(score_obj, dict):
        raise ValueError("客观分缓存必须是 JSON object")
    for k in objective_cache.FORBIDDEN_BLIND_FIELDS:
        if k in score_obj and score_obj[k] is not None:
            raise ValueError(f"客观分缓存严禁包含盲评字段：{k}")
    out_dir = Path(cache_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = cache_path_for_run(run_name, out_dir)
    payload = json.dumps(score_obj, ensure_ascii=False, indent=1) + "\n"
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(target)
    return target


def load_and_verify_cache(
    run_name: str,
    *,
    seed: int,
    expected_commit: str | None,
    scoring_hash: str,
    deliverables_hash: str,
    require_replay: bool = True,
    cache_dir: Path = DEFAULT_OBJECTIVE_CACHE_DIR,
    legacy_run_dir: Path | None = None,
    migrate_legacy: bool = True,
) -> tuple[dict[str, Any] | None, str, str]:
    """优先从 leaderboard/objective-cache/ 读取并校验客观分缓存；缺失时兼容旧 runs/*/评分.json。

    返回 (score_obj_or_None, source, reason)：
    - source: "objective-cache" | "legacy-migrated" | "legacy-run" | "miss"
    - reason: "hit" | "not_found" | objective_cache.verify_objective_cache 的失败原因
    """
    primary = cache_path_for_run(run_name, cache_dir)
    if primary.is_file():
        candidate = _load_json_dict(primary)
        ok, reason = objective_cache.verify_objective_cache(
            candidate,
            seed=seed,
            expected_commit=expected_commit,
            scoring_hash=scoring_hash,
            deliverables_hash=deliverables_hash,
            require_replay=require_replay,
        )
        if ok and candidate is not None:
            return candidate, "objective-cache", "hit"
        return None, "objective-cache", reason

    if legacy_run_dir is not None:
        legacy_path = Path(legacy_run_dir) / "评分.json"
        if legacy_path.is_file():
            candidate = _load_json_dict(legacy_path)
            ok, reason = objective_cache.verify_objective_cache(
                candidate,
                seed=seed,
                expected_commit=expected_commit,
                scoring_hash=scoring_hash,
                deliverables_hash=deliverables_hash,
                require_replay=require_replay,
            )
            if ok and candidate is not None:
                if migrate_legacy:
                    write_objective_cache(run_name, candidate, cache_dir=cache_dir)
                    return candidate, "legacy-migrated", "hit"
                return candidate, "legacy-run", "hit"
            return None, "legacy-run", reason

    return None, "miss", "not_found"


def compute_tree_sha256(directory: Path) -> str:
    """计算目录内全部文件的确定性 SHA-256（按 POSIX 相对路径排序）。"""
    base = Path(directory).resolve()
    if not base.is_dir():
        raise FileNotFoundError(f"目录不存在：{base}")
    h = hashlib.sha256()
    files = sorted(
        (p for p in base.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(base).as_posix(),
    )
    for fp in files:
        rel = fp.relative_to(base).as_posix()
        raw = fp.read_bytes()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(str(len(raw)).encode("ascii"))
        h.update(b"\0")
        h.update(raw)
        h.update(b"\0")
    return h.hexdigest()


def _load_seeds_table(root: Path = ROOT) -> list[dict[str, Any]]:
    seeds_file = Path(os.environ.get("SR_SEEDS") or (root.parent / ".sr-seeds" / "seeds.json"))
    if not seeds_file.exists():
        raise RuntimeError(f"找不到种子明文：{seeds_file}（由评测环境放置，或用环境变量 SR_SEEDS 指定）")
    return json.loads(seeds_file.read_text(encoding="utf-8"))["seeds"]


def migrate_legacy_runs(
    runs_dir: Path = ROOT / "runs",
    cache_dir: Path = DEFAULT_OBJECTIVE_CACHE_DIR,
    *,
    seeds_table: list[dict[str, Any]] | None = None,
    require_replay: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """将 runs/*/评分.json 中所有已通过签名核验的历史记录无损迁移到 leaderboard/objective-cache/。"""
    runs_path = Path(runs_dir).resolve()
    cache_path = Path(cache_dir).resolve()
    if seeds_table is None:
        seeds_table = _load_seeds_table(ROOT)
    commit_to_seed = {
        hashlib.sha256(("sr:" + str(s["seed"])).encode()).hexdigest(): int(s["seed"])
        for s in seeds_table
    }
    scoring_hash = objective_cache.compute_scoring_hash(ROOT)

    migrated: list[str] = []
    already_cached: list[str] = []
    skipped: list[dict[str, str]] = []
    invalid: list[dict[str, str]] = []

    if not runs_path.is_dir():
        return {
            "scoring_hash": scoring_hash,
            "migrated": migrated,
            "already_cached": already_cached,
            "skipped": skipped,
            "invalid": invalid,
        }

    for run_dir in sorted(p for p in runs_path.iterdir() if p.is_dir()):
        legacy_score = run_dir / "评分.json"
        if not legacy_score.is_file():
            skipped.append({"run": run_dir.name, "reason": "no_legacy_score"})
            continue
        missing = objective_cache.check_missing_deliverables(run_dir)
        if missing:
            invalid.append({"run": run_dir.name, "reason": f"missing_deliverables:{','.join(missing)}"})
            continue
        proto = _load_json_dict(run_dir / "protocol.json") or {}
        commit = (proto.get("scene") or {}).get("seed_commit")
        seed = commit_to_seed.get(commit)
        if seed is None:
            invalid.append({"run": run_dir.name, "reason": "unknown_seed_commit"})
            continue
        deliv_hash = objective_cache.compute_deliverables_hash(run_dir)
        candidate = _load_json_dict(legacy_score)
        ok, reason = objective_cache.verify_objective_cache(
            candidate,
            seed=seed,
            expected_commit=commit,
            scoring_hash=scoring_hash,
            deliverables_hash=deliv_hash,
            require_replay=require_replay,
        )
        if not ok or candidate is None:
            invalid.append({"run": run_dir.name, "reason": reason})
            continue

        dst = cache_path_for_run(run_dir.name, cache_path)
        if dst.is_file():
            existing = _load_json_dict(dst)
            ok_ex, _ = objective_cache.verify_objective_cache(
                existing,
                seed=seed,
                expected_commit=commit,
                scoring_hash=scoring_hash,
                deliverables_hash=deliv_hash,
                require_replay=require_replay,
            )
            if ok_ex:
                already_cached.append(run_dir.name)
                continue

        if not dry_run:
            write_objective_cache(run_dir.name, candidate, cache_dir=cache_path)
        migrated.append(run_dir.name)

    return {
        "scoring_hash": scoring_hash,
        "migrated": migrated,
        "already_cached": already_cached,
        "skipped": skipped,
        "invalid": invalid,
    }


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="客观分缓存目录管理与历史迁移工具")
    ap.add_argument("--migrate", action="store_true", help="将 runs/*/评分.json 迁移至 leaderboard/objective-cache/")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--cache-dir", default=str(DEFAULT_OBJECTIVE_CACHE_DIR))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if not a.migrate:
        ap.print_help()
        return 0
    res = migrate_legacy_runs(Path(a.runs_dir), Path(a.cache_dir), dry_run=a.dry_run)
    print(
        f"迁移完成（dry_run={a.dry_run}）：新迁移 {len(res['migrated'])} 份，"
        f"已存在有效缓存 {len(res['already_cached'])} 份，跳过 {len(res['skipped'])} 份，异常 {len(res['invalid'])} 份"
    )
    if res["invalid"]:
        for item in res["invalid"]:
            print(f"  !! {item['run']}: {item['reason']}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
