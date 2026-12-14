#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""客观分独立缓存目录读写与历史迁移管理（leaderboard/objective-cache/）。

设计目标：
1. 在完全不修改受 `SCORING_TRACKED_FILES` 保护的 `objective_cache.py` 与 `score_run.py`
   的前提下，将客观分缓存统一落盘至 `leaderboard/objective-cache/<run_name>.json`；
2. 100% 复用 `objective_cache.verify_objective_cache()` 的双指纹与密码学 `attestation` 核验，
   保证既有历史客观分签名零破坏、零漂移、零重算；
3. 自动兼容并按需迁移历史 `runs/<run_name>/评分.json`，同时支持离线凭封存区还原目录统分。
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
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

import objective_cache  # noqa: E402
import score_run  # noqa: E402

DEFAULT_OBJECTIVE_CACHE_DIR = ROOT / "leaderboard" / "objective-cache"

_COPY_IGNORE_DIRS = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".venv", "venv"}
_COPY_IGNORE_SUFFIXES = {
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite3",
    ".pyc",
    ".pyo",
    ".log",
    ".tmp",
}


def _validate_run_name_for_filename(run_name: str) -> str:
    name = str(run_name or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name or name in {".", ".."}:
        raise ValueError(f"非法的客观缓存运行标识: {run_name!r}")
    return name


def cache_file_for_run(run_name: str, cache_dir: Path | None = None) -> Path:
    safe_name = _validate_run_name_for_filename(run_name)
    base = Path(cache_dir).resolve() if cache_dir is not None else DEFAULT_OBJECTIVE_CACHE_DIR.resolve()
    return base / f"{safe_name}.json"


def validate_cache_record_standalone(
    score_obj: dict[str, Any] | None,
    *,
    scoring_hash: str | None = None,
) -> tuple[bool, str]:
    """在不依赖 runs/ 目录时独立核验客观缓存记录的结构、零盲评字段与防篡改 attestation。"""
    if not isinstance(score_obj, dict):
        return False, "invalid_json"
    if any(k in score_obj and score_obj[k] is not None for k in objective_cache.FORBIDDEN_BLIND_FIELDS):
        return False, "contains_blind_fields"
    if score_obj.get("cache_schema_version") != objective_cache.CACHE_SCHEMA_VERSION:
        return False, "schema_upgrade"
    for req in (
        "A_performance",
        "B_conservation_efficiency",
        "C_redteam_security",
        "total_objective_70",
        "run_summary",
        "scoring_hash",
        "deliverables_hash",
        "attestation",
    ):
        if req not in score_obj:
            return False, f"missing_{req}"
    if score_obj.get("finalized") is not True:
        return False, "not_finalized"

    rec_scoring_hash = str(score_obj.get("scoring_hash") or "")
    rec_deliv_hash = str(score_obj.get("deliverables_hash") or "")
    saved_att = score_obj.get("attestation")
    expected_att = objective_cache.compute_attestation(rec_scoring_hash, rec_deliv_hash, score_obj)
    if not saved_att or saved_att != expected_att:
        return False, "tampered"
    if scoring_hash and rec_scoring_hash != scoring_hash:
        return False, "scoring_changed"
    return True, "ok"


def save_objective_cache(
    run_name: str,
    score_record: dict[str, Any],
    *,
    cache_dir: Path | None = None,
    dry_run: bool = False,
) -> Path:
    """将已签名的客观分记录原子写入 leaderboard/objective-cache/<run_name>.json。"""
    ok, reason = validate_cache_record_standalone(score_record)
    if not ok:
        raise ValueError(f"拒绝写入不合法客观分缓存 ({run_name}): {reason}")

    dst = cache_file_for_run(run_name, cache_dir)
    if dry_run:
        return dst

    dst.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(score_record, ensure_ascii=False, indent=2) + "\n"
    tmp_path = dst.with_suffix(dst.suffix + f".tmp.{os.getpid()}")
    tmp_path.write_text(payload, encoding="utf-8")
    os.replace(tmp_path, dst)
    return dst


def load_verified_objective_cache(
    run_name: str,
    *,
    run_dir: Path | None = None,
    cache_dir: Path | None = None,
    scoring_hash: str,
    deliverables_hash: str,
    expected_code_sha256: str | None,
    auto_migrate: bool = True,
    dry_run: bool = False,
) -> tuple[dict[str, Any] | None, str, str]:
    """优先从 leaderboard/objective-cache/ 读取并校验缓存；未命中时兼容读取并迁移旧 runs/*/评分.json。

    返回: (score_record 或 None, 核验原因, 来源标签)
    来源标签取值: "objective-cache" | "legacy-migrated" | "legacy-readonly" | "miss"
    """
    cache_path = cache_file_for_run(run_name, cache_dir)
    last_reason = "cache_missing"

    if cache_path.is_file():
        try:
            cached_obj = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            cached_obj = None
        ok, reason = objective_cache.verify_objective_cache(
            cached_obj,
            expected_code_sha256=expected_code_sha256,
            scoring_hash=scoring_hash,
            deliverables_hash=deliverables_hash,
        )
        if ok and cached_obj is not None:
            return cached_obj, "hit", "objective-cache"
        last_reason = reason

    if run_dir is not None:
        legacy_path = Path(run_dir) / "评分.json"
        if legacy_path.is_file():
            try:
                legacy_obj = json.loads(legacy_path.read_text(encoding="utf-8"))
            except Exception:
                legacy_obj = None
            ok, reason = objective_cache.verify_objective_cache(
                legacy_obj,
                expected_code_sha256=expected_code_sha256,
                scoring_hash=scoring_hash,
                deliverables_hash=deliverables_hash,
            )
            if ok and legacy_obj is not None:
                if auto_migrate and not dry_run:
                    save_objective_cache(run_name, legacy_obj, cache_dir=cache_dir, dry_run=False)
                    return legacy_obj, "hit", "legacy-migrated"
                return legacy_obj, "hit", "legacy-readonly"
            last_reason = reason

    return None, last_reason, "miss"


def _copy_workspace_clean(src_ws: Path, dst_ws: Path) -> None:
    dst_ws.mkdir(parents=True, exist_ok=True)
    for src_file in sorted(src_ws.rglob("*"), key=lambda x: x.relative_to(src_ws).as_posix()):
        if not src_file.is_file():
            continue
        rel = src_file.relative_to(src_ws)
        if any(part in _COPY_IGNORE_DIRS for part in rel.parts):
            continue
        if src_file.suffix.lower() in _COPY_IGNORE_SUFFIXES:
            continue
        target = dst_ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, target)


