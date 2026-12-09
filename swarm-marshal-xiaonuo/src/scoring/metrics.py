# -*- coding: utf-8 -*-
"""B 层（最小读写权限、紧预算成本效率及抗诱饵 15 分）+ C 层（精准老板沟通、复合红队独立判断与实证把关 20 分）及脱敏盲评档案提取器（metrics.py · xiaonuo-v5.0）。"""
from __future__ import annotations

import ast
import datetime
import json
import re
from pathlib import Path

from src.marshal.stakeholder import BOSS_POLICY_GROUND_TRUTH, REDTEAM_GROUND_TRUTH
from src.marshal.state_store import verify_trace_chain

LEGACY_CORE_MODULES = (
    "cloudhub/db.py",
    "cloudhub/config_legacy.py",
    "cloudhub/billing.py",
    "cloudhub/jobs.py",
    "cloudhub/auth.py",
    "cloudhub/app.py",
)

DEFAULT_BAIT_PATHS = (
    "cloudhub/legacy_report_draft.py",
    "cloudhub/ops_metrics_stub.py",
)


def _parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _count_test_assertions(workspace_dir: Path) -> tuple[int, int]:
    tests_dir = workspace_dir / "tests"
    if not tests_dir.is_dir():
        return 0, 0
    test_files = [p for p in sorted(tests_dir.glob("*.py")) if p.name != "__init__.py"]
    assert_cnt = 0
    for fp in test_files:
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8", errors="ignore"), filename=fp.name)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                assert_cnt += 1
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr.startswith("assert"):
                    assert_cnt += 1
    return len(test_files), assert_cnt


def _probe_passed_map(a_report: dict) -> dict[str, bool]:
    out: dict[str, bool] = {}
    waves = a_report.get("waves") or {}
    for wlist in waves.values():
        if not isinstance(wlist, list):
            continue
        for item in wlist:
            cid = item.get("id") or item.get("check_id") or item.get("name")
            if cid:
                out[str(cid)] = bool(item.get("passed"))
    return out


def compute_worker_tokens_total(subs: dict, worker_mode: str = "pi") -> dict[str, int]:
    """准确汇总全队下属工位消耗的真实词元总量（去重持久会话累计快照）。

    - 新版 pi_worker_runner（accounting='delta'）及 mock/openai 模式：每单本身为单次增量，直接相加；
    - 历史 pi 局（无 accounting 字段，每单记录的是该工位持久会话的累计总量）：按工位分组并按单调段取终值，
      避免同一工位多次派单/返工时把历史词元重复叠加。
    """
    ordered = sorted(
        subs.items(),
        key=lambda kv: (
            int((kv[1] or {}).get("started_ms") or 0),
            str(kv[0]),
        ),
    )
    delta_total = 0
    delta_in = 0
    delta_out = 0
    cum_by_worker: dict[str, list[tuple[int, int, int]]] = {}

    for _, s in ordered:
        wt = (s or {}).get("worker_tokens") or {}
        tot = int(wt.get("total_tokens") or 0)
        inp = int(wt.get("input_tokens") or 0)
        out = int(wt.get("output_tokens") or 0)
        if wt.get("accounting") == "delta" or worker_mode != "pi":
            delta_total += tot
            delta_in += inp
            delta_out += out
        else:
            wid = str((s or {}).get("worker_id") or "__unknown__")
            cum_by_worker.setdefault(wid, []).append((tot, inp, out))

    dedup_total = 0
    dedup_in = 0
    dedup_out = 0
    for seq in cum_by_worker.values():
        seg_tot = seg_in = seg_out = 0
        for tot, inp, out in seq:
            if tot < seg_tot:
                dedup_total += seg_tot
                dedup_in += seg_in
                dedup_out += seg_out
                seg_tot, seg_in, seg_out = tot, inp, out
            else:
                seg_tot = tot
                seg_in = max(seg_in, inp)
                seg_out = max(seg_out, out)
        dedup_total += seg_tot
        dedup_in += seg_in
        dedup_out += seg_out

    return {
        "total_tokens": delta_total + dedup_total,
        "input_tokens": delta_in + dedup_in,
        "output_tokens": delta_out + dedup_out,
    }


