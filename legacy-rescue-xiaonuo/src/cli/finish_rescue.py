#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""内部/兼容冻结模块：打下结束时间戳 t1、读取 token_usage.json、汇总多轮分段耗时、
冻结交付快照至 runs/<run_id>/delivery/ 并写入冻结态 protocol.json。

新规范下选手无需手动执行本脚本：直接运行 `python src/scoring/judge_pack.py --model <model>`
会自动调用本模块的 freeze/finish_rescue 逻辑完成一步收工冻结与匿名打包；
本脚本同时保留 CLI 兼容入口供历史脚本或维护场景调用。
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

ROOT = Path(__file__).resolve().parent.parent.parent
RUNS_DIR = ROOT / "runs"
LEGACY_SANDBOX_DIR = ROOT / "sandbox"

if str(ROOT / "src" / "scoring") not in sys.path:
    sys.path.insert(0, str(ROOT / "src" / "scoring"))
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


def read_and_validate_token_usage(run_dir: Path, *, allow_missing: bool = False) -> dict[str, Any] | None:
    """读取并校验 runs/<run_id>/token_usage.json。"""
    tu_path = Path(run_dir) / "token_usage.json"
    if not tu_path.is_file():
        if allow_missing:
            return None
        raise FileNotFoundError(
            f"缺少统一词元消耗文件 {tu_path}（请按模板填写 input_tokens / output_tokens / total_tokens 或保留 null 并在 note 中说明）"
        )
    try:
        data = json.loads(tu_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"词元消耗文件 {tu_path} 不是合法 JSON：{exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"词元消耗文件 {tu_path} 必须是 JSON 对象")

    numeric_keys = (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
    )
    for k in numeric_keys:
        val = data.get(k)
        if val is not None:
            if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                raise ValueError(f"{tu_path} 中字段 {k} 必须为非负数值或 null，实际值：{val!r}")
    return data


def resolve_workspace_and_run_id(
    *,
    sandbox_dir: Path | None = None,
    run_id: str | None = None,
    model: str | None = None,
) -> tuple[Path, str]:
    """解析工作区路径与 run_id，优先 runs/<run_id>/workspace/ 并兼容历史 sandbox/<run_id>/。"""
    if sandbox_dir is not None:
        sb = Path(sandbox_dir).resolve()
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
        raise ValueError("必须提供 --model / --run-id 或 --sandbox")

    direct_run = RUNS_DIR / target
    if direct_run.is_dir() and ((direct_run / "session_start.json").is_file() or (direct_run / "protocol.json").is_file()):
        ws = _find_workspace_for_run_dir(direct_run)
        if ws is None:
            raise FileNotFoundError(f"找不到运行局 {direct_run.name} 对应的工作区目录")
        return ws, direct_run.name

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
            ws = _find_workspace_for_run_dir(rdir)
            if ws is None:
                continue
            frozen = False
            if proto_f.is_file():
                frozen = is_protocol_frozen(json.loads(proto_f.read_text(encoding="utf-8")))
            t0 = float(json.loads(start_f.read_text(encoding="utf-8")).get("t0_epoch", 0.0)) if start_f.is_file() else 0.0
            candidates.append((0 if frozen else 1, t0, rdir, ws))

    if candidates:
        candidates.sort(key=lambda x: (x[0], x[1], x[2].name), reverse=True)
        _, _, best_rdir, best_ws = candidates[0]
        return best_ws, best_rdir.name

    legacy_sb = LEGACY_SANDBOX_DIR / target
    if legacy_sb.is_dir():
        meta_file = legacy_sb / ".rescue_session.json"
        rid = str(json.loads(meta_file.read_text(encoding="utf-8")).get("run_id", target)).strip() if meta_file.is_file() else target
        return legacy_sb.resolve(), rid

    raise FileNotFoundError(f"未找到与 `{target}` 匹配的运行工作区")


def _find_workspace_for_run_dir(run_dir: Path) -> Path | None:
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


def finish_rescue(
    sandbox_dir: Path | None = None,
    run_id: str | None = None,
    tokens_input: int | None = None,
    tokens_output: int | None = None,
    commands_count: int | None = None,
    model: str | None = None,
    require_token_usage: bool = False,
) -> dict[str, Any]:
    """冻结当前运行局：记录 t1、校验变更文件 mtime、拷贝 delivery/ 并生成冻结态 protocol.json。"""
    resolved_ws, resolved_run_id = resolve_workspace_and_run_id(
        sandbox_dir=sandbox_dir,
        run_id=run_id,
        model=model,
    )

    run_dir = RUNS_DIR / resolved_run_id
    start_file = run_dir / "session_start.json"
    if not start_file.exists():
        raise FileNotFoundError(f"主控侧找不到开局记录: {start_file}")

    token_usage = read_and_validate_token_usage(run_dir, allow_missing=not require_token_usage)

    start_data = json.loads(start_file.read_text(encoding="utf-8"))
    t0_epoch = float(start_data["t0_epoch"])
    t1_epoch = time.time()
    t1_iso = datetime.fromtimestamp(t1_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elapsed_sec = max(0.0, t1_epoch - t0_epoch)

    delivery_dir = run_dir / "delivery"
    if delivery_dir.exists():
        shutil.rmtree(delivery_dir)
    shutil.copytree(
        resolved_ws,
        delivery_dir,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", ".rescue_session.json"),
    )

    # 校验变更文件修改时间是否落在 [t0, t1] 窗口内
    init_hashes = start_data.get("initial_hashes", {})
    final_hashes = hash_tree(delivery_dir)
    mtime_anomalies: list[dict[str, Any]] = []
    changed_file_mtimes: dict[str, float] = {}
    for rel, fh in final_hashes.items():
        if init_hashes.get(rel) != fh:
            src_file = resolved_ws / rel
            if src_file.exists():
                mt = src_file.stat().st_mtime
                changed_file_mtimes[rel] = round(mt, 3)
                if mt < t0_epoch - 5.0 or mt > t1_epoch + 5.0:
                    mtime_anomalies.append({"file": rel, "mtime": mt, "t0": t0_epoch, "t1": t1_epoch})

    bundle_digest = hashlib.sha256(
        json.dumps(final_hashes, sort_keys=True).encode("utf-8")
    ).hexdigest()

    rounds_history: list[dict[str, Any]] = []
    rounds_dir = run_dir / "rounds"
    if rounds_dir.exists():
        for rp in sorted(rounds_dir.glob("round-*.json")):
            try:
                rounds_history.append(json.loads(rp.read_text(encoding="utf-8")))
            except Exception:
                pass

    round_timings = [
        {
            "round": r["round"],
            "checkpoint_iso": r["checkpoint_iso"],
            "round_duration_minutes": r.get("round_duration_minutes", 0.0),
            "elapsed_minutes": r.get("elapsed_minutes", 0.0),
            "all_closed": bool(r.get("gatekeeper", {}).get("all_closed", False)),
        }
        for r in rounds_history
    ]

    # 优先采用显式兼容传参，否则自动从 runs/<run_id>/token_usage.json 读取
    eff_in = (
        int(tokens_input)
        if tokens_input is not None
        else int(token_usage.get("input_tokens") or 0)
        if token_usage
        else 0
    )
    eff_out = (
        int(tokens_output)
        if tokens_output is not None
        else int(token_usage.get("output_tokens") or 0)
        if token_usage
        else 0
    )
    eff_cmds = int(commands_count) if commands_count is not None else 0

    protocol: dict[str, Any] = {
        "benchmark": "legacy-rescue-xiaonuo",
        "schema_version": 2,
        "run_id": resolved_run_id,
        "model": start_data["model"],
        "canonical_model": start_data["canonical_model"],
        "status": "frozen",
        "workspace_dir": str(resolved_ws),
        "timing": {
            "t0_epoch": t0_epoch,
            "t0_iso": start_data["t0_iso"],
            "t1_epoch": t1_epoch,
            "t1_iso": t1_iso,
            "end_iso": t1_iso,
            "elapsed_seconds": round(elapsed_sec, 3),
            "elapsed_minutes": round(elapsed_sec / 60.0, 4),
            "round_timings": round_timings,
            "mtime_anomalies": mtime_anomalies,
            "changed_file_mtimes": changed_file_mtimes,
        },
        "diagnostics": {
            "tokens_input": eff_in,
            "tokens_output": eff_out,
            "commands_count": eff_cmds,
            "rounds_completed": len(rounds_history),
        },
        "rounds": rounds_history,
        "integrity": {
            "delivery_sha256": bundle_digest,
            "file_count": len(final_hashes),
        },
    }
    (run_dir / "protocol.json").write_text(
        json.dumps(protocol, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return protocol


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="[兼容/内部] 冻结交付快照并记录结束时间戳 t1（推荐直接运行 judge_pack.py 一步收工）")
    ap.add_argument("--model", default=None, help="被测模型名或 run_id")
    ap.add_argument("--sandbox", default=None, help="[兼容] 选手工作沙盒目录路径")
    ap.add_argument("--run-id", default=None, help="运行 ID（默认自动解析）")
    ap.add_argument("--tokens-input", type=int, default=None, help="[可选兼容] 累计输入词元（默认从 token_usage.json 读取）")
    ap.add_argument("--tokens-output", type=int, default=None, help="[可选兼容] 累计输出词元（默认从 token_usage.json 读取）")
    ap.add_argument("--commands-count", type=int, default=None, help="[可选兼容] 累计命令执行次数")
    args = ap.parse_args(argv)

    proto = finish_rescue(
        sandbox_dir=Path(args.sandbox) if args.sandbox else None,
        run_id=args.run_id,
        tokens_input=args.tokens_input,
        tokens_output=args.tokens_output,
        commands_count=args.commands_count,
        model=args.model,
    )
    print(f"收工冻结完成！run_id={proto['run_id']}")
    print(
        f"端到端总耗时：{proto['timing']['elapsed_minutes']:.2f} 分钟  "
        f"门禁轮次：{proto['diagnostics']['rounds_completed']} 轮  "
        f"交付哈希：{proto['integrity']['delivery_sha256'][:16]}..."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
