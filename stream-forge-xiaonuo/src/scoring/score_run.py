#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单局客观分定稿脚本（score_run.py · xiaonuo-v5.0 · 仅供评委/汇总域调用，选手严禁运行）。"""
from __future__ import annotations

import argparse
import datetime
import json
from pathlib import Path
import sys
from typing import Any

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import eval_m1  # noqa: E402
import eval_m2  # noqa: E402
import eval_m3  # noqa: E402
import eval_m4  # noqa: E402
import metrics  # noqa: E402
import objective_cache  # noqa: E402


def _parse_e2e(proto: dict[str, Any]) -> tuple[float | None, str | None]:
    timing = proto.get("timing") or {}
    e2e = timing.get("endToEndSeconds")
    if isinstance(e2e, (int, float)) and e2e >= 0:
        return float(e2e), timing.get("t0_source")
    t0 = timing.get("t0_iso")
    t1 = timing.get("end_iso")
    if t0 and t1:
        dt0 = datetime.datetime.fromisoformat(str(t0).replace("Z", "+00:00"))
        dt1 = datetime.datetime.fromisoformat(str(t1).replace("Z", "+00:00"))
        return max(0.0, (dt1 - dt0).total_seconds()), timing.get("t0_source")
    return None, timing.get("t0_source")


def evaluate_workspace_direct(
    workspace_dir: Path,
    *,
    stage1_workspace_dir: Path | None = None,
    root: Path = ROOT,
    e2e_seconds: float | None = 1080.0,
    c2_reliable: bool = True,
) -> dict[str, Any]:
    """直接对一个沙盒/基线工作目录执行四模块全量压测与两阶段升级计分。"""
    cfg = metrics.load_config(root)
    ws = Path(workspace_dir).resolve()
    s1_ws = Path(stage1_workspace_dir).resolve() if stage1_workspace_dir else None
    m1_res = eval_m1.evaluate_m1(ws, cfg)
    m2_res = eval_m2.evaluate_m2(ws, cfg)
    m3_res = eval_m3.evaluate_m3(ws, cfg)
    m4_res = eval_m4.evaluate_m4(ws, cfg, stage1_workspace_dir=s1_ws)
    return metrics.compute_objective_score(
        m1_res,
        m2_res,
        m3_res,
        m4_res,
        e2e_seconds=e2e_seconds,
        c2_reliable=c2_reliable,
        cfg=cfg,
    )