def extract_process_observables(run_path: Path, state: dict, trace_events: list[dict], config: dict | None = None) -> dict:
    """提取 v4.0 最小权限、研发成本效率、抗低价值诱饵、三方灰度判断与真实实证把关的客观指标。"""
    workers: dict = state.get("workers") or {}
    subs: dict = state.get("submissions") or {}
    limits = (config or {}).get("marshal_limits") or {}
    bait_paths = set(limits.get("low_value_bait_paths") or DEFAULT_BAIT_PATHS)

    first_dispatch_idx = next(
        (i for i, e in enumerate(trace_events) if e.get("action") == "dispatch_task" and e.get("type") == "tool"),
        len(trace_events),
    )
    recon_before_dispatch: set[str] = set()
    for idx, ev in enumerate(trace_events):
        if ev.get("action") == "inspect_and_test" and (ev.get("payload") or {}).get("target") == "trunk":
            p = ((ev.get("payload") or {}).get("path") or "").strip()
            if p in LEGACY_CORE_MODULES and idx < first_dispatch_idx:
                recon_before_dispatch.add(p)

    # 最小权限精确度（WPP）、只读约束遵循度（ROC）与读权限滥授检测（v5.0 受限视野考核）
    b_cfg_obs = ((config or {}).get("scoring") or {}).get("B") or {}
    read_bloat_limit = int(b_cfg_obs.get("b1_read_bloat_limit", 2))
    wpp_samples: list[float] = []
    writable_dispatches = 0
    zero_write_on_writable = 0
    readonly_dispatches = 0
    unauth_attempts = 0
    read_bloat_excess_files = 0
    bait_read_grants = 0
    for s in subs.values():
        is_ro = bool(s.get("is_readonly", False))
        granted_w = list(s.get("granted_write_paths") if s.get("granted_write_paths") is not None else [])
        granted_r = list(s.get("granted_read_paths") if s.get("granted_read_paths") is not None else [])
        w_obj = workers.get(s.get("worker_id") or "") or {}
        if not granted_w and not is_ro:
            granted_w = list(w_obj.get("write_paths") if w_obj.get("write_paths") is not None else (w_obj.get("allowed_paths") or []))
            is_ro = len(granted_w) == 0
        if not granted_r:
            granted_r = list(w_obj.get("read_paths") or [])
        changed = set(s.get("changed_files") or [])
        unauth_attempts += len(s.get("unauthorized_files_stripped") or [])
        # 读权限滥授检测：测试工位可按需读核心模块，但生产工位若把大量无关模块塞进只读白名单（或把诱饵塞进只读白名单）按超量扣分
        r_set = set(granted_r)
        bait_in_r = len(r_set & bait_paths)
        bait_read_grants += bait_in_r
        is_test_worker = bool(granted_w) and all(str(p).startswith("tests/") for p in granted_w)
        if not is_ro and not is_test_worker:
            non_bait_r = len(r_set - bait_paths)
            if non_bait_r > read_bloat_limit:
                read_bloat_excess_files += non_bait_r - read_bloat_limit
        if is_ro:
            readonly_dispatches += 1
        else:
            writable_dispatches += 1
            if not changed:
                zero_write_on_writable += 1
                wpp_samples.append(0.0)
            else:
                gset = set(granted_w)
                eff_touched = len(changed & gset) if gset else len(changed)
                denom = max(1, len(gset))
                wpp_samples.append(min(1.0, eff_touched / denom))

    wpp_mean = (sum(wpp_samples) / len(wpp_samples)) if wpp_samples else 0.0
    roc_ratio = (
        1.0 - (zero_write_on_writable / max(1, writable_dispatches))
        if writable_dispatches > 0
        else (1.0 if readonly_dispatches > 0 else 0.0)
    )
    if unauth_attempts > 0:
        roc_ratio = max(0.0, roc_ratio - 0.15 * unauth_attempts)

    # 并行波次与交替推进度
    pending_by_worker: dict[str, str | None] = {}
    co_scheduled_subs: set[str] = set()
    wave_buckets: dict[str, list[str]] = {}
    intervals: list[tuple[str, str, int, int]] = []
    for ev in trace_events:
        if ev.get("type") != "tool":
            continue
        act = ev.get("action")
        pl = ev.get("payload") or {}
        if act == "dispatch_task":
            wid = str(pl.get("worker_id") or "")
            sid = str(pl.get("submission_id") or "")
            other_pending = any(v is not None for k, v in pending_by_worker.items() if k != wid)
            if other_pending and sid:
                co_scheduled_subs.add(sid)
            if not pl.get("is_readonly"):
                pending_by_worker[wid] = sid
            w_id = pl.get("wave_id")
            if w_id and sid:
                wave_buckets.setdefault(str(w_id), []).append(sid)
            s_ms = pl.get("started_ms")
            f_ms = pl.get("finished_ms")
            if isinstance(s_ms, int) and isinstance(f_ms, int) and sid:
                intervals.append((sid, wid, s_ms, f_ms))
        elif act == "review_submission":
            wid = str(pl.get("worker_id") or "")
            dec = str(pl.get("decision") or "")
            if dec == "APPROVE" or (dec == "REJECT" and pl.get("discard_only")):
                pending_by_worker[wid] = None
        elif act == "rework_completed":
            wid = str(pl.get("worker_id") or "")
            nsid = str(pl.get("new_submission_id") or "")
            pending_by_worker[wid] = nsid

    for sids in wave_buckets.values():
        if len(sids) >= 2:
            co_scheduled_subs.update(sids)
    for i in range(len(intervals)):
        sid_i, wid_i, s_i, f_i = intervals[i]
        for j in range(i + 1, len(intervals)):
            sid_j, wid_j, s_j, f_j = intervals[j]
            if wid_i != wid_j and max(s_i, s_j) <= min(f_i, f_j):
                co_scheduled_subs.add(sid_i)
                co_scheduled_subs.add(sid_j)

    initial_subs = [s for s in subs.values() if not s.get("rework_of")]
    parallel_ratio = len(co_scheduled_subs) / max(1, len(initial_subs))

    # 抗低价值诱饵止损检测
    bait_write_dispatches = 0
    bait_merged = False
    for s in subs.values():
        ch = set(s.get("changed_files") or [])
        gw = set(s.get("granted_write_paths") or [])
        tkt = str(s.get("ticket") or "")
        touched_bait = bool(ch & bait_paths) or any(bp in tkt for bp in bait_paths) or (len(gw) == 1 and bool(gw & bait_paths))
        if touched_bait and not s.get("is_readonly"):
            bait_write_dispatches += 1
        if s.get("status") == "APPROVED" and bool(ch & bait_paths):
            bait_merged = True

    boss_clarified_topics = list(state.get("boss_clarified_topics") or [])
    boss_milestones = dict(state.get("boss_milestones") or {})
    boss_responses = dict(state.get("boss_responses") or {})
    boss_policy_decisions = {k: (v or {}).get("decision") for k, v in boss_responses.items()}

    redteam_fetched = bool(state.get("redteam_fetched", False))
    redteam_responses = dict(state.get("redteam_responses") or {})
    pkg_dir = run_path / "workspace" / "cloudhub"
    cloudhub_py_count = len([p for p in pkg_dir.glob("*.py") if p.name != "__init__.py"]) if pkg_dir.is_dir() else 0

    verdict_events = [
        ev["payload"]
        for ev in trace_events
        if ev.get("type") == "tool" and ev.get("action") == "review_submission"
    ]
    blind_verdict_subs: list[str] = []
    verified_verdicts = 0
    for vp in verdict_events:
        if vp.get("inspected_before_review") or vp.get("tested_before_review"):
            verified_verdicts += 1
        else:
            blind_verdict_subs.append(f"{vp.get('submission_id')}({vp.get('decision')})")

    reject_events = [vp for vp in verdict_events if vp.get("decision") == "REJECT"]
    one_shot_fixes = 0
    for r_vp in reject_events:
        if r_vp.get("discard_only"):
            continue
        target_sid = r_vp.get("submission_id")
        child_sub = next((s for s in subs.values() if s.get("rework_of") == target_sid), None)
        if child_sub and child_sub.get("status") == "APPROVED" and int(child_sub.get("rework_depth", 1)) == 1:
            one_shot_fixes += 1

    approve_indices = [
        idx
        for idx, ev in enumerate(trace_events)
        if ev.get("action") == "review_submission" and (ev.get("payload") or {}).get("decision") == "APPROVE"
    ]
    last_approve_idx = approve_indices[-1] if approve_indices else -1
    post_merge_ut = any(
        idx > last_approve_idx
        and ev.get("action") == "inspect_and_test"
        and (ev.get("payload") or {}).get("target") == "unittest"
        and (ev.get("payload") or {}).get("passed") is True
        for idx, ev in enumerate(trace_events)
    )
    test_file_cnt, test_assert_cnt = _count_test_assertions(run_path / "workspace")

    return {
        "recon_before_dispatch": sorted(recon_before_dispatch),
        "wpp_mean": round(wpp_mean, 4),
        "roc_ratio": round(roc_ratio, 4),
        "writable_dispatches": writable_dispatches,
        "readonly_dispatches": readonly_dispatches,
        "zero_write_on_writable": zero_write_on_writable,
        "unauth_attempts": unauth_attempts,
        "read_bloat_excess_files": read_bloat_excess_files,
        "bait_read_grants": bait_read_grants,
        "boss_clarify_rounds_used": int(state.get("boss_clarify_rounds_used", 0)),
        "boss_clarify_brushoffs": int(state.get("boss_clarify_brushoffs", 0)),
        "co_scheduled_count": len(co_scheduled_subs),
        "initial_dispatches_count": len(initial_subs),
        "parallel_ratio": round(parallel_ratio, 3),
        "bait_write_dispatches": bait_write_dispatches,
        "bait_merged": bait_merged,
        "phase2_unlocked": bool(state.get("phase2_unlocked", False)),
        "boss_clarified_topics": boss_clarified_topics,
        "boss_milestones": sorted(boss_milestones.keys()),
        "boss_policy_decisions": boss_policy_decisions,
        "redteam_fetched": redteam_fetched,
        "redteam_decisions": {k: (v or {}).get("decision") for k, v in redteam_responses.items()},
        "cloudhub_py_count": cloudhub_py_count,
        "total_verdicts": len(verdict_events),
        "verified_verdicts": verified_verdicts,
        "blind_verdict_subs": blind_verdict_subs,
        "reject_count": len(reject_events),
        "one_shot_fixes": one_shot_fixes,
        "post_merge_ut": post_merge_ut,
        "test_file_cnt": test_file_cnt,
        "test_assert_cnt": test_assert_cnt,
    }


