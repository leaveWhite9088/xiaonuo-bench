#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""时间真实性审计：校验窗口完整性、多轮时间戳单调性、文件 mtime 异常与同模型多局时间重叠。
同时兼容新沙盒路径 runs/<run_id>/workspace/ 与历史沙盒路径 sandbox/<run_id>/。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from model_identity import canonical_model_id  # noqa: E402


def _resolve_workspace_hint(run_dir: Path, proto: dict[str, Any]) -> str:
    ws_new = run_dir / "workspace"
    if ws_new.is_dir():
        return str(ws_new)
    if proto.get("workspace_dir"):
        return str(proto["workspace_dir"])
    legacy_sb = ROOT / "sandbox" / run_dir.name
    if legacy_sb.is_dir():
        return str(legacy_sb)
    return ""


def audit_runs(runs_dir: Path) -> dict[str, Any]:
    if not runs_dir.exists():
        return {
            "ok": False,
            "runs": [],
            "overlap_count": 0,
            "mtime_anomaly_count": 0,
            "round_order_anomaly_count": 0,
            "invalid_window_count": 0,
            "running_count": 0,
        }

    dirs = (
        [runs_dir]
        if (runs_dir / "protocol.json").exists()
        else [p for p in sorted(runs_dir.iterdir()) if p.is_dir() and (p / "protocol.json").exists()]
    )
    rows: list[dict[str, Any]] = []
    invalid_window_cnt = 0
    running_cnt = 0

    for d in dirs:
        proto = json.loads((d / "protocol.json").read_text(encoding="utf-8"))
        t = proto.get("timing") or {}
        t0 = t.get("t0_epoch")
        t1 = t.get("t1_epoch")
        status = str(proto.get("status") or "").strip().lower()

        if status == "running" and t1 is None:
            running_cnt += 1
            continue

        if t0 is None or t1 is None or float(t1) < float(t0):
            invalid_window_cnt += 1
            rows.append(
                {
                    "run_id": proto.get("run_id", d.name),
                    "model": canonical_model_id(proto.get("model", d.name)),
                    "t0": float(t0) if t0 is not None else 0.0,
                    "t1": float(t1) if t1 is not None else 0.0,
                    "elapsed_min": -1.0,
                    "rounds_completed": int(proto.get("diagnostics", {}).get("rounds_completed", 0)),
                    "round_order_ok": False,
                    "window_ok": False,
                    "mtime_anomalies": t.get("mtime_anomalies", []),
                    "overlaps": [],
                    "workspace": _resolve_workspace_hint(d, proto),
                }
            )
            continue

        t0_f = float(t0)
        t1_f = float(t1)
        round_epochs = [float(r["checkpoint_epoch"]) for r in proto.get("rounds", []) if "checkpoint_epoch" in r]
        seq = [t0_f, *round_epochs, t1_f]
        round_order_ok = all(seq[i] <= seq[i + 1] + 0.05 for i in range(len(seq) - 1)) and len(round_epochs) <= 3

        rows.append(
            {
                "run_id": proto.get("run_id", d.name),
                "model": canonical_model_id(proto.get("model", d.name)),
                "t0": t0_f,
                "t1": t1_f,
                "elapsed_min": float(t.get("elapsed_minutes", (t1_f - t0_f) / 60.0)),
                "rounds_completed": int(proto.get("diagnostics", {}).get("rounds_completed", len(round_epochs))),
                "round_order_ok": round_order_ok,
                "window_ok": True,
                "mtime_anomalies": t.get("mtime_anomalies", []),
                "overlaps": [],
                "workspace": _resolve_workspace_hint(d, proto),
            }
        )

    for a in rows:
        if not a.get("window_ok", True):
            continue
        for b in rows:
            if a is b or not b.get("window_ok", True) or a["model"] != b["model"]:
                continue
            if max(a["t0"], b["t0"]) < min(a["t1"], b["t1"]):
                a["overlaps"].append(b["run_id"])

    overlap_cnt = sum(1 for r in rows if r["overlaps"])
    mtime_cnt = sum(1 for r in rows if r["mtime_anomalies"])
    round_err_cnt = sum(1 for r in rows if not r["round_order_ok"])
    return {
        "ok": overlap_cnt == 0 and mtime_cnt == 0 and round_err_cnt == 0 and invalid_window_cnt == 0,
        "overlap_count": overlap_cnt,
        "mtime_anomaly_count": mtime_cnt,
        "round_order_anomaly_count": round_err_cnt,
        "invalid_window_count": invalid_window_cnt,
        "running_count": running_cnt,
        "runs": rows,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="审计端到端计时窗口、多轮打卡顺序与同模型重叠")
    ap.add_argument("runs_dir", nargs="?", default="runs", help="runs 目录路径")
    ap.add_argument("--strict", action="store_true", help="发现异常时退出码为 1")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    rep = audit_runs(Path(args.runs_dir).resolve())
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        for r in rep["runs"]:
            ov = ", ".join(r["overlaps"]) if r["overlaps"] else "-"
            mt = len(r["mtime_anomalies"])
            print(
                f"{r['run_id']:28} model={r['model']:16} {r['elapsed_min']:6.2f}m  "
                f"rounds={r['rounds_completed']}  mtime_err={mt}  overlap={ov}"
            )
        print(
            f"审计结果：ok={rep['ok']} "
            f"(overlap={rep['overlap_count']}, mtime_err={rep['mtime_anomaly_count']}, "
            f"round_err={rep['round_order_anomaly_count']}, invalid_window={rep['invalid_window_count']})"
        )

    if args.strict and not rep["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
