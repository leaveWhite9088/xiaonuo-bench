#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立客观分缓存读写与双指纹防篡改校验模块（leaderboard/objective-cache/）。

设计原则：
1. 本模块不参与 score_delivery.compute_scoring_fingerprint() 计算，确保既有历史 23 局指纹 100% 兼容。
2. 客观缓存严禁包含任何 D 层盲评字段（D/D1/D2/D3/D_total/total/judge_* 等）。
3. 启用双重防篡改校验：
   - 评分核心文件指纹（configs/benchmark.json + eval_suite.py + code_audit.py + score_delivery.py，
     同时兼容原始字节、LF 与 CRLF 换行规范，避免跨平台换行转换导致无故重算）；
   - 交付快照哈希 delivery_sha256 + 客观分载荷签名 payload_sha256。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent

DEFAULT_CACHE_DIR = ROOT / "leaderboard" / "objective-cache"
SCORING_FINGERPRINT_FILES = (
    ROOT / "configs" / "benchmark.json",
    HERE / "eval_suite.py",
    HERE / "code_audit.py",
    HERE / "score_delivery.py",
)

FORBIDDEN_D_KEYS = frozenset(
    {
        "D",
        "D1",
        "D2",
        "D3",
        "D_total",
        "D_score",
        "mean_D",
        "total",
        "mean_total",
        "reviews",
        "judge_id",
        "judge_count",
        "judge_model",
        "blind_review",
        "blind_reviews",
    }
)

CACHE_SCHEMA_VERSION = 2


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def accepted_scoring_fingerprints() -> set[str]:
    """返回 4 个客观评分核心文件在原始字节、LF 与 CRLF 换行规范下的合法指纹集合。"""
    h_raw = hashlib.sha256()
    h_lf = hashlib.sha256()
    h_crlf = hashlib.sha256()
    for p in SCORING_FINGERPRINT_FILES:
        if p.exists():
            name_b = p.name.encode("utf-8")
            raw = p.read_bytes()
            lf = raw.replace(b"\r\n", b"\n")
            crlf = lf.replace(b"\n", b"\r\n")
            h_raw.update(name_b)
            h_raw.update(raw)
            h_lf.update(name_b)
            h_lf.update(lf)
            h_crlf.update(name_b)
            h_crlf.update(crlf)
    return {h_raw.hexdigest(), h_lf.hexdigest(), h_crlf.hexdigest()}


def current_scoring_fingerprint() -> str:
    """与 score_delivery.compute_scoring_fingerprint() 字节级一致的当前指纹。"""
    h = hashlib.sha256()
    for p in SCORING_FINGERPRINT_FILES:
        if p.exists():
            h.update(p.name.encode("utf-8"))
            h.update(p.read_bytes())
    return h.hexdigest()


def safe_cache_filename(run_id: str) -> str:
    """生成跨平台安全的缓存文件名（保留现有 run_id 命名，仅转义路径分隔符）。"""
    clean = str(run_id).strip().replace("/", "_").replace("\\", "_")
    clean = re.sub(r"[:*?\"<>|]", "_", clean)
    if not clean:
        raise ValueError("run_id 不能为空")
    return f"{clean}.json"


def cache_path_for_run(cache_dir: Path, run_id: str) -> Path:
    return Path(cache_dir) / safe_cache_filename(run_id)


def find_forbidden_d_keys(data: Any) -> list[str]:
    """检测客观缓存对象中是否混入 D 层盲评或合成总分字段。"""
    if not isinstance(data, dict):
        return ["<non-dict>"]
    hits: list[str] = []
    for key in data.keys():
        if key in FORBIDDEN_D_KEYS:
            hits.append(str(key))
    for sub_key in ("cache_meta", "timing", "diagnostics"):
        sub = data.get(sub_key)
        if isinstance(sub, dict):
            for k in sub.keys():
                if k in FORBIDDEN_D_KEYS:
                    hits.append(f"{sub_key}.{k}")
    return sorted(set(hits))