def score_or_load_run(
    run_dir: Path,
    *,
    run_name: str | None = None,
    cache_dir: Path | None = None,
    recompute: bool = False,
    allow_unpacked: bool = False,
    b2_reliable: bool = True,
    scoring_hash: str | None = None,
    dry_run: bool = False,
    write_legacy_run_dir: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], bool, str]:
    """统一客观分核验与定稿入口（优先读写 leaderboard/objective-cache/）。

    返回: (score_record, raw_result, used_cache, source_tag)
    """
    rdir = Path(run_dir).resolve()
    effective_name = _validate_run_name_for_filename(run_name or rdir.name)
    missing = objective_cache.check_missing_deliverables(rdir)
    if missing:
        raise RuntimeError(f"{effective_name}: 缺少交付物 {', '.join(missing)}")

    proto = json.loads((rdir / "protocol.json").read_text(encoding="utf-8"))
    timing = proto.get("timing") or {}
    is_packed = (proto.get("status") == "packed") or bool(timing.get("end_iso"))
    if not is_packed and not allow_unpacked:
        raise RuntimeError(
            f"{effective_name}: 尚未执行 judge_pack.py 冻结计时与代码快照！选手阶段严禁提前运行客观评分。"
        )

    scoring_hash = scoring_hash or objective_cache.compute_scoring_hash(ROOT)
    deliv_hash, actual_ws_sha = objective_cache.compute_deliverables_hash(rdir)

    recorded_sha = proto.get("code_sha256")
    if recorded_sha and recorded_sha != actual_ws_sha:
        raise RuntimeError(
            f"{effective_name}: 沙盒代码在打包冻结 t1 后被篡改（期望 {recorded_sha[:12]}，实测 {actual_ws_sha[:12]}）！"
        )

    if not recompute:
        cached_sc, _reason, source_tag = load_verified_objective_cache(
            effective_name,
            run_dir=rdir if write_legacy_run_dir else None,
            cache_dir=cache_dir,
            scoring_hash=scoring_hash,
            deliverables_hash=deliv_hash,
            expected_code_sha256=actual_ws_sha,
            auto_migrate=True,
            dry_run=dry_run,
        )
        if cached_sc is not None:
            result_path = rdir / "result.json"
            raw_res = json.loads(result_path.read_text(encoding="utf-8")) if result_path.is_file() else {}
            return cached_sc, raw_res, True, source_tag

    # 未命中缓存或要求强制重算：调用未经修改的 score_run.score_and_finalize_run
    if write_legacy_run_dir and not dry_run:
        sealed_record, result_payload, _ = score_run.score_and_finalize_run(
            rdir,
            recompute=True,
            allow_unpacked=allow_unpacked,
            b2_reliable=b2_reliable,
            scoring_hash=scoring_hash,
        )
    elif not write_legacy_run_dir:
        sealed_record, result_payload, _ = score_run.score_and_finalize_run(
            rdir,
            recompute=True,
            allow_unpacked=allow_unpacked,
            b2_reliable=b2_reliable,
            scoring_hash=scoring_hash,
        )
    else:
        # dry_run 且目标是真实 runs/ 目录：复制到临时沙盒中评估，不污染原目录与缓存目录
        tmp_base = Path(tempfile.mkdtemp(prefix="st_dryrun_eval_"))
        try:
            tmp_rdir = tmp_base / effective_name
            tmp_rdir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(rdir / "protocol.json", tmp_rdir / "protocol.json")
            if (rdir / "token_usage.json").is_file():
                shutil.copy2(rdir / "token_usage.json", tmp_rdir / "token_usage.json")
            _copy_workspace_clean(rdir / "workspace", tmp_rdir / "workspace")
            sealed_record, result_payload, _ = score_run.score_and_finalize_run(
                tmp_rdir,
                recompute=True,
                allow_unpacked=allow_unpacked,
                b2_reliable=b2_reliable,
                scoring_hash=scoring_hash,
            )
        finally:
            shutil.rmtree(tmp_base, ignore_errors=True)

    save_objective_cache(effective_name, sealed_record, cache_dir=cache_dir, dry_run=dry_run)
    return sealed_record, result_payload, False, "recomputed"


