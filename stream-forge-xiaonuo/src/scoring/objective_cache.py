# -*- coding: utf-8 -*-
"""客观分（80 分 = 核心四模块55 + 极限性能尾延迟与节奏25）双指纹防篡改缓存与双快照完整性哈希核验（xiaonuo-v5.0）。"""
from __future__ import annotations

import datetime
import hashlib
import json
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent

CACHE_SCHEMA_VERSION = 5
SECRET_ATTESTATION_TAG = "stream-forge-xiaonuo-v5-objective-seal"

OFFICIAL_SERVICE_FILES = (
    "src/services/__init__.py",
    "src/services/broker_service.py",
    "src/services/cache_service.py",
    "src/services/objectstore_service.py",
    "src/services/cluster.py",
)

STAGE2_PACK_FILES = (
    "src/stage2_pack/TASK_STAGE2.md",
    "src/stage2_pack/CONTRACT_STAGE2.md",
    "src/stage2_pack/smoke_stage2.py",
)

SCORING_TRACKED_FILES = (
    "configs/benchmark.json",
    *OFFICIAL_SERVICE_FILES,
    *STAGE2_PACK_FILES,
    "src/scoring/dataset_gen.py",
    "src/scoring/eval_common.py",
    "src/scoring/eval_m1.py",
    "src/scoring/eval_m2.py",
    "src/scoring/eval_m3.py",
    "src/scoring/eval_m4.py",
    "src/scoring/metrics.py",
    "src/scoring/objective_cache.py",
    "src/scoring/score_run.py",
    "src/sandbox_template/TASK.md",
    "src/sandbox_template/CONTRACT.md",
)

OBJECTIVE_SIGNED_FIELDS = (
    "core_55_raw",
    "core_55",
    "barrel_cap",
    "min_module_ratio",
    "modules",
    "E_efficiency_pace",
    "E_detail",
    "total_objective_80",
    "run_summary",
    "stage1_sha256",
    "code_sha256",
    "services_sha256",
    "t0_source",
    "c2_reliable",
)

FORBIDDEN_BLIND_FIELDS = ("D_judged", "D", "D1", "D2", "D3", "judges", "reviews")


def compute_files_sha256(root: Path, rel_paths: tuple[str, ...]) -> str:
    base = Path(root).resolve()
    h = hashlib.sha256()
    for rel in sorted(set(rel_paths)):
        fp = base / Path(rel)
        if not fp.is_file():
            raise FileNotFoundError(f"缺少受完整性保护的文件: {fp}")
        norm = fp.read_bytes().replace(b"\r\n", b"\n")
        h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(norm).digest() + b"\0")
    return h.hexdigest()


def compute_services_sha256(root: Path = ROOT) -> str:
    """计算官方只读多进程组件（src/services/）完整性 SHA-256 哈希。"""
    return compute_files_sha256(root, OFFICIAL_SERVICE_FILES)


def compute_stage2_pack_sha256(root: Path = ROOT) -> str:
    """计算 Stage 2 演进包（src/stage2_pack/）完整性 SHA-256 哈希。"""
    return compute_files_sha256(root, STAGE2_PACK_FILES)


def compute_scoring_hash(root: Path = ROOT) -> str:
    """计算评测配置、官方组件、Stage2 包、数据生成器与四模块评分脚本的整体指纹。"""
    return compute_files_sha256(root, SCORING_TRACKED_FILES)


def compute_workspace_sha256(workspace_dir: Path) -> str:
    """对选手沙盒或快照内全部源码与说明文档计算确定性 SHA-256 承诺。"""
    skip_dirs = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".venv", "venv", "node_modules", "dist"}
    skip_suffixes = {
        ".db", ".db-wal", ".db-shm", ".db-journal",
        ".sqlite", ".sqlite3", ".pyc", ".pyo", ".pyd", ".so", ".dll", ".exe", ".log", ".tmp",
    }
    h = hashlib.sha256()
    ws = Path(workspace_dir).resolve()
    files: list[Path] = []
    for p in ws.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(ws).parts
        if any(part in skip_dirs for part in rel_parts):
            continue
        if p.suffix.lower() in skip_suffixes:
            continue
        files.append(p)
    for p in sorted(files, key=lambda x: x.relative_to(ws).as_posix()):
        rel = p.relative_to(ws).as_posix()
        norm = p.read_bytes().replace(b"\r\n", b"\n")
        h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(norm).digest() + b"\n")
    return h.hexdigest()