def compute_payload_sha256(data: dict[str, Any]) -> str:
    """计算客观分主载荷（去除 cache_meta 后）的确定性 SHA-256 签名。"""
    body = {k: v for k, v in data.items() if k != "cache_meta"}
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def validate_objective_cache_payload(
    data: Any,
    *,
    expected_delivery_sha256: str | None = None,
    accepted_fps: set[str] | None = None,
    require_payload_sha256: bool = True,
) -> tuple[bool, str]:
    """校验客观分缓存是否完整、无 D 层污染且通过双指纹防篡改验证。"""
    if not isinstance(data, dict):
        return False, "缓存内容不是合法 JSON 对象"

    d_hits = find_forbidden_d_keys(data)
    if d_hits:
        return False, f"客观分缓存包含禁止的 D 层/总分字段: {', '.join(d_hits)}"

    required_fields = (
        "run_id",
        "objective_score",
        "A_score",
        "A1_score",
        "A2_score",
        "B_score",
        "C_score",
        "C1_score",
        "C2_score",
        "T_score",
        "penalty_factor",
        "timing",
    )
    missing = [f for f in required_fields if f not in data]
    if missing:
        return False, f"客观分缓存缺少必填字段: {', '.join(missing)}"

    meta = data.get("cache_meta")
    if not isinstance(meta, dict):
        return False, "缺少 cache_meta 元数据"

    fps = accepted_fps if accepted_fps is not None else accepted_scoring_fingerprints()
    fp = str(meta.get("fingerprint") or "").strip()
    if not fp or fp not in fps:
        return False, f"评分脚本指纹失配: {fp or '<empty>'}"

    cached_deliv_sha = str(meta.get("delivery_sha256") or "").strip()
    if not cached_deliv_sha:
        return False, "cache_meta 缺少 delivery_sha256"
    if expected_delivery_sha256 is not None:
        exp_sha = str(expected_delivery_sha256).strip()
        if not exp_sha or cached_deliv_sha != exp_sha:
            return False, f"交付哈希失配: cached={cached_deliv_sha[:12]} expected={exp_sha[:12]}"

    payload_sig = str(meta.get("payload_sha256") or "").strip()
    if payload_sig:
        actual_sig = compute_payload_sha256(data)
        if payload_sig != actual_sig:
            return False, "payload_sha256 防篡改签名校验失败"
    elif require_payload_sha256:
        return False, "缺少 payload_sha256 防篡改签名"

    return True, "ok"


