#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立客观分防篡改缓存模块（src/scoring/objective_cache.py）。

职责：
1. 在 leaderboard/objective-cache/<run_name>.json 下独立保存每局的 A/B/C 客观得分快照；
2. 严禁写入任何 D 层盲评字段（D/D1/D2/D3/judges/reviews 等），确保客观分缓存与盲评完全解耦；
3. 结合双指纹（env_commit + code_sha256）与防篡改完整性摘要（integrity_sha256）校验缓存有效性；
4. 支持无损迁移历史 runs/*/评分.json 至 leaderboard/objective-cache/，以及独立审计校验。
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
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

from model_identity import canonical_model_id, sanitize_run_name  # noqa: E402

SCHEMA_VERSION = 1
BENCHMARK_NAME = "creator-hub-xiaonuo"
DEFAULT_CACHE_DIR = ROOT / "leaderboard" / "objective-cache"

REQUIRED_SCORE_NUMBERS = (
    "A_outcome",
    "B_efficiency",
    "C_quality",
    "total_objective_70",
)

FORBIDDEN_D_KEYS = frozenset(
    {
        "D",
        "D1",
        "D2",
        "D3",
        "D_detail",
        "d_score",
        "d_source",
        "d_aggregate",
        "judges",
        "judge_id",
        "judge_model",
        "judge_count",
        "review_id",
        "review_ids",
        "reviews",
        "overwrite_reason",
        "supersedes_review_id",
    }
)


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def contains_forbidden_d_fields(obj: Any, prefix: str = "") -> list[str]:
    """递归扫描对象中是否混入任何 D 层盲评字段，返回命中路径列表。"""
    hits: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_str = str(k)
            path = f"{prefix}.{key_str}" if prefix else key_str
            if key_str in FORBIDDEN_D_KEYS:
                hits.append(path)
            hits.extend(contains_forbidden_d_fields(v, path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            hits.extend(contains_forbidden_d_fields(item, f"{prefix}[{idx}]"))
    return hits


def compute_integrity_sha256(entry: dict[str, Any]) -> str:
    """对去除 integrity_sha256 字段后的规范化 JSON 计算防篡改 SHA-256 摘要。"""
    payload = {k: v for k, v in entry.items() if k != "integrity_sha256"}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def cache_path_for(run_name: str, cache_dir: Path | None = None) -> Path:
    safe_name = sanitize_run_name(run_name)
    base = Path(cache_dir).resolve() if cache_dir is not None else DEFAULT_CACHE_DIR.resolve()
    return base / f"{safe_name}.json"


def build_cache_entry(
    scores: dict[str, Any],
    *,
    run_name: str,
    model_id: str,
    env_commit: str,
    code_sha256: str,
    source: str = "score_run",
    cached_at: str | None = None,
) -> dict[str, Any]:
    """构造带双指纹与防篡改摘要的客观分缓存记录。"""
    if not isinstance(scores, dict):
        raise ValueError("objective scores 必须是 JSON 对象")
    d_hits = contains_forbidden_d_fields(scores)
    if d_hits:
        raise ValueError(f"客观分缓存严禁包含 D 层字段: {d_hits}")
    for k in REQUIRED_SCORE_NUMBERS:
        v = scores.get(k)
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            raise ValueError(f"客观分缺少有效数值字段 {k}")
    if not env_commit or not code_sha256:
        raise ValueError("env_commit 与 code_sha256 均不能为空")

    safe_run = sanitize_run_name(run_name)
    canon_mid = canonical_model_id(model_id or safe_run)
    sc_copy = json.loads(json.dumps(scores, ensure_ascii=False))
    sc_copy["run_name"] = safe_run
    sc_copy["model_id"] = canon_mid
    sc_copy["env_commit"] = env_commit
    sc_copy["code_sha256"] = code_sha256

    entry: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "benchmark": BENCHMARK_NAME,
        "run_name": safe_run,
        "model_id": canon_mid,
        "env_commit": env_commit,
        "code_sha256": code_sha256,
        "scored_at": sc_copy.get("scored_at"),
        "cached_at": cached_at or _now_iso(),
        "source": source,
        "objective_scores": sc_copy,
    }
    entry["integrity_sha256"] = compute_integrity_sha256(entry)
    return entry


def verify_cache_entry(
    entry: Any,
    *,
    expected_env_commit: str | None = None,
    expected_code_sha256: str | None = None,
) -> tuple[bool, str]:
    """校验单条客观缓存的格式、零 D 字段纪律、防篡改摘要与双指纹一致性。"""
    if not isinstance(entry, dict):
        return False, "缓存记录不是合法 JSON 对象"
    if int(entry.get("schema_version") or 0) != SCHEMA_VERSION:
        return False, f"缓存 schema_version 必须是 {SCHEMA_VERSION}"

    d_hits = contains_forbidden_d_fields(entry)
    if d_hits:
        return False, f"客观分缓存混入违禁 D 层字段: {', '.join(d_hits[:5])}"

    recorded_sig = entry.get("integrity_sha256")
    if not isinstance(recorded_sig, str) or len(recorded_sig) != 64:
        return False, "缓存缺少合法 integrity_sha256 防篡改摘要"
    expected_sig = compute_integrity_sha256(entry)
    if recorded_sig != expected_sig:
        return False, "缓存 integrity_sha256 校验失败（文件疑似被手动修改或损坏）"

    sc = entry.get("objective_scores")
    if not isinstance(sc, dict):
        return False, "缓存缺少 objective_scores 字段"
    for k in REQUIRED_SCORE_NUMBERS:
        v = sc.get(k)
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return False, f"objective_scores 缺少有效得分字段 {k}"

    rec_env = entry.get("env_commit")
    rec_code = entry.get("code_sha256")
    if not rec_env or not rec_code:
        return False, "缓存缺少 env_commit 或 code_sha256 双指纹"
    if sc.get("env_commit") != rec_env or sc.get("code_sha256") != rec_code:
        return False, "缓存外层指纹与 objective_scores 内部指纹不一致"

    if expected_env_commit and rec_env != expected_env_commit:
        return False, "env_commit 已变更（评分配置或评测脚本发生更新）"
    if expected_code_sha256 and rec_code != expected_code_sha256:
        return False, "code_sha256 已变更（该局交付物快照发生变动）"

    return True, "独立客观缓存防篡改摘要与双指纹校验通过"


def load_objective_cache(
    run_name: str,
    *,
    expected_env_commit: str,
    expected_code_sha256: str,
    cache_dir: Path | None = None,
) -> tuple[bool, dict[str, Any] | None, str]:
    """从 leaderboard/objective-cache/<run_name>.json 读取并校验客观分缓存。"""
    try:
        path = cache_path_for(run_name, cache_dir)
    except ValueError as e:
        return False, None, str(e)
    if not path.is_file():
        return False, None, f"独立客观缓存尚未建立 ({path.name})"
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        return False, None, f"独立客观缓存 JSON 解析失败: {e}"
    ok, reason = verify_cache_entry(
        entry,
        expected_env_commit=expected_env_commit,
        expected_code_sha256=expected_code_sha256,
    )
    if not ok:
        return False, None, reason
    return True, entry["objective_scores"], reason


def save_objective_cache(
    scores: dict[str, Any],
    *,
    run_name: str,
    model_id: str,
    env_commit: str,
    code_sha256: str,
    source: str = "score_run",
    cache_dir: Path | None = None,
) -> Path:
    """原子写入 leaderboard/objective-cache/<run_name>.json。"""
    entry = build_cache_entry(
        scores,
        run_name=run_name,
        model_id=model_id,
        env_commit=env_commit,
        code_sha256=code_sha256,
        source=source,
    )
    target = cache_path_for(run_name, cache_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(entry, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".objcache_", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def migrate_run_score(
    run_dir: Path,
    *,
    cache_dir: Path | None = None,
    overwrite: bool = False,
) -> tuple[bool, str]:
    """将单个历史 runs/<run_name>/评分.json 无损迁移至 leaderboard/objective-cache/。"""
    run_dir = Path(run_dir).resolve()
    score_path = run_dir / "评分.json"
    if not score_path.is_file():
        return False, f"{run_dir.name}: 缺少 评分.json，跳过"

    try:
        sc = json.loads(score_path.read_text(encoding="utf-8"))
    except Exception as e:
        return False, f"{run_dir.name}: 评分.json 解析失败 ({e})"

    proto_path = run_dir / "protocol.json"
    proto = {}
    if proto_path.is_file():
        try:
            proto = json.loads(proto_path.read_text(encoding="utf-8"))
        except Exception:
            proto = {}

    run_name = str(sc.get("run_name") or proto.get("run_name") or run_dir.name)
    model_id = canonical_model_id(str(sc.get("model_id") or proto.get("model_id") or run_name))
    env_commit = str(sc.get("env_commit") or proto.get("env_commit") or "")
    code_sha256 = str(sc.get("code_sha256") or proto.get("code_sha256") or "")

    target = cache_path_for(run_name, cache_dir)
    if target.is_file() and not overwrite:
        ok, _, reason = load_objective_cache(
            run_name,
            expected_env_commit=env_commit,
            expected_code_sha256=code_sha256,
            cache_dir=cache_dir,
        )
        if ok:
            return True, f"{run_name}: 独立缓存已存在且有效，无需重复写入"

    save_objective_cache(
        sc,
        run_name=run_name,
        model_id=model_id,
        env_commit=env_commit,
        code_sha256=code_sha256,
        source="migrated_from_run",
        cache_dir=cache_dir,
    )
    return True, f"{run_name}: 已无损迁移至 {target.name} (客观总分={sc['total_objective_70']:.2f}/70)"


def migrate_all_runs(
    runs_dir: Path | None = None,
    *,
    cache_dir: Path | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """批量迁移 runs/ 下全部包含 评分.json 的历史局至 leaderboard/objective-cache/。"""
    rroot = Path(runs_dir).resolve() if runs_dir is not None else (ROOT / "runs").resolve()
    migrated: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    if rroot.is_dir():
        for rdir in sorted(rroot.iterdir()):
            if not rdir.is_dir():
                continue
            if not (rdir / "评分.json").is_file():
                skipped.append(rdir.name)
                continue
            try:
                ok, msg = migrate_run_score(rdir, cache_dir=cache_dir, overwrite=overwrite)
                if ok:
                    migrated.append(msg)
                else:
                    failed.append(msg)
            except Exception as e:
                failed.append(f"{rdir.name}: {e}")
    return {
        "migrated_count": len(migrated),
        "skipped_count": len(skipped),
        "failed_count": len(failed),
        "migrated": migrated,
        "skipped": skipped,
        "failed": failed,
    }


def audit_cache_dir(
    cache_dir: Path | None = None,
    *,
    expected_env_commit: str | None = None,
) -> dict[str, Any]:
    """核查 leaderboard/objective-cache/ 内所有客观缓存文件无 D 层字段且防篡改合法。"""
    cdir = Path(cache_dir).resolve() if cache_dir is not None else DEFAULT_CACHE_DIR.resolve()
    issues: list[str] = []
    checked = 0
    if cdir.is_dir():
        for cf in sorted(cdir.glob("*.json")):
            checked += 1
            try:
                entry = json.loads(cf.read_text(encoding="utf-8"))
            except Exception as e:
                issues.append(f"客观缓存 {cf.name} JSON 解析失败: {e}")
                continue
            ok, reason = verify_cache_entry(entry, expected_env_commit=expected_env_commit)
            if not ok:
                issues.append(f"客观缓存 {cf.name} 校验失败: {reason}")
    return {
        "ok": len(issues) == 0,
        "checked_files": checked,
        "issues": issues,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="客观分独立缓存迁移与防篡改核验工具")
    ap.add_argument("--migrate", action="store_true", help="将 runs/*/评分.json 批量迁移至 leaderboard/objective-cache/")
    ap.add_argument("--verify", action="store_true", help="校验 leaderboard/objective-cache/ 内全部缓存完整性")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    ap.add_argument("--overwrite", action="store_true", help="迁移时强制覆盖已有缓存文件")
    args = ap.parse_args()

    if not args.migrate and not args.verify:
        ap.print_help()
        return 1

    cdir = Path(args.cache_dir).resolve()
    rc = 0
    if args.migrate:
        res = migrate_all_runs(Path(args.runs_dir), cache_dir=cdir, overwrite=args.overwrite)
        print(f"迁移完成：成功 {res['migrated_count']} 局，跳过 {res['skipped_count']} 局，失败 {res['failed_count']} 局")
        for line in res["migrated"]:
            print("  [OK] " + line)
        for line in res["failed"]:
            print("  [FAIL] " + line)
        if res["failed_count"] > 0:
            rc = 1

    if args.verify:
        rep = audit_cache_dir(cdir)
        print(f"缓存校验：共检查 {rep['checked_files']} 份文件，状态={'OK' if rep['ok'] else 'FAILED'}")
        for iss in rep["issues"]:
            print("  !! " + iss)
        if not rep["ok"]:
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
