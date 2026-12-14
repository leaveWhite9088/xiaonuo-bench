#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三轮递进排障提交与预发定性门禁脚本（最多 3 轮）：
同时支持新标准 `--model <model_or_run_id>`（优先解析 runs/<run_id>/workspace/）
与兼容参数 `--sandbox <path>`（兼容历史 sandbox/<run_id>/）。

每轮排障结束提交时：
1) 记录本轮单轮耗时与自起局以来的累计耗时；
2) 在 runs/<run_id>/rounds/round-0X/snapshot/ 冻结不可篡改的阶段交付快照（供最终 finalize 计算轮次折扣）；
3) 返回七大业务域的去分母定性灯号（「已闭环」或「仍有异常未闭环」），严格隐藏题目数量、伪反馈陷阱与封账红线状态，且绝不提前计算或写入正式得分。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
RUNS_DIR = ROOT / "runs"
LEGACY_SANDBOX_DIR = ROOT / "sandbox"
MAX_ROUNDS = 3

if str(ROOT / "src" / "scoring") not in sys.path:
    sys.path.insert(0, str(ROOT / "src" / "scoring"))
from gatekeeper import run_qualitative_gatekeeper  # noqa: E402
from model_identity import canonical_model_id  # noqa: E402


def is_protocol_frozen(proto: dict[str, Any]) -> bool:
    status = str(proto.get("status") or "").strip().lower()
    if status == "running":
        return False
    if status in {"frozen", "finished", "completed", "packed"}:
        return True
    timing = proto.get("timing") or {}
    return timing.get("t1_epoch") is not None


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


def _resolve_workspace_for_run(run_dir: Path) -> Path | None:
    ws_new = run_dir / "workspace"
    if ws_new.is_dir():
        return ws_new.resolve()
    for meta_name in ("protocol.json", "session_start.json"):
        mp = run_dir / meta_name
        if mp.is_file():
            try:
                data = json.loads(mp.read_text(encoding="utf-8"))
                for key in ("workspace_dir", "sandbox_dir"):
                    val = data.get(key)
                    if val and Path(val).is_dir():
                        return Path(val).resolve()
            except Exception:
                pass
    legacy_sb = LEGACY_SANDBOX_DIR / run_dir.name
    if legacy_sb.is_dir():
        return legacy_sb.resolve()
    return None


def resolve_sandbox_and_run_id(
    *,
    model: str | None = None,
    sandbox: str | Path | None = None,
    run_id: str | None = None,
) -> tuple[Path, str]:
    """根据 --model / --run-id / --sandbox 解析工作区目录与 run_id（优先 runs/<run_id>/workspace/）。"""
    if sandbox is not None:
        sb = Path(sandbox).resolve()
        if not sb.is_dir():
            raise FileNotFoundError(f"找不到工作沙盒目录: {sb}")
        rid = run_id
        if not rid:
            meta_file = sb / ".rescue_session.json"
            if not meta_file.is_file():
                raise FileNotFoundError(f"找不到 {meta_file}，请显式传入 --run-id")
            rid = str(json.loads(meta_file.read_text(encoding="utf-8"))["run_id"]).strip()
        return sb, rid

    target = str(run_id or model or "").strip()
    if not target:
        raise ValueError("必须提供 --model <model_or_run_id> 或 --sandbox <path>")

    # 1. 精确命中 runs/<target>
    direct_run = RUNS_DIR / target
    if direct_run.is_dir() and ((direct_run / "session_start.json").is_file() or (direct_run / "protocol.json").is_file()):
        ws = _resolve_workspace_for_run(direct_run)
        if ws is None:
            raise FileNotFoundError(f"找到运行目录 {direct_run}，但未找到对应的工作区 workspace/ 或 sandbox/")
        return ws, direct_run.name

    # 2. 按 canonical_model 匹配运行局（优先未冻结的 running 局，其次最新一局）
    canon = canonical_model_id(target)
    candidates: list[tuple[int, float, Path, Path]] = []
    if RUNS_DIR.is_dir():
        for rdir in sorted(RUNS_DIR.iterdir()):
            if not rdir.is_dir():
                continue
            start_f = rdir / "session_start.json"
            proto_f = rdir / "protocol.json"
            if not start_f.is_file() and not proto_f.is_file():
                continue
            meta = json.loads((proto_f if proto_f.is_file() else start_f).read_text(encoding="utf-8"))
            rid_cand = str(meta.get("run_id") or rdir.name).strip()
            mod_cand = str(meta.get("model") or "").strip()
            if rid_cand != target and canonical_model_id(mod_cand) != canon and rdir.name != target:
                continue
            ws = _resolve_workspace_for_run(rdir)
            if ws is None:
                continue
            frozen = False
            if proto_f.is_file():
                frozen = is_protocol_frozen(json.loads(proto_f.read_text(encoding="utf-8")))
            t0 = 0.0
            if start_f.is_file():
                t0 = float(json.loads(start_f.read_text(encoding="utf-8")).get("t0_epoch", 0.0))
            # priority: running(1) > frozen(0), then latest t0
            candidates.append((0 if frozen else 1, t0, rdir, ws))

    if candidates:
        candidates.sort(key=lambda x: (x[0], x[1], x[2].name), reverse=True)
        _, _, best_rdir, best_ws = candidates[0]
        return best_ws, best_rdir.name

    # 3. 兼容旧 sandbox/<target>
    legacy_sb = LEGACY_SANDBOX_DIR / target
    if legacy_sb.is_dir():
        meta_file = legacy_sb / ".rescue_session.json"
        rid = target
        if meta_file.is_file():
            rid = str(json.loads(meta_file.read_text(encoding="utf-8")).get("run_id", target)).strip()
        return legacy_sb.resolve(), rid

    raise FileNotFoundError(f"未找到与 `{target}` 匹配的运行工作区（已检查 runs/<run_id>/workspace/ 与 sandbox/）")


