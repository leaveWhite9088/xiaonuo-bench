#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一开局脚本：分配 run_id，将遗留工程模板复制到 runs/<run_id>/workspace/，
写入 protocol.json（status=running）、session_start.json 与标准 token_usage.json 模板。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_DIR = ROOT / "src" / "legacy_template"
RUNS_DIR = ROOT / "runs"
LEGACY_SANDBOX_DIR = ROOT / "sandbox"

if str(ROOT / "src" / "scoring") not in sys.path:
    sys.path.insert(0, str(ROOT / "src" / "scoring"))
from model_identity import canonical_model_id  # noqa: E402

TOKEN_USAGE_TEMPLATE: dict[str, Any] = {
    "schema_version": 1,
    "input_tokens": None,
    "output_tokens": None,
    "total_tokens": None,
    "cache_read_tokens": None,
    "cache_write_tokens": None,
    "source": "self_report",
    "note": "请填写本轮消耗的词元统计；若宿主环境无法获取，请保留 null 并在 note 中说明原因",
}


def hash_tree(root_dir: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for p in sorted(root_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root_dir).as_posix()
        if rel.startswith(".rescue_session") or "__pycache__" in rel or rel.endswith(".pyc") or ".pytest_cache" in rel:
            continue
        hashes[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return hashes


def next_run_id(model: str) -> str:
    clean = canonical_model_id(model).replace(" ", "-")
    idx = 1
    while (RUNS_DIR / f"{clean}-r{idx}").exists() or (LEGACY_SANDBOX_DIR / f"{clean}-r{idx}").exists():
        idx += 1
    return f"{clean}-r{idx}"


def start_run(
    model: str,
    run_id: str | None = None,
    workspace_dir: Path | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    model_clean = str(model).strip()
    if not model_clean:
        raise ValueError("--model 不能为空")

    actual_run_id = str(run_id).strip() if run_id else next_run_id(model_clean)
    run_dir = RUNS_DIR / actual_run_id
    target_workspace = (
        Path(workspace_dir).resolve()
        if workspace_dir is not None
        else (run_dir / "workspace").resolve()
    )

    if target_workspace.exists() or (run_dir / "protocol.json").exists() or (run_dir / "session_start.json").exists():
        if not overwrite:
            raise FileExistsError(
                f"运行局或工作区已存在: run_dir={run_dir}, workspace={target_workspace}（如需重建请加 --overwrite）"
            )
        if target_workspace.exists():
            shutil.rmtree(target_workspace)
        if run_dir.exists():
            shutil.rmtree(run_dir)

    run_dir.mkdir(parents=True, exist_ok=True)
    target_workspace.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        TEMPLATE_DIR,
        target_workspace,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
    )

    t0_epoch = time.time()
    t0_iso = datetime.fromtimestamp(t0_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    canon_model = canonical_model_id(model_clean)
    initial_hashes = hash_tree(target_workspace)

    # 工作区内的会话锚点（供 checkpoint_round 等工具自动定位 run_id）
    (target_workspace / ".rescue_session.json").write_text(
        json.dumps(
            {
                "run_id": actual_run_id,
                "model": model_clean,
                "canonical_model": canon_model,
                "workspace_dir": str(target_workspace),
                "t0_epoch": t0_epoch,
                "t0_iso": t0_iso,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # 兼容保留 runs/<run_id>/session_start.json
    session_data: dict[str, Any] = {
        "benchmark": "legacy-rescue-xiaonuo",
        "run_id": actual_run_id,
        "model": model_clean,
        "canonical_model": canon_model,
        "workspace_dir": str(target_workspace),
        "sandbox_dir": str(target_workspace),
        "t0_epoch": t0_epoch,
        "t0_iso": t0_iso,
        "initial_file_count": len(initial_hashes),
        "initial_hashes": initial_hashes,
    }
    (run_dir / "session_start.json").write_text(
        json.dumps(session_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 标准运行协议 runs/<run_id>/protocol.json（开局时 status=running）
    protocol_data: dict[str, Any] = {
        "benchmark": "legacy-rescue-xiaonuo",
        "schema_version": 2,
        "run_id": actual_run_id,
        "model": model_clean,
        "canonical_model": canon_model,
        "status": "running",
        "workspace_dir": str(target_workspace),
        "timing": {
            "t0_epoch": t0_epoch,
            "t0_iso": t0_iso,
            "t1_epoch": None,
            "t1_iso": None,
            "end_iso": None,
            "elapsed_seconds": None,
            "elapsed_minutes": None,
            "round_timings": [],
            "mtime_anomalies": [],
        },
        "diagnostics": {
            "tokens_input": 0,
            "tokens_output": 0,
            "commands_count": 0,
            "rounds_completed": 0,
        },
        "rounds": [],
        "integrity": {},
    }
    (run_dir / "protocol.json").write_text(
        json.dumps(protocol_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 标准词元消耗模板 runs/<run_id>/token_usage.json
    token_usage_path = run_dir / "token_usage.json"
    token_usage_path.write_text(
        json.dumps(TOKEN_USAGE_TEMPLATE, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    return {
        **session_data,
        "run_dir": str(run_dir.resolve()),
        "protocol_file": str((run_dir / "protocol.json").resolve()),
        "token_usage_file": str(token_usage_path.resolve()),
        "status": "running",
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="派发纯净事故现场至 runs/<run_id>/workspace/ 并记录开局时间戳 t0")
    ap.add_argument("--model", required=True, help="被测模型真实名称（如 claude-sonnet-4-6、gpt-5 等）")
    ap.add_argument("--run-id", default=None, help="本次运行唯一 ID（省略时自动按 <model>-r1, r2 顺延分配）")
    ap.add_argument("--workspace", "--sandbox", dest="workspace", default=None, help="自定义工作区路径（默认 runs/<run_id>/workspace）")
    ap.add_argument("--overwrite", action="store_true", help="若运行局或工作区已存在则清空重建")
    args = ap.parse_args(argv)

    ws_override = Path(args.workspace) if args.workspace else None
    data = start_run(
        model=args.model,
        run_id=args.run_id,
        workspace_dir=ws_override,
        overwrite=args.overwrite,
    )
    print(f"开局成功！run_id={data['run_id']}  model={data['model']}  t0={data['t0_iso']}")
    print(f"沙盒工作区：{data['workspace_dir']}")
    print(f"词元记录模板：{data['token_usage_file']}")
    print(f"门禁打卡命令：python src/cli/checkpoint_round.py --model {data['run_id']} --round 1 --summary \"<本轮排查摘要>\"")
    print(f"收工打包命令：填写 runs/{data['run_id']}/token_usage.json 并清空 draft/ 后运行：")
    print(f"  python src/scoring/judge_pack.py --model {data['run_id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