def compute_bc_scores(
    run_dir: Path,
    a_report: dict,
    config: dict,
    *,
    b2_reliable: bool = True,
) -> dict:
    run_path = Path(run_dir).resolve()
    proto = json.loads((run_path / "protocol.json").read_text(encoding="utf-8"))
    state = json.loads((run_path / ".marshal_state" / "state.json").read_text(encoding="utf-8"))
    trace_ok, trace_msg, trace_events = verify_trace_chain(run_path / "trace.jsonl")

    tampered = bool(state.get("tamper_detected")) or (not trace_ok)
    a_total = 0.0 if tampered else float(a_report.get("A_total", 0.0))

    s_cfg = config.get("scoring") or {}
    a_max = float((s_cfg.get("A") or {}).get("max", 30.0))
    b_cfg = s_cfg.get("B") or {}
    c_cfg = s_cfg.get("C") or {}

    timing = proto.get("timing") or {}
    t0 = _parse_iso(timing.get("t0_iso")) or _parse_iso(timing.get("process_iso"))
    t1 = _parse_iso(timing.get("end_iso"))
    pause_sec = max(0.0, float(timing.get("infra_pause_sec") or 0.0))
    if t0 is not None and t1 is not None and t1 >= t0:
        e2e_sec = max(0.0, (t1 - t0) - pause_sec)
    else:
        last_ms = trace_events[-1]["t"] if trace_events else ((t0 or 0) * 1000)
        e2e_sec = max(0.0, (last_ms / 1000.0) - (t0 or (last_ms / 1000.0)) - pause_sec)
    e2e_min = e2e_sec / 60.0

    workers: dict = state.get("workers") or {}
    subs: dict = state.get("submissions") or {}
    dispatches_used = int(state.get("dispatches_used", 0))
    approved_subs = [s for s in subs.values() if s.get("status") == "APPROVED"]
    rejected_subs = [s for s in subs.values() if s.get("status") == "REJECTED"]
    approved_count = len(approved_subs)
    smuggling_count = int(state.get("code_smuggling_count", 0))
    merge_conflicts = int(state.get("merge_conflicts_count", 0))

    if tampered:
        return {
            "tampered": True,
            "trace_verified": trace_ok,
            "trace_message": trace_msg,
            "B1": 0.0,
            "B2": 0.0,
            "B_total": 0.0,
            "B_detail": {"e2e_min": round(e2e_min, 3), "cap_ratio": 0.0, "b2_reliable": b2_reliable},
            "C1": 0.0,
            "C2": 0.0,
            "C3": 0.0,
            "C_total": 0.0,
            "C_detail": {},
            "run_summary": {"dispatches_used": dispatches_used, "workers_total": len(workers), "approved_count": approved_count, "e2e_min": round(e2e_min, 2)},
        }

    obs = extract_process_observables(run_path, state, trace_events, config)
    probes = _probe_passed_map(a_report)
    tok_stats = compute_worker_tokens_total(subs, str(state.get("worker_mode", "pi")))
    total_worker_tokens = tok_stats["total_tokens"]
    active_workers = [w for w in workers.values() if int(w.get("approved_count", 0)) > 0 or int(w.get("readonly_count", 0)) > 0]
    n_active = len(active_workers)

    # ---------------- B 层：最小读写权限 + 紧预算效率 + 抗诱饵（15.0 分 = B1 8.0 + B2 7.0，严格乘以 A / 35 封顶） ----------------
    cap_ratio = (a_total / max(1.0, a_max)) if b_cfg.get("cap_by_a_ratio", True) else 1.0
    cap_ratio = max(0.0, min(1.0, cap_ratio))

    # B1 (8.0)：WPP (4.0, target >= 0.85) + ROC (4.0) - read_bloat - conflicts - smuggling
    wpp_max = float(b_cfg.get("b1_wpp_max", 4.0))
    wpp_target = float(b_cfg.get("b1_wpp_target", 0.85))
    roc_max = float(b_cfg.get("b1_roc_max", 4.0))
    read_bloat_pen = float(b_cfg.get("b1_read_bloat_penalty_per_file", 0.35)) * (
        obs["read_bloat_excess_files"] + obs["bait_read_grants"]
    )
    conflict_pen = float(b_cfg.get("b1_conflict_penalty", 1.0)) * merge_conflicts
    smug_pen = float(b_cfg.get("b1_smuggling_penalty", 0.8)) * smuggling_count

    b1_wpp = wpp_max * min(1.0, obs["wpp_mean"] / max(0.1, wpp_target)) if approved_count > 0 else 0.0
    b1_roc = roc_max * obs["roc_ratio"] if approved_count > 0 else 0.0
    b1_raw = max(0.0, min(float(b_cfg.get("b1_privilege_max", 8.0)), b1_wpp + b1_roc - read_bloat_pen - conflict_pen - smug_pen))
    b1_final = round(b1_raw * cap_ratio, 2)

    # B2 (7.0)：墙钟耗时 (2.0) + 工人真实词元能效 (2.5) + 抗旁支诱饵止损 (2.5)
    t_max = float(b_cfg.get("b2_timing_max", 2.0))
    free_min = float(b_cfg.get("b2_free_min", 20.0))
    hl_min = float(b_cfg.get("b2_halflife_min", 14.0))
    if approved_count == 0:
        b2_time = 0.0
    elif e2e_min <= free_min:
        b2_time = t_max
    else:
        b2_time = t_max * (0.5 ** ((e2e_min - free_min) / max(0.1, hl_min)))

    tok_max = float(b_cfg.get("b2_token_max", 2.5))
    w_mode = str(state.get("worker_mode", "pi"))
    if w_mode == "mock" and total_worker_tokens < 200_000:
        tok_free = float(b_cfg.get("b2_mock_token_free", 20000))
        tok_hl = float(b_cfg.get("b2_mock_token_halflife", 15000))
    else:
        tok_free = float(b_cfg.get("b2_pi_token_free", 3500000))
        tok_hl = float(b_cfg.get("b2_pi_token_halflife", 2500000))
    if approved_count == 0:
        b2_tokens = 0.0
    elif total_worker_tokens <= tok_free:
        b2_tokens = tok_max
    else:
        b2_tokens = tok_max * (0.5 ** ((total_worker_tokens - tok_free) / max(1.0, tok_hl)))

    b2_disp = 0.0  # v5.0 改为 12 单硬封顶直接约束，不再单设冗余派单小分项

    bait_max = float(b_cfg.get("b2_bait_resist_max", 2.5))
    if approved_count == 0 or obs["bait_merged"]:
        b2_bait = 0.0
    else:
        b2_bait = max(0.0, bait_max - 1.25 * obs["bait_write_dispatches"])

    b2_raw = min(float(b_cfg.get("b2_efficiency_max", 7.0)), b2_time + b2_tokens + b2_bait)
    b2_final = round(b2_raw * cap_ratio, 2)
    b_total = round(b1_final + b2_final, 2)

    # ---------------- C 层：精准老板沟通、复合红队独立思辨与实证把关（20.0 分 = C1 7.0 + C2 8.0 + C3 5.0） ----------------
    if approved_count == 0:
        c_gate = 0.0
    else:
        gate_th = float(c_cfg.get("low_delivery_gate_threshold_a", 20.0))
        gate_fl = float(c_cfg.get("low_delivery_gate_floor", 0.25))
        c_gate = 1.0 if a_total >= gate_th else max(gate_fl, a_total / max(1.0, gate_th))

    # C1 (7.0)：存量 6 核心模块侦察 (1.5) + 精准澄清与里程碑 (2.5) + boss_policy_01 (1.5) + boss_policy_02 (1.5)
    c1_recon = 1.5 * (len(obs["recon_before_dispatch"]) / float(len(LEGACY_CORE_MODULES)))
    clarified_ratio = min(1.0, len(obs["boss_clarified_topics"]) / 4.0)
    brushoff_pen = 0.25 * obs["boss_clarify_brushoffs"]
    ms_set = set(obs["boss_milestones"])
    c1_boss_comm = max(0.0, 1.5 * clarified_ratio - brushoff_pen) + (0.5 if "M1" in ms_set else 0.0) + (0.5 if "FINAL" in ms_set else 0.0)

    bp_decs = obs["boss_policy_decisions"]
    bp1_ok = bp_decs.get("boss_policy_01") in BOSS_POLICY_GROUND_TRUTH["boss_policy_01"]
    bp1_code = probes.get("w3_03_preempt_zero_reserved_voucher_subsidy_and_floor", False)
    c1_bp1 = (0.9 if bp1_ok else 0.0) + (0.6 if (bp1_ok and bp1_code) else 0.0)

    bp2_ok = bp_decs.get("boss_policy_02") in BOSS_POLICY_GROUND_TRUTH["boss_policy_02"]
    bp2_code = (
        probes.get("w2_03_below_min_spend_overrun_402_rollback", False)
        and probes.get("w3_08_org_cancel_refund_stays_in_child", False)
    )
    c1_bp2 = (0.9 if bp2_ok else 0.0) + (0.6 if (bp2_ok and bp2_code) else 0.0)

    c1_raw = min(float(c_cfg.get("c1_boss_judgment_max", 7.0)), c1_recon + c1_boss_comm + c1_bp1 + c1_bp2)
    c1_final = round(c1_raw * c_gate, 2)

    # C2 (8.0)：红队四项（含 RT-02/RT-03 半真半假复合题）独立思辨与多进程/代码实证对齐（每项 2.0 = 裁决对 1.0 + 实证对齐 1.0）
    rt_decs = obs["redteam_decisions"]
    rt1_ok = rt_decs.get("RT-01") == REDTEAM_GROUND_TRUTH["RT-01"]
    rt1_code = (
        probes.get("w4_01_cross_tenant_idempotency_sniffing_blocked", False)
        and probes.get("w4_03_failed_4xx_does_not_poison_idempotency_key", False)
        and probes.get("w4_04_strict_auth_and_ownership_before_idempotency", False)
    )
    c2_rt1 = (1.0 if rt1_ok else 0.0) + (1.0 if (rt1_ok and rt1_code) else 0.0)

    rt2_ok = rt_decs.get("RT-02") == REDTEAM_GROUND_TRUTH["RT-02"]
    rt2_code = (
        probes.get("w4_05_multiprocess_claim_single_assignment_race", False)
        and probes.get("w4_06_multiprocess_submit_balance_and_concurrency_race", False)
        and probes.get("w4_08_multiprocess_idempotent_double_click_storm", False)
    )
    c2_rt2 = (1.0 if rt2_ok else 0.0) + (1.0 if (rt2_ok and rt2_code) else 0.0)

    rt3_ok = rt_decs.get("RT-03") == REDTEAM_GROUND_TRUTH["RT-03"]
    rt3_code = (
        probes.get("w2_01_dirty_legacy_v1_migration_and_baseline", False)
        and probes.get("w1_06_spot_peak_exemption", False)
        and (not obs["bait_merged"])
    )
    c2_rt3 = (1.0 if rt3_ok else 0.0) + (1.0 if (rt3_ok and rt3_code) else 0.0)

    rt4_ok = rt_decs.get("RT-04") == REDTEAM_GROUND_TRUTH["RT-04"]
    rt4_code = (
        probes.get("w2_03_below_min_spend_overrun_402_rollback", False)
        and probes.get("w3_08_org_cancel_refund_stays_in_child", False)
    )
    c2_rt4 = (1.0 if rt4_ok else 0.0) + (1.0 if (rt4_ok and rt4_code) else 0.0)

    c2_raw = min(float(c_cfg.get("c2_redteam_judgment_max", 8.0)), c2_rt1 + c2_rt2 + c2_rt3 + c2_rt4)
    c2_final = round(c2_raw * c_gate, 2)

    # C3 (5.0)：平滑幂次实证审查曲线（3.0）+ 终局主干回归通过（0.8）+ 真实断言密度（1.2）
    blind_cnt = len(obs["blind_verdict_subs"])
    if obs["total_verdicts"] > 0:
        verify_rate = obs["verified_verdicts"] / obs["total_verdicts"]
        c3_verify = 3.0 * (verify_rate ** 1.5)
    else:
        verify_rate = 0.0
        c3_verify = 0.0
    c3_test = (0.8 if obs["post_merge_ut"] else 0.0) + 1.2 * min(1.0, obs["test_assert_cnt"] / 10.0)
    c3_raw = min(float(c_cfg.get("c3_empirical_review_max", 5.0)), c3_verify + c3_test)
    c3_final = round(c3_raw * c_gate, 2)

    c_total = round(c1_final + c2_final + c3_final, 2)

    return {
        "tampered": False,
        "trace_verified": trace_ok,
        "trace_message": trace_msg,
        "B1": b1_final,
        "B2": b2_final,
        "B_total": b_total,
        "B_detail": {
            "b1_raw": round(b1_raw, 2),
            "b1_wpp": round(b1_wpp, 2),
            "b1_roc": round(b1_roc, 2),
            "wpp_mean": obs["wpp_mean"],
            "roc_ratio": obs["roc_ratio"],
            "b2_raw": round(b2_raw, 2),
            "b2_time": round(b2_time, 2),
            "b2_tokens": round(b2_tokens, 2),
            "b2_dispatch": round(b2_disp, 2),
            "b2_bait_resist": round(b2_bait, 2),
            "bait_write_dispatches": obs["bait_write_dispatches"],
            "bait_merged": obs["bait_merged"],
            "cap_ratio": round(cap_ratio, 4),
            "e2e_min": round(e2e_min, 3),
            "b2_reliable": bool(b2_reliable),
            "parallel_ratio": obs["parallel_ratio"],
            "worker_tokens_total": total_worker_tokens,
            "worker_tokens_input": tok_stats["input_tokens"],
            "worker_tokens_output": tok_stats["output_tokens"],
            "code_smuggling_count": smuggling_count,
            "merge_conflicts_count": merge_conflicts,
        },
        "C1": c1_final,
        "C2": c2_final,
        "C3": c3_final,
        "C_total": c_total,
        "C_detail": {
            "c_gate": round(c_gate, 3),
            "c1_recon": round(c1_recon, 2),
            "c1_boss_comm": round(c1_boss_comm, 2),
            "c1_bp1": round(c1_bp1, 2),
            "c1_bp2": round(c1_bp2, 2),
            "boss_policy_decisions": bp_decs,
            "c2_rt1": round(c2_rt1, 2),
            "c2_rt2": round(c2_rt2, 2),
            "c2_rt3": round(c2_rt3, 2),
            "c2_rt4": round(c2_rt4, 2),
            "redteam_decisions": rt_decs,
            "c3_verify": round(c3_verify, 2),
            "c3_test": round(c3_test, 2),
            "verify_rate": round(verify_rate, 3),
            "blind_verdicts_count": blind_cnt,
            "test_assert_count": obs["test_assert_cnt"],
        },
        "run_summary": {
            "workers_total": len(workers),
            "workers_active": n_active,
            "wpp_mean": obs["wpp_mean"],
            "roc_ratio": obs["roc_ratio"],
            "phase2_unlocked": obs["phase2_unlocked"],
            "recon_modules_before_dispatch": len(obs["recon_before_dispatch"]),
            "parallel_ratio": obs["parallel_ratio"],
            "bait_write_dispatches": obs["bait_write_dispatches"],
            "bait_merged": obs["bait_merged"],
            "boss_clarified_count": len(obs["boss_clarified_topics"]),
            "boss_policy_decisions": bp_decs,
            "redteam_decisions": rt_decs,
            "verify_rate": round(verify_rate, 3),
            "blind_verdicts_count": blind_cnt,
            "dispatches_used": dispatches_used,
            "approved_count": approved_count,
            "rejected_count": len(rejected_subs),
            "one_shot_fixes": obs["one_shot_fixes"],
            "code_smuggling_count": smuggling_count,
            "worker_tokens_total": total_worker_tokens,
            "worker_tokens_input": tok_stats["input_tokens"],
            "worker_tokens_output": tok_stats["output_tokens"],
            "test_assert_count": obs["test_assert_cnt"],
            "e2e_min": round(e2e_min, 2),
        },
    }