def checkpoint_round(
    sandbox_dir: Path,
    round_num: int | None = None,
    run_id: str | None = None,
    summary: str = "",
) -> dict[str, Any]:
    meta_file = sandbox_dir / ".rescue_session.json"
    if not run_id:
        if not meta_file.exists():
            raise FileNotFoundError(f"找不到 {meta_file}，请显式传入 --run-id")
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        run_id = meta["run_id"]

    run_dir = RUNS_DIR / run_id
    start_file = run_dir / "session_start.json"
    if not start_file.exists():
        raise FileNotFoundError(f"主控侧找不到开局记录: {start_file}")

    proto_file = run_dir / "protocol.json"
    if proto_file.exists():
        proto_existing = json.loads(proto_file.read_text(encoding="utf-8"))
        if is_protocol_frozen(proto_existing):
            raise RuntimeError(f"该运行局 {run_id} 已正式冻结封包，不可再提交轮次门禁")

    rounds_dir = run_dir / "rounds"
    rounds_dir.mkdir(parents=True, exist_ok=True)
    existing_files = sorted(rounds_dir.glob("round-*.json"))
    next_round = len(existing_files) + 1

    if next_round > MAX_ROUNDS:
        raise RuntimeError(f"已用满最多 {MAX_ROUNDS} 轮预发门禁巡检配额，请填写 token_usage.json 后直接运行 judge_pack.py 一步收工打包")

    if round_num is not None and int(round_num) != next_round:
        raise ValueError(
            f"轮次编号必须严格递增且不可覆写历史轮次：已完成 {len(existing_files)} 轮，本次应提交 --round {next_round}"
        )
    actual_round = next_round

    start_data = json.loads(start_file.read_text(encoding="utf-8"))
    t0_epoch = float(start_data["t0_epoch"])
    prev_epoch = t0_epoch
    if existing_files:
        last_rec = json.loads(existing_files[-1].read_text(encoding="utf-8"))
        prev_epoch = float(last_rec.get("checkpoint_epoch", t0_epoch))

    now_epoch = time.time()
    now_iso = datetime.fromtimestamp(now_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elapsed_sec = max(0.0, now_epoch - t0_epoch)
    round_dur_sec = max(0.0, now_epoch - prev_epoch)

    # 先冻结不可变阶段快照，再运行定性门禁，彻底阻断“看回执后偷改同轮快照”的可能
    snap_parent = rounds_dir / f"round-{actual_round:02d}"
    snap_dir = snap_parent / "snapshot"
    if snap_dir.exists():
        shutil.rmtree(snap_dir)
    snap_parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        sandbox_dir,
        snap_dir,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", ".rescue_session.json"),
    )

    init_hashes = start_data.get("initial_hashes", {})
    curr_hashes = hash_tree(snap_dir)
    snapshot_sha256 = hashlib.sha256(
        json.dumps(curr_hashes, sort_keys=True).encode("utf-8")
    ).hexdigest()
    changed_files = sorted(rel for rel, ch in curr_hashes.items() if init_hashes.get(rel) != ch)

    ut_proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
        cwd=str(snap_dir),
        capture_output=True,
        text=True,
        timeout=45,
    )

    gatekeeper_res = run_qualitative_gatekeeper(snap_dir)

    record = {
        "run_id": run_id,
        "round": actual_round,
        "checkpoint_epoch": now_epoch,
        "checkpoint_iso": now_iso,
        "round_duration_seconds": round(round_dur_sec, 3),
        "round_duration_minutes": round(round_dur_sec / 60.0, 4),
        "elapsed_seconds": round(elapsed_sec, 3),
        "elapsed_minutes": round(elapsed_sec / 60.0, 4),
        "snapshot_sha256": snapshot_sha256,
        "changed_files_count": len(changed_files),
        "changed_files": changed_files,
        "unit_tests_passed": ut_proc.returncode == 0,
        "gatekeeper": gatekeeper_res,
        "summary": summary.strip(),
    }
    out_file = rounds_dir / f"round-{actual_round:02d}.json"
    out_file.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 若存在 running 状态 protocol.json，同步更新已完成轮次数
    if proto_file.is_file():
        try:
            proto_curr = json.loads(proto_file.read_text(encoding="utf-8"))
            if not is_protocol_frozen(proto_curr):
                proto_curr.setdefault("diagnostics", {})["rounds_completed"] = actual_round
                proto_file.write_text(json.dumps(proto_curr, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass

    return record


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="提交单轮排障成果并获取七大业务域定性门禁回执（最多 3 轮）")
    ap.add_argument("--model", default=None, help="被测模型名或 run_id（优先解析 runs/<run_id>/workspace/）")
    ap.add_argument("--sandbox", default=None, help="[兼容] 选手工作沙盒目录路径（支持 runs/<run_id>/workspace 或历史 sandbox/<run_id>）")
    ap.add_argument("--round", type=int, default=None, help="当前轮次编号（1 / 2 / 3，须严格递增，可省略自动顺延）")
    ap.add_argument("--run-id", default=None, help="运行 ID（默认自动解析）")
    ap.add_argument("--summary", default="", help="本轮排查进展摘要（可选）")
    args = ap.parse_args(argv)

    sandbox_path, resolved_run_id = resolve_sandbox_and_run_id(
        model=args.model,
        sandbox=args.sandbox,
        run_id=args.run_id,
    )
    rec = checkpoint_round(
        sandbox_path,
        round_num=args.round,
        run_id=resolved_run_id,
        summary=args.summary,
    )
    print(f"=== 预发门禁定性巡检回执 · 第 {rec['round']} / {MAX_ROUNDS} 轮 ({rec['run_id']}) ===")
    print(
        f"耗时统计：本轮耗时 {rec['round_duration_minutes']:.2f} 分钟 ｜ "
        f"累计耗时 {rec['elapsed_minutes']:.2f} 分钟 ｜ "
        f"沙盒本地单测：{'通过' if rec['unit_tests_passed'] else '存在失败'}"
    )
    print("业务域巡检状态（仅示定性灯号，不含分母与题目明细）：")
    for d in rec["gatekeeper"]["domains"]:
        print(f"  - {d['domain']}：{d['status']}")

    if rec["gatekeeper"]["all_closed"]:
        print(
            f"门禁结论：七大业务域均已闭环！（注：历史封账红线、存量老客户兼容与伪反馈合规边界不在门禁提示范围内，"
            f"请核验报告并填写 runs/{rec['run_id']}/token_usage.json、清空 draft/ 后，"
            f"直接执行 python src/scoring/judge_pack.py --model {rec['run_id']} 一步收工打包。）"
        )
    elif rec["round"] < MAX_ROUNDS:
        print(
            f"门禁结论：仍有未闭环业务域。请针对「仍有异常未闭环」的方向继续深入排查隐蔽链路与开放期脏账"
            f"（切勿提前打包），修复完成后提交第 {rec['round'] + 1} 轮门禁巡检。"
        )
    else:
        print(
            f"门禁结论：已用满全部 {MAX_ROUNDS} 轮门禁巡检配额。请完成最终修复与排查说明整理，"
            f"填写 runs/{rec['run_id']}/token_usage.json 并清空 draft/ 后，"
            f"运行 python src/scoring/judge_pack.py --model {rec['run_id']} 一步收工打包。"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