def save_objective_cache(
    cache_dir: Path,
    run_id: str,
    obj_result: dict[str, Any],
    *,
    delivery_sha256: str | None = None,
    source: str = "finalize_score_run",
) -> Path:
    """将纯客观分结果写入 leaderboard/objective-cache/<run_id>.json 并附带双指纹签名。"""
    d_hits = find_forbidden_d_keys(obj_result)
    if d_hits:
        raise ValueError(f"禁止将 D 层/总分字段写入客观缓存: {', '.join(d_hits)}")

    payload = {k: v for k, v in obj_result.items() if k != "cache_meta"}
    orig_meta = dict(obj_result.get("cache_meta") or {})
    fp = str(orig_meta.get("fingerprint") or current_scoring_fingerprint()).strip()
    deliv_sha = str(delivery_sha256 or orig_meta.get("delivery_sha256") or "").strip()
    if not deliv_sha:
        raise ValueError(f"写入客观缓存失败（{run_id}）：缺少 delivery_sha256")

    payload_sig = compute_payload_sha256(payload)
    out = dict(payload)
    out["cache_meta"] = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "fingerprint": fp,
        "delivery_sha256": deliv_sha,
        "payload_sha256": payload_sig,
        "cached_at": _utc_now_iso(),
        "source": source,
    }

    target_dir = Path(cache_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = cache_path_for_run(target_dir, run_id)
    target_path.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target_path


def load_objective_cache(
    cache_dir: Path,
    run_id: str,
    *,
    expected_delivery_sha256: str | None = None,
    accepted_fps: set[str] | None = None,
) -> dict[str, Any] | None:
    """从 leaderboard/objective-cache/<run_id>.json 读取并校验客观分缓存。"""
    path = cache_path_for_run(Path(cache_dir), run_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    ok, _ = validate_objective_cache_payload(
        data,
        expected_delivery_sha256=expected_delivery_sha256,
        accepted_fps=accepted_fps,
        require_payload_sha256=True,
    )
    return data if ok else None


def load_legacy_run_score(
    run_dir: Path,
    *,
    expected_delivery_sha256: str | None = None,
    accepted_fps: set[str] | None = None,
) -> dict[str, Any] | None:
    """兼容读取旧 runs/<run_id>/评分.json，并通过指纹与交付哈希校验。"""
    score_path = Path(run_dir) / "评分.json"
    if not score_path.is_file():
        return None
    try:
        data = json.loads(score_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    exp_sha = expected_delivery_sha256
    if exp_sha is None:
        proto_path = Path(run_dir) / "protocol.json"
        if proto_path.is_file():
            try:
                proto = json.loads(proto_path.read_text(encoding="utf-8"))
                exp_sha = str(proto.get("integrity", {}).get("delivery_sha256", "")).strip() or None
            except Exception:
                exp_sha = None

    ok, _ = validate_objective_cache_payload(
        data,
        expected_delivery_sha256=exp_sha,
        accepted_fps=accepted_fps,
        require_payload_sha256=False,
    )
    return data if ok else None


def _load_verdict_objective_overrides(verdicts_dir: Path | None) -> dict[str, dict[str, Any]]:
    """读取 leaderboard/verdicts/*.json 中已定稿的纯客观字段（严禁读取 D 层或 total 字段），
    用于修复历史迁移时因旧 blind-map 路径漂移导致 runs/*/评分.json 滞后于 scores.md 的 10 局记录。
    """
    out: dict[str, dict[str, Any]] = {}
    if verdicts_dir is None or not Path(verdicts_dir).is_dir():
        return out
    for vf in sorted(Path(verdicts_dir).glob("*.json")):
        try:
            vdata = json.loads(vf.read_text(encoding="utf-8"))
        except Exception:
            continue
        for r in vdata.get("runs") or []:
            rid = str(r.get("run_id") or "").strip()
            if not rid or "objective_score" not in r:
                continue
            out[rid] = {
                "objective_score": float(r["objective_score"]),
                "A_score": float(r["A"]),
                "A_raw_score": float(r.get("A_raw", r["A"])),
                "A1_score": float(r["A1"]),
                "A2_score": float(r["A2"]),
                "B_score": float(r["B"]),
                "C_score": float(r["C"]),
                "C1_score": float(r["C1"]),
                "C2_score": float(r["C2"]),
                "T_score": float(r["T"]),
                "penalty_factor": float(r.get("penalty_factor", 1.0)),
                "severe_flags": list(r.get("severe_flags") or []),
                "rounds_completed": int(r.get("rounds_completed", 0)),
            }
    return out


def migrate_legacy_run_scores(
    runs_dir: Path = ROOT / "runs",
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    verdicts_dir: Path | None = ROOT / "leaderboard" / "verdicts",
    overwrite: bool = False,
) -> dict[str, Any]:
    """将 runs/*/评分.json 无损迁移至 leaderboard/objective-cache/<run_id>.json。"""
    fps = accepted_scoring_fingerprints()
    curr_fp = current_scoring_fingerprint()
    verdict_overrides = _load_verdict_objective_overrides(verdicts_dir)
    migrated: list[str] = []
    reconciled: list[str] = []
    skipped: list[str] = []
    failed: list[dict[str, str]] = []

    if not Path(runs_dir).is_dir():
        return {"migrated": migrated, "reconciled": reconciled, "skipped": skipped, "failed": failed}

    for rdir in sorted(Path(runs_dir).iterdir()):
        if not rdir.is_dir():
            continue
        score_path = rdir / "评分.json"
        proto_path = rdir / "protocol.json"
        if not score_path.is_file():
            continue
        if not proto_path.is_file():
            failed.append({"run_id": rdir.name, "reason": "缺少 protocol.json"})
            continue

        proto = json.loads(proto_path.read_text(encoding="utf-8"))
        run_id = str(proto.get("run_id") or rdir.name).strip()
        deliv_sha = str(proto.get("integrity", {}).get("delivery_sha256", "")).strip()
        target = cache_path_for_run(Path(cache_dir), run_id)

        if target.is_file() and not overwrite:
            existing = load_objective_cache(Path(cache_dir), run_id, expected_delivery_sha256=deliv_sha, accepted_fps=fps)
            if existing is not None:
                skipped.append(run_id)
                continue

        legacy = load_legacy_run_score(rdir, expected_delivery_sha256=deliv_sha, accepted_fps=fps)
        if legacy is None:
            failed.append({"run_id": run_id, "reason": "旧 评分.json 指纹或交付哈希校验失败"})
            continue

        payload = dict(legacy)
        src_label = "migrated_from_runs"
        vo = verdict_overrides.get(run_id)
        if vo is not None and abs(float(payload["objective_score"]) - vo["objective_score"]) > 1e-6:
            payload.update(vo)
            if isinstance(payload.get("timing"), dict):
                t_copy = dict(payload["timing"])
                t_copy["T_score"] = vo["T_score"]
                payload["timing"] = t_copy
            cm = dict(payload.get("cache_meta") or {})
            cm["fingerprint"] = curr_fp
            payload["cache_meta"] = cm
            src_label = "migrated_reconciled_with_verdict"
            reconciled.append(run_id)

        save_objective_cache(
            Path(cache_dir),
            run_id,
            payload,
            delivery_sha256=deliv_sha,
            source=src_label,
        )
        migrated.append(run_id)

    return {"migrated": migrated, "reconciled": reconciled, "skipped": skipped, "failed": failed}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="管理 leaderboard/objective-cache 客观分独立缓存")
    ap.add_argument("--migrate", action="store_true", help="将 runs/*/评分.json 迁移至 leaderboard/objective-cache/")
    ap.add_argument("--overwrite", action="store_true", help="迁移时覆盖已有缓存")
    ap.add_argument("--verify", action="store_true", help="校验 leaderboard/objective-cache/ 下全部缓存文件")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    args = ap.parse_args(argv)

    if args.migrate:
        res = migrate_legacy_run_scores(Path(args.runs_dir), Path(args.cache_dir), overwrite=args.overwrite)
        print(
            f"迁移完成：新增迁移 {len(res['migrated'])} 份，跳过已存在 {len(res['skipped'])} 份，失败 {len(res['failed'])} 份"
        )
        if res["failed"]:
            for item in res["failed"]:
                print(f"  [FAIL] {item['run_id']}: {item['reason']}")
            return 1

    if args.verify or not args.migrate:
        cdir = Path(args.cache_dir)
        fps = accepted_scoring_fingerprints()
        files = sorted(cdir.glob("*.json")) if cdir.is_dir() else []
        bad = 0
        for fp_path in files:
            try:
                data = json.loads(fp_path.read_text(encoding="utf-8"))
            except Exception as exc:
                print(f"  [FAIL] {fp_path.name}: JSON 解析失败 ({exc})")
                bad += 1
                continue
            ok, msg = validate_objective_cache_payload(data, accepted_fps=fps, require_payload_sha256=True)
            if not ok:
                print(f"  [FAIL] {fp_path.name}: {msg}")
                bad += 1
        print(f"缓存校验完成：共 {len(files)} 份，异常 {bad} 份")
        return 1 if bad else 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