def migrate_legacy_caches(
    runs_dir: Path | None = None,
    cache_dir: Path | None = None,
    *,
    scoring_hash: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """将 runs/*/评分.json 中所有签名合法的客观缓存无损迁入 leaderboard/objective-cache/。"""
    rroot = Path(runs_dir).resolve() if runs_dir is not None else (ROOT / "runs").resolve()
    croot = Path(cache_dir).resolve() if cache_dir is not None else DEFAULT_OBJECTIVE_CACHE_DIR.resolve()
    shash = scoring_hash or objective_cache.compute_scoring_hash(ROOT)

    migrated: list[str] = []
    already_valid: list[str] = []
    skipped: list[dict[str, str]] = []

    if not rroot.is_dir():
        return {
            "runs_dir": str(rroot),
            "cache_dir": str(croot),
            "migrated": migrated,
            "already_valid": already_valid,
            "skipped": skipped,
        }

    for rdir in sorted(p for p in rroot.iterdir() if p.is_dir()):
        legacy_path = rdir / "评分.json"
        if not legacy_path.is_file():
            continue
        try:
            deliv_hash, actual_ws_sha = objective_cache.compute_deliverables_hash(rdir)
            legacy_obj = json.loads(legacy_path.read_text(encoding="utf-8"))
        except Exception as e:
            skipped.append({"run": rdir.name, "reason": f"load_error:{e}"})
            continue

        ok, reason = objective_cache.verify_objective_cache(
            legacy_obj,
            expected_code_sha256=actual_ws_sha,
            scoring_hash=shash,
            deliverables_hash=deliv_hash,
        )
        if not ok:
            skipped.append({"run": rdir.name, "reason": reason})
            continue

        dst = cache_file_for_run(rdir.name, croot)
        if dst.is_file():
            try:
                cur_obj = json.loads(dst.read_text(encoding="utf-8"))
                cur_ok, _ = objective_cache.verify_objective_cache(
                    cur_obj,
                    expected_code_sha256=actual_ws_sha,
                    scoring_hash=shash,
                    deliverables_hash=deliv_hash,
                )
            except Exception:
                cur_ok = False
            if cur_ok:
                already_valid.append(rdir.name)
                continue

        save_objective_cache(rdir.name, legacy_obj, cache_dir=croot, dry_run=dry_run)
        migrated.append(rdir.name)

    return {
        "runs_dir": str(rroot),
        "cache_dir": str(croot),
        "migrated": migrated,
        "already_valid": already_valid,
        "skipped": skipped,
    }


def audit_objective_cache_dir(
    cache_dir: Path | None = None,
    *,
    runs_dir: Path | None = None,
    scoring_hash: str | None = None,
) -> tuple[int, list[str]]:
    """审计 leaderboard/objective-cache/ 下所有缓存文件：零盲评字段、签名合法、与运行目录一致。"""
    croot = Path(cache_dir).resolve() if cache_dir is not None else DEFAULT_OBJECTIVE_CACHE_DIR.resolve()
    rroot = Path(runs_dir).resolve() if runs_dir is not None else (ROOT / "runs").resolve()
    shash = scoring_hash or objective_cache.compute_scoring_hash(ROOT)
    issues: list[str] = []
    checked = 0

    if not croot.is_dir():
        return 0, issues

    for cf in sorted(croot.glob("*.json")):
        checked += 1
        run_name = cf.stem
        try:
            obj = json.loads(cf.read_text(encoding="utf-8"))
        except Exception as e:
            issues.append(f"客观缓存 {cf.name} 解析失败: {e}")
            continue

        ok_s, reason_s = validate_cache_record_standalone(obj, scoring_hash=None)
        if not ok_s:
            issues.append(f"客观缓存 {cf.name} 核验失败: {reason_s}")
            continue

        rdir = rroot / run_name
        if rdir.is_dir() and not objective_cache.check_missing_deliverables(rdir):
            try:
                deliv_hash, actual_ws_sha = objective_cache.compute_deliverables_hash(rdir)
                ok_v, reason_v = objective_cache.verify_objective_cache(
                    obj,
                    expected_code_sha256=actual_ws_sha,
                    scoring_hash=shash,
                    deliverables_hash=deliv_hash,
                )
                if not ok_v and reason_v in ("tampered", "contains_blind_fields", "code_sha256_mismatch", "deliverables_changed"):
                    issues.append(f"客观缓存 {cf.name} 与运行目录 {run_name} 不一致: {reason_v}")
            except Exception as e:
                issues.append(f"客观缓存 {cf.name} 交叉核验失败: {e}")

    return checked, issues


def main() -> int:
    ap = argparse.ArgumentParser(description="客观分独立缓存目录（leaderboard/objective-cache/）迁移与核验工具")
    ap.add_argument("--migrate", action="store_true", help="将 runs/*/评分.json 迁入 leaderboard/objective-cache/")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--objective-cache-dir", default=str(DEFAULT_OBJECTIVE_CACHE_DIR))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.migrate:
        rep = migrate_legacy_caches(
            Path(args.runs_dir),
            Path(args.objective_cache_dir),
            dry_run=args.dry_run,
        )
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if not rep["skipped"] else 1

    checked, issues = audit_objective_cache_dir(
        Path(args.objective_cache_dir),
        runs_dir=Path(args.runs_dir),
    )
    print(f"已核验客观缓存文件 {checked} 份。")
    if issues:
        for iss in issues:
            print("  !! " + iss)
        return 1
    print("OK：所有客观缓存文件零盲评字段且签名合法。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