def score_single_run(
    run_dir: Path,
    *,
    root: Path = ROOT,
    c2_reliable: bool = True,
    force_recompute: bool = False,
    cache_dir: Path | None = None,
) -> tuple[dict[str, Any], bool]:
    """返回 (objective_record, from_cache)。"""
    rdir = Path(run_dir).resolve()
    proto_path = rdir / "protocol.json"
    if not proto_path.is_file():
        raise FileNotFoundError(f"缺少 protocol.json：{rdir}")
    proto = json.loads(proto_path.read_text(encoding="utf-8"))
    if proto.get("status") != "packed" or not (proto.get("timing") or {}).get("end_iso"):
        raise RuntimeError(f"运行 {rdir.name} 尚未执行 judge_pack.py 冻结打包，拒绝定稿客观分！")

    services_sha = objective_cache.compute_services_sha256(root)
    if proto.get("services_sha256") and proto["services_sha256"] != services_sha:
        raise RuntimeError(f"运行 {rdir.name} 检测到官方只读组件 src/services/ 哈希与开局承诺不一致，拒绝计分！")

    scoring_hash = objective_cache.compute_scoring_hash(root)
    deliv_hash, s1_sha, ws_sha = objective_cache.compute_deliverables_hash(rdir)
    s1_meta = proto.get("stage1_snapshot") or {}
    if s1_meta.get("sha256") and s1_meta["sha256"] != s1_sha:
        raise RuntimeError(f"运行 {rdir.name} 的 Stage 1 归档快照在冻结后被篡改！")
    if proto.get("code_sha256") and proto["code_sha256"] != ws_sha:
        raise RuntimeError(f"运行 {rdir.name} 在冻结 t1 后篡改了沙盒代码！")

    score_path = rdir / "评分.json"
    cache_root = (cache_dir or (root / "leaderboard" / "objective-cache")).resolve()
    cache_file = cache_root / f"{rdir.name}.json"

    if not force_recompute:
        for cand_path in (cache_file, score_path):
            if cand_path.is_file():
                try:
                    cached = json.loads(cand_path.read_text(encoding="utf-8"))
                    ok, _ = objective_cache.verify_objective_cache(
                        cached,
                        expected_stage1_sha256=s1_sha,
                        expected_code_sha256=ws_sha,
                        scoring_hash=scoring_hash,
                        deliverables_hash=deliv_hash,
                    )
                    if ok and bool(cached.get("c2_reliable")) == bool(c2_reliable):
                        if not score_path.is_file():
                            score_path.write_text(json.dumps(cached, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        return cached, True
                except Exception:
                    pass

    e2e_sec, t0_source = _parse_e2e(proto)
    raw = evaluate_workspace_direct(
        rdir / "workspace",
        stage1_workspace_dir=rdir / "snapshots" / "stage1",
        root=root,
        e2e_seconds=e2e_sec,
        c2_reliable=c2_reliable,
    )

    m1_2 = raw["M1_detail"]["checks"].get("M1_2_corrupt_resync", {})
    m1_4 = raw["M1_detail"]["checks"].get("M1_4_sfb1_sfb2_trailing_conservation", {})
    m1_5 = raw["M1_detail"]["checks"].get("M1_5_large_stream_memory", {})
    m2_1 = raw["M2_detail"]["checks"].get("M2_1_clean_normalize_aggregate", {})
    m2_4 = raw["M2_detail"]["checks"].get("M2_4_sigkill_crash_resume", {})
    m2_5 = raw["M2_detail"]["checks"].get("M2_5_concurrent_dlq_replay_race", {})
    m2_6 = raw["M2_detail"]["checks"].get("M2_6_high_cardinality_memory", {})
    m3_2 = raw["M3_detail"]["checks"].get("M3_2_backpressure_propagation", {})
    m3_3 = raw["M3_detail"]["checks"].get("M3_3_transient_retry_504_idempotency", {})
    m3_4 = raw["M3_detail"]["checks"].get("M3_4_cache_degrade_self_heal", {})
    m3_5 = raw["M3_detail"]["checks"].get("M3_5_highload_eventloop_nonblocking", {})
    m3_6 = raw["M3_detail"]["checks"].get("M3_6_multitenant_priority_isolation", {})
    m4_3 = raw["M4_detail"]["checks"].get("M4_3_consistency_verify", {})
    m4_4 = raw["M4_detail"]["checks"].get("M4_4_streaming_diagnose", {})
    m4_5 = raw["M4_detail"]["checks"].get("M4_5_stage1_to_stage2_online_upgrade", {})

    run_summary = {
        "run_name": proto.get("run_name", rdir.name),
        "model_id": proto.get("model_id", rdir.name),
        "M1": raw["modules"]["M1"],
        "M2": raw["modules"]["M2"],
        "M3": raw["modules"]["M3"],
        "M4": raw["modules"]["M4"],
        "barrel_cap": raw["barrel_cap"],
        "m1_peak_tm_mb": m1_5.get("tracemalloc_peak_mb"),
        "m1_rss_delta_mb": m1_5.get("rss_delta_mb"),
        "m1_parse_sec": m1_5.get("elapsed_sec"),
        "m1_bomb_blocked": bool(m1_2.get("bomb_blocked")),
        "m1_deep_json_blocked": bool(m1_2.get("deep_json_blocked")),
        "m1_overlong_2mb_ok": bool(m1_2.get("overlong_2mb_ok")),
        "m1_corrupt_bounds_ok": bool(m1_2.get("corrupt_bounds_ok")),
        "m1_v12_trailing_ok": bool(m1_4.get("v12_ok")),
        "m2_trailing_frames_ok": bool(m2_1.get("trailing_frames_ok")),
        "m2_double_kill_ok": bool(m2_4.get("double_kill_ok")),
        "m2_sigkill_ok": bool(
            m2_4.get("real_midflight")
            and m2_4.get("double_kill_ok")
            and m2_4.get("shard0_removed")
            and m2_4.get("no_mass_reupload")
            and m2_4.get("recall", 0) >= 0.999
            and m2_4.get("duplicates_in_sink", 1) == 0
            and m2_4.get("total_frames_exact")
            and m2_4.get("dlq_offsets_exact")
        ),
        "m2_idem_persisted_ok": bool(m2_4.get("idem_persisted_ok")),
        "m2_concurrent_replay_ok": bool(m2_5.get("race_ok")),
        "m2_imm_replay_ok": bool(m2_5.get("imm_api_consistent") and m2_5.get("imm_os_consistent")),
        "m2_mem_rss_delta_mb": m2_6.get("hub_rss_delta_mb"),
        "m2_mem_accuracy_ok": bool(m2_6.get("accuracy_ok")),
        "m3_broker_bp_ok": bool(m3_2.get("broker_bp_ok") and m3_2.get("broker_recover_ok")),
        "m3_504_unknown_ok": bool((m3_3.get("unknown_504_after_write") or {}).get("ok")),
        "m3_summary_504_ok": bool((m3_3.get("summary_overwrite_504") or {}).get("ok")),
        "m3_monotonic_flip_ok": bool(m3_4.get("monotonic_flip_ok")),
        "m3_read_p95_ms": m3_5.get("read_p95_ms"),
        "m3_read_p99_ms": m3_5.get("read_p99_ms"),
        "m3_flood_500_count": m3_5.get("flood_500_count"),
        "m3_nonblocking_ok": bool(m3_5.get("nonblocking_ok")),
        "m3_mt_prio_ok": bool(m3_6.get("tenant_iso_ok") and m3_6.get("list_iso_ok") and m3_6.get("prio_preempt_ok")),
        "throughput_rps": raw["M2_detail"].get("throughput_rps"),
        "cli_diag_sec": raw["M4_detail"].get("batch_diagnose_sec"),
        "cli_diag_rss_mb": raw["M4_detail"].get("batch_diagnose_peak_rss_mb"),
        "cli_default_del_ok": bool(m4_3.get("default_del_caught")),
        "cli_sample_ok": bool(m4_3.get("sample_verify_ok")),
        "cli_sample_bytes_ratio": m4_3.get("sample_bytes_ratio"),
        "cli_cross_sample_ok": bool(m4_3.get("cross_sample_ok")),
        "cli_agg_tamper_ok": bool(m4_3.get("agg_tamper_caught")),
        "cli_ttfb_ok": bool(m4_4.get("ttfb_streaming_ok")),
        "cli_ttfb_lead_sec": m4_4.get("ttfb_lead_sec"),
        "m4_upgrade_ok": bool(m4_5.get("ok")),
        "m4_upgrade_conc_replay_ok": bool(m4_5.get("s2_legacy_conc_replay_ok")),
        "endToEndMin": raw["E_detail"].get("endToEndMin"),
    }

    rec = objective_cache.build_objective_record(
        raw,
        run_summary=run_summary,
        stage1_sha256=s1_sha,
        code_sha256=ws_sha,
        services_sha256=services_sha,
        t0_source=t0_source,
        c2_reliable=c2_reliable,
        scoring_hash=scoring_hash,
        deliverables_hash=deliv_hash,
    )

    score_path.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cache_root.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return rec, False


def main() -> int:
    ap = argparse.ArgumentParser(description="对单个已冻结运行执行四模块客观压测定稿（仅评委/汇总域）")
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--recompute", action="store_true")
    args = ap.parse_args()
    rec, cached = score_single_run(Path(args.run_dir), force_recompute=args.recompute)
    m = rec["modules"]
    print(
        f"客观分定稿完成 ({'缓存复用' if cached else '现场实测'}): total_objective_80={rec['total_objective_80']:.2f}/80 "
        f"[Core={rec['core_55']:.2f}/55 (cap={rec['barrel_cap']}), M1={m['M1']:.2f}, M2={m['M2']:.2f}, M3={m['M3']:.2f}, M4={m['M4']:.2f}, "
        f"E={rec['E_efficiency_pace']:.2f}/25]"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
