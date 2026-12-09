# -*- coding: utf-8 -*-
"""客观计分合成引擎（src/scoring/metrics.py · xiaonuo-v5.0）：核心四模块(55)+木桶封顶 + 极限性能/P99尾延迟/节奏凸曲线(25) = 客观 80 分。"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent


def load_config(root: Path = ROOT) -> dict[str, Any]:
    return json.loads((Path(root) / "configs" / "benchmark.json").read_text(encoding="utf-8"))


def _convex_score(
    val: float | None,
    full_val: float,
    zero_val: float,
    max_pts: float,
    *,
    lower_is_better: bool,
    exponent: float = 1.0,
) -> float:
    if val is None or not math.isfinite(val):
        return 0.0
    if lower_is_better:
        if val <= full_val:
            return round(max_pts, 4)
        if val >= zero_val:
            return 0.0
        ratio = (zero_val - val) / max(1e-9, zero_val - full_val)
    else:
        if val >= full_val:
            return round(max_pts, 4)
        if val <= zero_val:
            return 0.0
        ratio = (val - zero_val) / max(1e-9, full_val - zero_val)
    clamped = max(0.0, min(1.0, ratio))
    return round(max_pts * (clamped ** max(0.1, float(exponent))), 4)


def _two_segment_log_score(
    val: float | None,
    zero_val: float,
    mid_val: float,
    full_val: float,
    mid_ratio: float,
    max_pts: float,
) -> float:
    """两段式对数吞吐曲线：zero_val 归零，mid_val 处达 mid_ratio 占比，full_val 处满分。"""
    if val is None or not math.isfinite(val) or val <= zero_val:
        return 0.0
    if val >= full_val:
        return round(max_pts, 4)
    z = max(1e-6, float(zero_val))
    m = max(z * 1.01, float(mid_val))
    f = max(m * 1.01, float(full_val))
    mr = max(0.05, min(0.95, float(mid_ratio)))
    if val <= m:
        seg = math.log(val / z) / math.log(m / z)
        return round(max_pts * mr * max(0.0, min(1.0, seg)), 4)
    seg = math.log(val / m) / math.log(f / m)
    return round(max_pts * (mr + (1.0 - mr) * max(0.0, min(1.0, seg))), 4)


def apply_barrel_cap(
    m1: float,
    m2: float,
    m3: float,
    m4: float,
    cfg: dict[str, Any],
) -> tuple[float, float, str, float]:
    """根据四模块最低得分率施加短板木桶封顶，返回 (raw_core, capped_core, cap_name, min_ratio)。"""
    w = cfg["weights"]
    ratios = {
        "M1": m1 / float(w["M1_protocol_streaming"]),
        "M2": m2 / float(w["M2_clean_async_pipeline"]),
        "M3": m3 / float(w["M3_framework_collaboration"]),
        "M4": m4 / float(w["M4_ops_cli_diagnostics"]),
    }
    min_ratio = min(ratios.values())
    raw_core = round(m1 + m2 + m3 + m4, 2)
    capped = raw_core
    cap_name = "none"
    for rule in sorted(cfg.get("barrel_caps") or [], key=lambda r: float(r["min_module_ratio_lt"])):
        if min_ratio < float(rule["min_module_ratio_lt"]):
            limit = float(rule["core_max_score"])
            if raw_core > limit:
                capped = round(limit, 2)
                cap_name = str(rule["name"])
            else:
                cap_name = f"{rule['name']}(under_limit)"
            break
    return raw_core, capped, cap_name, round(min_ratio, 4)


def compute_objective_score(
    m1_res: dict[str, Any],
    m2_res: dict[str, Any],
    m3_res: dict[str, Any],
    m4_res: dict[str, Any],
    *,
    e2e_seconds: float | None,
    c2_reliable: bool,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    w = cfg["weights"]
    eff = cfg["efficiency"]

    m1_score = round(min(float(w["M1_protocol_streaming"]), max(0.0, float(m1_res.get("score", 0.0)))), 2)
    m2_score = round(min(float(w["M2_clean_async_pipeline"]), max(0.0, float(m2_res.get("score", 0.0)))), 2)
    m3_score = round(min(float(w["M3_framework_collaboration"]), max(0.0, float(m3_res.get("score", 0.0)))), 2)
    m4_score = round(min(float(w["M4_ops_cli_diagnostics"]), max(0.0, float(m4_res.get("score", 0.0)))), 2)

    raw_core, capped_core, barrel_cap, min_ratio = apply_barrel_cap(m1_score, m2_score, m3_score, m4_score, cfg)

    # E1a (4.0): M1 36MB 大流峰值内存红线（<=0.40MB满分/>=4.0MB归零）+ 36MB 解析耗时（<=full_sec满分/>=zero_sec归零）
    m1_ratio = m1_score / float(w["M1_protocol_streaming"])
    tm_mb = m1_res.get("large_tracemalloc_peak_mb")
    rss_mb = m1_res.get("large_rss_delta_mb")
    m1_sec = m1_res.get("large_elapsed_sec")
    e1a_max = float(w["E1a_m1_memory_redline"])
    if m1_res.get("large_accuracy_ok"):
        tm_pts = _convex_score(
            tm_mb,
            float(eff["m1_tracemalloc_full_mb"]),
            float(eff["m1_tracemalloc_zero_mb"]),
            e1a_max * 0.40,
            lower_is_better=True,
            exponent=float(eff.get("m1_mem_exponent", 1.5)),
        )
        rss_pts = _convex_score(
            rss_mb,
            float(eff["m1_rss_delta_full_mb"]),
            float(eff["m1_rss_delta_zero_mb"]),
            e1a_max * 0.15,
            lower_is_better=True,
            exponent=1.4,
        )
        sec_pts = _convex_score(
            m1_sec,
            float(eff["m1_parse_sec_full"]),
            float(eff["m1_parse_sec_zero"]),
            e1a_max * 0.45,
            lower_is_better=True,
            exponent=float(eff.get("m1_sec_exponent", 1.5)),
        )
        e1a = round((tm_pts + rss_pts + sec_pts) * min(1.0, m1_ratio / 0.6), 2)
    else:
        e1a = 0.0

    # E1b (6.0): M2 20万高基数全链路清洗 Hub 进程有界内存红线（<=8.0MB满分/>=20.0MB归零，1.6次方凸曲线）
    m2_ratio = m2_score / float(w["M2_clean_async_pipeline"])
    m2_rss_mb = m2_res.get("m2_mem_rss_delta_mb")
    e1b_max = float(w["E1b_m2_pipeline_memory_redline"])
    if m2_res.get("m2_mem_accuracy_ok"):
        e1b_raw = _convex_score(
            m2_rss_mb,
            float(eff["m2_mem_rss_delta_full_mb"]),
            float(eff["m2_mem_rss_delta_zero_mb"]),
            e1b_max,
            lower_is_better=True,
            exponent=float(eff.get("m2_mem_exponent", 1.6)),
        )
        e1b = round(e1b_raw * min(1.0, m2_ratio / 0.5), 2)
    else:
        e1b = 0.0

    # E1c (6.0): 两段式对数吞吐曲线 (50%) + 20路恶意洪泛正常租户 P99 尾延迟护盾 (50%，1.5次方凸曲线)
    m3_ratio = m3_score / float(w["M3_framework_collaboration"])
    rps = m2_res.get("throughput_rps")
    read_p99_ms = m3_res.get("highload_read_p99_ms")
    e1c_max = float(w["E1c_pipeline_throughput"])
    rps_pts = _two_segment_log_score(
        rps,
        float(eff["pipeline_rps_zero"]),
        float(eff["pipeline_rps_mid"]),
        float(eff["pipeline_rps_full"]),
        float(eff.get("pipeline_rps_mid_ratio", 0.55)),
        e1c_max * 0.50,
    )
    p99_pts = _convex_score(
        read_p99_ms,
        float(eff["highload_read_p99_full_ms"]),
        float(eff["highload_read_p99_zero_ms"]),
        e1c_max * 0.50,
        lower_is_better=True,
        exponent=float(eff.get("highload_read_p99_exponent", 1.5)),
    )
    e1c = round(rps_pts * (m2_ratio ** 1.5) + p99_pts * (m3_ratio ** 1.5), 2)

    # E1d (4.0): M4 Node 24 TS CLI 5万条大批量诊断效率（<=0.75s / <=88MB 满分，凸曲线）
    m4_ratio = m4_score / float(w["M4_ops_cli_diagnostics"])
    cli_sec = m4_res.get("batch_diagnose_sec")
    cli_rss = m4_res.get("batch_diagnose_peak_rss_mb")
    e1d_max = float(w["E1d_cli_batch_efficiency"])
    if m4_res.get("batch_diagnose_ok"):
        t_pts = _convex_score(
            cli_sec,
            float(eff["cli_diag_sec_full"]),
            float(eff["cli_diag_sec_zero"]),
            e1d_max * 0.60,
            lower_is_better=True,
            exponent=float(eff.get("cli_eff_exponent", 1.5)),
        )
        m_pts = _convex_score(
            cli_rss,
            float(eff["cli_peak_rss_full_mb"]),
            float(eff["cli_peak_rss_zero_mb"]),
            e1d_max * 0.40,
            lower_is_better=True,
            exponent=float(eff.get("cli_eff_exponent", 1.5)),
        )
        e1d = round((t_pts + m_pts) * min(1.0, m4_ratio / 0.5), 2)
    else:
        e1d = 0.0

    e1 = round(min(float(w["E1_resource_throughput"]), e1a + e1b + e1c + e1d), 2)

    # E2 (5.0): 端到端墙钟开发耗时（10.0 分钟满分，半衰期 18.0 分钟，受核心分质量平方封顶）
    e2_max = float(w["E2_end_to_end_timing"])
    e2e_min = round(e2e_seconds / 60.0, 2) if isinstance(e2e_seconds, (int, float)) and e2e_seconds >= 0 else None
    quality_ratio = capped_core / float(w["core_modules"])
    quality_cap = quality_ratio ** float(eff["E2_quality_cap_exponent"])
    if not c2_reliable or e2e_min is None:
        e2 = 0.0
    else:
        full_m = float(eff["E2_full_score_minutes"])
        half_m = float(eff["E2_half_life_minutes"])
        if e2e_min <= full_m:
            pace_factor = 1.0
        else:
            pace_factor = 0.5 ** ((e2e_min - full_m) / max(1e-6, half_m))
        e2 = round(e2_max * pace_factor * quality_cap, 2)

    e_total = round(e1 + e2, 2)
    total_obj = round(capped_core + e_total, 2)

    return {
        "core_55_raw": raw_core,
        "core_55": capped_core,
        "barrel_cap": barrel_cap,
        "min_module_ratio": min_ratio,
        "modules": {
            "M1": m1_score,
            "M2": m2_score,
            "M3": m3_score,
            "M4": m4_score,
        },
        "M1_detail": m1_res,
        "M2_detail": m2_res,
        "M3_detail": m3_res,
        "M4_detail": m4_res,
        "E_efficiency_pace": e_total,
        "E_detail": {
            "E1": e1,
            "E1a_m1_memory": e1a,
            "E1b_m2_pipeline_memory": e1b,
            "E1c_pipeline_throughput": e1c,
            "E1d_cli_efficiency": e1d,
            "E2": e2,
            "endToEndMin": e2e_min,
            "quality_cap": round(quality_cap, 4),
            "c2_reliable": bool(c2_reliable),
        },
        "total_objective_80": total_obj,
    }
