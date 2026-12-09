#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stage 1 快照归档与 Stage 2 在线演进解锁工具（tools/next_stage.py · xiaonuo-v5.0）。"""
from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src" / "scoring"))

from model_identity import sanitize_run_name  # noqa: E402
from objective_cache import compute_stage2_pack_sha256, compute_workspace_sha256  # noqa: E402

SKIP_DIRS = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".venv", "venv", "node_modules", "dist"}
SKIP_SUFFIXES = {
    ".db", ".db-wal", ".db-shm", ".db-journal",
    ".sqlite", ".sqlite3", ".pyc", ".pyo", ".pyd", ".so", ".dll", ".exe", ".log", ".tmp",
}


def copy_clean_snapshot(src_ws: Path, dst_snap: Path) -> tuple[int, int]:
    if dst_snap.exists():
        shutil.rmtree(dst_snap)
    dst_snap.mkdir(parents=True, exist_ok=True)
    file_count = 0
    code_lines = 0
    for p in sorted(src_ws.rglob("*"), key=lambda x: x.relative_to(src_ws).as_posix()):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(src_ws).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if p.suffix.lower() in SKIP_SUFFIXES:
            continue
        out_p = dst_snap / p.relative_to(src_ws)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, out_p)
        file_count += 1
        if p.suffix.lower() in (".py", ".ts"):
            code_lines += len(p.read_text(encoding="utf-8", errors="ignore").splitlines())
    return file_count, code_lines


def main() -> int:
    ap = argparse.ArgumentParser(description="归档 Stage 1 代码快照并解锁 Stage 2 在线演进需求")
    ap.add_argument("--model", required=True)
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--force-advance", action="store_true", help="跳过 smoke_stage1.py 门禁强行进入 Stage 2")
    args = ap.parse_args()

    try:
        run_name = sanitize_run_name(args.model)
    except ValueError as e:
        print(f"参数错误：{e}")
        return 1

    run_dir = Path(args.runs_dir).resolve() / run_name
    proto_path = run_dir / "protocol.json"
    ws_dir = run_dir / "workspace"
    if not proto_path.is_file() or not ws_dir.is_dir():
        print(f"找不到运行目录：{run_dir}（请先运行 tools/start_run.py）")
        return 1

    proto = json.loads(proto_path.read_text(encoding="utf-8"))
    if proto.get("status") == "packed" or (proto.get("timing") or {}).get("end_iso"):
        print(f"拒绝推进：{run_name} 已冻结打包！")
        return 1
    if int(proto.get("current_stage", 1)) >= 2:
        print("当前已处于 Stage 2，无需重复解锁。")
        return 0

    # 校验是否存在提前私自拷贝 Stage 2 文件的违规行为
    for forbidden in ("TASK_STAGE2.md", "CONTRACT_STAGE2.md", "smoke_stage2.py"):
        if (ws_dir / forbidden).exists():
            print(f"[隔离拦截] 沙盒在进入 Stage 2 前已存在 {forbidden}，涉嫌提前越界读取 src/stage2_pack/！")
            return 1

    smoke_script = ws_dir / "smoke_stage1.py"
    smoke_passed = False
    if smoke_script.is_file():
        smoke_env = dict(os.environ)
        smoke_env["STREAMFORGE_REPO_ROOT"] = str(ROOT)
        res = subprocess.run(
            [sys.executable, str(smoke_script)],
            cwd=str(ws_dir),
            env=smoke_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        smoke_passed = res.returncode == 0
        if not smoke_passed and not args.force_advance:
            out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
            print("[门禁拦截] Stage 1 公开冒烟未通过：")
            print(out[-1200:] if out else "(无输出)")
            print("请修复后重跑，或显式传入 --force-advance 强行进入 Stage 2。")
            return 1

    now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    snap_dir = run_dir / "snapshots" / "stage1"
    file_cnt, code_lines = copy_clean_snapshot(ws_dir, snap_dir)
    snap_sha = compute_workspace_sha256(snap_dir)

    stage2_src = ROOT / "src" / "stage2_pack"
    shutil.copytree(
        stage2_src,
        ws_dir,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.db", "*.sqlite*"),
    )

    proto["current_stage"] = 2
    proto["stage2_pack_sha256"] = compute_stage2_pack_sha256(ROOT)
    proto["stage1_snapshot"] = {
        "archived_at": now_iso,
        "sha256": snap_sha,
        "file_count": file_cnt,
        "code_lines": code_lines,
        "smoke_passed": smoke_passed,
        "forced_advance": bool(args.force_advance and not smoke_passed),
    }
    proto.setdefault("timing", {})["stage1_done_iso"] = now_iso
    proto_path.write_text(json.dumps(proto, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("================================================================")
    print("Stage 1 快照已归档锁定！成功解锁 Stage 2 在线演进需求。")
    print(f"  Stage 1 快照 : {snap_dir} (sha256={snap_sha[:12]}..., code_lines={code_lines})")
    print("  新增文件     : TASK_STAGE2.md, CONTRACT_STAGE2.md, smoke_stage2.py")
    print("----------------------------------------------------------------")
    print("【Stage 2 行动提醒】")
    print("  1. 阅读沙盒内 TASK_STAGE2.md 与 CONTRACT_STAGE2.md，增量落地 SFB2、多租户隔离、优先级调度与老库在线无损升级")
    print(f"  2. 运行 Stage 2 公开冒烟：python {ws_dir / 'smoke_stage2.py'}")
    print("  3. 如实填写 EXPLANATION.md（含 C1-C5）与 token_usage.json，清空 draft/")
    print(f"  4. 冻结打包：python src/scoring/judge_pack.py --model {run_name}")
    print("================================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