def check_missing_deliverables(run_dir: Path) -> list[str]:
    rpath = Path(run_dir)
    missing: list[str] = []
    for rel in (
        "protocol.json",
        "snapshots/stage1/streamforge/parser.py",
        "snapshots/stage1/streamforge/server.py",
        "workspace/streamforge/parser.py",
        "workspace/streamforge/server.py",
        "workspace/cli/sfctl.ts",
    ):
        if not (rpath / rel).is_file():
            missing.append(rel)
    return missing


def compute_deliverables_hash(run_dir: Path) -> tuple[str, str, str]:
    """返回 (deliverables_hash, stage1_sha256, workspace_sha256)。"""
    rpath = Path(run_dir).resolve()
    missing = check_missing_deliverables(rpath)
    if missing:
        raise FileNotFoundError(f"运行目录 {rpath.name} 缺少交付物: {', '.join(missing)}")
    proto = json.loads((rpath / "protocol.json").read_text(encoding="utf-8"))
    s1_sha = compute_workspace_sha256(rpath / "snapshots" / "stage1")
    ws_sha = compute_workspace_sha256(rpath / "workspace")
    timing = proto.get("timing") or {}
    material = json.dumps(
        {
            "run_name": proto.get("run_name"),
            "model_id": proto.get("model_id"),
            "t0_iso": timing.get("t0_iso"),
            "stage1_done_iso": timing.get("stage1_done_iso"),
            "end_iso": timing.get("end_iso"),
            "endToEndSeconds": timing.get("endToEndSeconds"),
            "stage1_sha256": s1_sha,
            "workspace_sha256": ws_sha,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest(), s1_sha, ws_sha


def canonical_objective_payload(score_obj: dict[str, Any]) -> str:
    payload = {k: score_obj.get(k) for k in OBJECTIVE_SIGNED_FIELDS}
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def compute_attestation(scoring_hash: str, deliverables_hash: str, score_obj: dict[str, Any]) -> str:
    canon = canonical_objective_payload(score_obj)
    material = f"{SECRET_ATTESTATION_TAG}:v{CACHE_SCHEMA_VERSION}:{scoring_hash}:{deliverables_hash}:{canon}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def build_objective_record(
    raw_score: dict[str, Any],
    *,
    run_summary: dict[str, Any],
    stage1_sha256: str,
    code_sha256: str,
    services_sha256: str,
    t0_source: str | None,
    c2_reliable: bool,
    scoring_hash: str,
    deliverables_hash: str,
) -> dict[str, Any]:
    out = {k: v for k, v in raw_score.items() if k not in FORBIDDEN_BLIND_FIELDS}
    out["run_summary"] = dict(run_summary)
    out["stage1_sha256"] = stage1_sha256
    out["code_sha256"] = code_sha256
    out["services_sha256"] = services_sha256
    out["t0_source"] = t0_source
    out["c2_reliable"] = bool(c2_reliable)
    out["cache_schema_version"] = CACHE_SCHEMA_VERSION
    out["scoring_hash"] = scoring_hash
    out["deliverables_hash"] = deliverables_hash
    out["finalized"] = True
    out["finalized_at"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    out["attestation"] = compute_attestation(scoring_hash, deliverables_hash, out)
    return out


def verify_objective_cache(
    score_obj: dict[str, Any] | None,
    *,
    expected_stage1_sha256: str | None = None,
    expected_code_sha256: str | None,
    scoring_hash: str,
    deliverables_hash: str,
) -> tuple[bool, str]:
    if not isinstance(score_obj, dict):
        return False, "invalid_json"
    if any(k in score_obj and score_obj[k] is not None for k in FORBIDDEN_BLIND_FIELDS):
        return False, "contains_blind_fields"
    if score_obj.get("cache_schema_version") != CACHE_SCHEMA_VERSION:
        return False, "schema_upgrade"
    for req in ("core_55", "modules", "E_efficiency_pace", "total_objective_80", "run_summary"):
        if req not in score_obj:
            return False, f"missing_{req}"

    if score_obj.get("scoring_hash") != scoring_hash:
        return False, "scoring_changed"
    if score_obj.get("deliverables_hash") != deliverables_hash:
        return False, "deliverables_changed"
    if expected_stage1_sha256 and score_obj.get("stage1_sha256") != expected_stage1_sha256:
        return False, "stage1_sha256_mismatch"
    if expected_code_sha256 and score_obj.get("code_sha256") != expected_code_sha256:
        return False, "code_sha256_mismatch"
    if score_obj.get("finalized") is not True:
        return False, "not_finalized"

    saved_att = score_obj.get("attestation")
    expected_att = compute_attestation(scoring_hash, deliverables_hash, score_obj)
    if not saved_att or saved_att != expected_att:
        return False, "tampered"
    return True, "hit"