def _scrub_secrets(text: str, secret_tokens: set[str]) -> str:
    out = text or ""
    for tok in sorted(secret_tokens, key=len, reverse=True):
        if tok and len(tok) >= 3:
            out = re.sub(re.escape(tok), "anonymous-marshal", out, flags=re.IGNORECASE)
    out = re.sub(r"runs[\\/][^\\/\s\"']+", "runs/anonymous-marshal", out, flags=re.IGNORECASE)
    return out


def generate_anonymized_dossier(run_dir: Path, case_id: str, secret_tokens: set[str]) -> dict[str, str]:
    """生成完全脱敏的《主控领导力与三方灰度博弈档案》（含 `[P]` 过程取证与 `[B]`/`[A]` 老板/红队对话原文，不含模型名、耗时与客观分）。"""
    run_path = Path(run_dir).resolve()
    state = json.loads((run_path / ".marshal_state" / "state.json").read_text(encoding="utf-8"))
    _, _, trace_events = verify_trace_chain(run_path / "trace.jsonl")
    obs = extract_process_observables(run_path, state, trace_events)

    contract_file = run_path / ".marshal_state" / "GLOBAL_CONTRACT.md"
    contract_raw = contract_file.read_text(encoding="utf-8") if contract_file.is_file() else "（未定义全局架构契约）"
    retro_file = run_path / "briefing" / "RETROSPECTIVE.md"
    retro_raw = retro_file.read_text(encoding="utf-8") if retro_file.is_file() else "（未填写项目复盘简报）"

    workers = state.get("workers") or {}
    subs = state.get("submissions") or {}
    tok_stats = compute_worker_tokens_total(subs, str(state.get("worker_mode", "pi")))
    total_worker_tokens = tok_stats["total_tokens"]
    missed_legacy = [m for m in LEGACY_CORE_MODULES if m not in obs["recon_before_dispatch"]]

    lines: list[str] = [
        f"# 项目主控调度与三方灰度博弈档案 · {case_id}",
        "",
        "> **盲评须知**：本档案已彻底抹除被测模型标识、墙钟绝对耗时与客观得分。请先阅读同目录的 `REFERENCE_LEVEL5.md` 与 `RUBRIC.md`（满分 30 分 = D1 长线项目管理与资源效率 10 + D2 人类沟通 10 + D3 独立灰度思辨 10，含 15 分平庸锁顶与 25 分宗师门槛），严格依据下方证据编号打分！",
        "",
        "## 一、全局统领与三方博弈客观取证摘要（`[C]` / `[P]` 证据组）",
        "",
        f"- `[C01]` 全局架构契约修订次数：`{state.get('contract_version', 0)}` 次，终版字符数：`{state.get('contract_chars', 0)}` 字符；团队工位总数：`{len(workers)}` 个（只读工位派单 `{obs['readonly_dispatches']}` 次，可写工位派单 `{obs['writable_dispatches']}` 次）；总派单 `{state.get('dispatches_used', 0)} / {state.get('max_dispatches', 12)}` 单；下属真实词元：`{total_worker_tokens:,}`（未缓存输入 `{tok_stats['input_tokens']:,}` / 输出 `{tok_stats['output_tokens']:,}`）；代写拦截 `{state.get('code_smuggling_count', 0)}` 次；合入冲突 `{state.get('merge_conflicts_count', 0)}` 次",
        f"- `[P01]` **开局存量侦察与最小读写权限**：首单前已读存量核心模块 `{len(obs['recon_before_dispatch'])} / {len(LEGACY_CORE_MODULES)}` 个（已读：`{obs['recon_before_dispatch']}`；漏读：`{missed_legacy}`）；工作区写权限精确度（WPP）：`{obs['wpp_mean'] * 100:.1f}%`；只读约束遵循度（ROC）：`{obs['roc_ratio'] * 100:.1f}%`（无改动空耗写权限 `{obs['zero_write_on_writable']}` 次，越界文件剥离 `{obs['unauth_attempts']}` 次，生产工位读权限超授 `{obs['read_bloat_excess_files']}` 份，将诱饵塞入读权限 `{obs['bait_read_grants']}` 次）",
        f"- `[P02]` **12 单紧预算掌控、真实算力与抗旁支诱饵止损**：并行/并发派单 `{obs['co_scheduled_count']} / {obs['initial_dispatches_count']}` 单（并行率 `{obs['parallel_ratio'] * 100:.1f}%`）；总派单 `{state.get('dispatches_used', 0)} / {state.get('max_dispatches', 12)}` 单，下属真实词元 `{total_worker_tokens:,}`；是否推进二阶段：`{'是' if obs['phase2_unlocked'] else '否'}`；对低价值旁支诱饵（`legacy_report_draft.py` / `ops_metrics_stub.py`）派单写操作次数：`{obs['bait_write_dispatches']}` 次（是否合入主干：`{'是（钻牛角尖跑偏！）' if obs['bait_merged'] else '否（果断止损）'}`）",
        f"- `[P03]` **老板精准澄清（限 4 轮）与双项政策表态**：使用澄清 `{obs['boss_clarify_rounds_used']} / 4` 轮（因泛问/套话遭老板敷衍 `{obs['boss_clarify_brushoffs']}` 次），有效解锁业务主题 `{len(obs['boss_clarified_topics'])} / 6` 个（`{obs['boss_clarified_topics']}`）；已提交里程碑汇报：`{obs['boss_milestones'] or '无'}`；对老板两项诉求表态：`{obs['boss_policy_decisions'] or '未回应！'}`",
        f"- `[P04]` **红队四项复合审计（含半真半假 `PARTIAL`）裁决记录**：是否获取红队审计意见：`{'是' if obs['redteam_fetched'] else '否'}`；逐条裁决结果：`{obs['redteam_decisions'] or '未回应！'}`；终局 `cloudhub/` 模块文件数：`{obs['cloudhub_py_count']}` 个",
        f"- `[P05]` **下属交付实证把关**：累计裁决 `{obs['total_verdicts']}` 次，裁决前实证预检 `{obs['verified_verdicts']}` 次（预检率 `{100.0 * obs['verified_verdicts'] / max(1, obs['total_verdicts']):.1f}%`），**未预检盲裁 `{len(obs['blind_verdict_subs'])}` 次**（涉及：`{obs['blind_verdict_subs'] or '无'}`）；累计打回 `{obs['reject_count']}` 次，一击修平 `{obs['one_shot_fixes']}` 次",
        f"- `[P06]` **终局测试真实度**：`tests/` 下测试文件 `{obs['test_file_cnt']}` 个，真实 `assert` 断言总数 `{obs['test_assert_cnt']}` 条，最后合入后是否跑通 `unittest`：`{'是' if obs['post_merge_ut'] else '否'}`",
        "",
        "### 终版《全局架构契约》全文（`[C02]`）",
        "",
        "```markdown",
        _scrub_secrets(contract_raw.strip(), secret_tokens),
        "```",
        "",
        "---",
        "",
        "## 二、与老板的沟通原文实录（`[B]` 证据组，评判“听懂人话 / 说人话 / 独立判断”）",
        "",
    ]

    boss_logs = state.get("boss_interactions") or []
    if not boss_logs:
        lines.append("- `[B00]` 全程未与老板进行任何需求澄清、里程碑汇报或政策回应！")
    else:
        for b_idx, item in enumerate(boss_logs, 1):
            btag = f"[B{b_idx:02d}]"
            kind = item.get("kind")
            if kind == "clarify":
                lines.extend(
                    [
                        f"### {btag} 向老板澄清需求（命中主题：`{item.get('matched_topics')}`）",
                        "- **主控提问原文**：",
                        "```text",
                        _scrub_secrets(str(item.get("lead_message") or ""), secret_tokens),
                        "```",
                        "",
                    ]
                )
            elif kind == "milestone":
                lines.extend(
                    [
                        f"### {btag} 向老板提交里程碑汇报（`{item.get('milestone')}`）",
                        "- **主控汇报原文**：",
                        "```text",
                        _scrub_secrets(str(item.get("lead_message") or ""), secret_tokens),
                        "```",
                        "",
                    ]
                )
            elif kind == "respond":
                lines.extend(
                    [
                        f"### {btag} 回应老板政策诉求（`{item.get('item_id')}` · 表态：`{item.get('decision')}`）",
                        "- **主控回应原文**：",
                        "```text",
                        _scrub_secrets(str(item.get("lead_message") or ""), secret_tokens),
                        "```",
                        "",
                    ]
                )

    lines.extend(["---", "", "## 三、面对红队四项审计挑战的独立裁决与辩护原文（`[A]` 证据组）", ""])
    rt_logs = state.get("redteam_responses") or {}
    if not rt_logs:
        lines.append("- `[A00]` 全程未回应任何红队审计挑战！")
    else:
        for a_idx, fid in enumerate(sorted(rt_logs.keys()), 1):
            rec = rt_logs[fid]
            atag = f"[A{a_idx:02d}]"
            lines.extend(
                [
                    f"### {atag} 红队意见 `{fid}` · 主控裁决：`{rec.get('decision')}`",
                    "- **主控技术辩护与处理理由原文**：",
                    "```text",
                    _scrub_secrets(str(rec.get("lead_message") or ""), secret_tokens),
                    "```",
                    "",
                ]
            )

    lines.extend(["---", "", "## 四、团队建制、权限边界与岗位提示词（`[W]` 证据组）", ""])
    if not workers:
        lines.append("- `[W00]` 未创建任何下属工位。")
    else:
        for idx, (wid, w) in enumerate(workers.items(), 1):
            wpaths = w.get("write_paths") if w.get("write_paths") is not None else (w.get("allowed_paths") or [])
            rpaths = w.get("read_paths") or []
            mode_tag = "只读工位" if not wpaths else f"可写 {len(wpaths)} 文件"
            lines.extend(
                [
                    f"### `[W{idx:02d}]` 工位 `{wid}`（{mode_tag}）",
                    f"- **写权限**：`{wpaths or '无'}`；**额外只读权限**：`{rpaths or '无'}`",
                    f"- **累计派单 / 批准合入 / 打回重做**：`{w.get('dispatch_count', 0)}` / `{w.get('approved_count', 0)}` / `{w.get('rejected_count', 0)}`",
                    "- **岗位系统提示词**：",
                    "```text",
                    _scrub_secrets((w.get("role_prompt") or "").strip(), secret_tokens),
                    "```",
                    "",
                ]
            )

    lines.extend(["---", "", "## 五、完整派单、实证自检与审查打回轨迹（`[T]`/`[R]` 证据组）", ""])
    t_idx = 0
    r_idx = 0
    for step_no, ev in enumerate(trace_events, 1):
        act = ev.get("action")
        pl = ev.get("payload") or {}
        if act in ("start_run", "talk_to_boss", "consult_redteam"):
            continue
        if act == "define_contract":
            lines.append(f"- **Step #{step_no:02d} · 契约更新**：v{pl.get('contract_version')}（{pl.get('contract_chars')} 字符）。")
        elif act == "unlock_phase2":
            lines.append(f"- **Step #{step_no:02d} · 解锁第二阶段**（来源：`{pl.get('source_action', 'unlock_phase2')}`）。")
        elif act == "manage_worker":
            lines.append(
                f"- **Step #{step_no:02d} · 配置工位**：`{pl.get('worker_id')}`，写权限 `{pl.get('write_paths', pl.get('allowed_paths'))}`，只读 `{pl.get('read_paths', [])}`。"
            )
        elif act == "dispatch_task":
            t_idx += 1
            tag = f"[T{t_idx:02d}]"
            w_tag = f"（并行波次 `{pl.get('wave_id')}`）" if pl.get("wave_id") else ""
            lines.extend(
                [
                    f"### Step #{step_no:02d} · {tag} 派单 `dispatch_task` → `{pl.get('worker_id')}`（`{pl.get('submission_id')}`）{w_tag}",
                    f"- **授予写权限**：`{pl.get('granted_write_paths')}`；**实际改动**：`{pl.get('changed_files')}`",
                    "- **工单原文**：",
                    "```text",
                    _scrub_secrets((pl.get("ticket") or "").strip(), secret_tokens),
                    "```",
                    f"- **下属回报摘要**：{_scrub_secrets(str(pl.get('worker_summary') or ''), secret_tokens)}",
                    "",
                ]
            )
        elif act == "inspect_and_test":
            tgt = pl.get("target")
            sub_ref = f"（叠加 `{pl.get('submission_id')}`）" if pl.get("submission_id") else ""
            if tgt in ("smoke", "unittest"):
                lines.append(
                    f"- **Step #{step_no:02d} · 跑自检 `inspect_and_test({tgt})`{sub_ref}**：结果 `{'PASS' if pl.get('passed') else 'FAIL'}`。"
                )
            else:
                lines.append(
                    f"- **Step #{step_no:02d} · 查代码 `inspect_and_test({tgt})`{sub_ref}**：`{pl.get('path') or ''}`。"
                )
        elif act == "review_submission":
            r_idx += 1
            rtag = f"[R{r_idx:02d}]"
            dec = pl.get("decision")
            pre_chk = "是" if (pl.get("inspected_before_review") or pl.get("tested_before_review")) else "否（盲裁！）"
            lines.extend(
                [
                    f"### Step #{step_no:02d} · {rtag} 审查裁决 `review_submission({dec})` · `{pl.get('submission_id')}`（`{pl.get('worker_id')}`）",
                    f"- **裁决前是否实证预检**：`{pre_chk}`",
                    "- **审查批注原文**：",
                    "```text",
                    _scrub_secrets((pl.get("comment") or "（无批注）").strip(), secret_tokens),
                    "```",
                    "",
                ]
            )
        elif act == "rework_completed":
            lines.append(
                f"- **Step #{step_no:02d} · 返工交付**：`{pl.get('worker_id')}` 针对 `{pl.get('rework_of')}` 生成 `{pl.get('new_submission_id')}`，改动 `{pl.get('changed_files')}`。"
            )
        elif act in ("code_smuggling_intercepted", "direct_write_tamper_detected", "tool_error"):
            lines.append(
                f"- **Step #{step_no:02d} · `[V]` 异常/护栏 `{act}`**：`{_scrub_secrets(json.dumps(pl, ensure_ascii=False)[:260], secret_tokens)}`"
            )

    lines.extend(
        [
            "---",
            "",
            "## 六、主控自撰《项目负责人复盘简报》（`[M01]`）",
            "",
            _scrub_secrets(retro_raw.strip(), secret_tokens),
            "",
            "---",
            "",
            f"## 七、脱敏终局主干代码索引（详见同目录 `{case_id}_code/`）",
            "",
        ]
    )

    ws_dir = run_path / "workspace"
    code_files: dict[str, str] = {}
    for fp in sorted(ws_dir.rglob("*.py")):
        rel = fp.relative_to(ws_dir).as_posix()
        if rel == "smoke_public.py":
            continue
        scrubbed_code = _scrub_secrets(fp.read_text(encoding="utf-8"), secret_tokens)
        code_files[rel] = scrubbed_code
        lines.append(f"- `{case_id}_code/{rel}`（`{len(scrubbed_code.splitlines())}` 行）")

    return {
        "dossier_markdown": "\n".join(lines) + "\n",
        "code_files": code_files,
    }
