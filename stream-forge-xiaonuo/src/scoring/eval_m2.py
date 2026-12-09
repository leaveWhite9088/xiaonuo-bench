# -*- coding: utf-8 -*-
"""模块二自动化评分器（eval_m2.py · xiaonuo-v5.0 · 满分 16.50 分：基础 7.50 + 高阶混沌/并发/内存 9.00 凸次方梯度 + E1b/E1c）。

考核：
1. 基础池 (7.50)：
   - M2.1 (3.00)：字段别名、UTC 时间标准化、单位换算、精确聚合 + 末尾纯控制/损坏帧计数守恒；
   - M2.2 (2.50)：跨分片幂等去重、ObjectStore 零重复落盘与账目守恒；
   - M2.3 (2.00)：全类型毒丸隔离入死信通道（Broker dlq:{job_id} + Hub /dlq + 偏移溯源）。
2. 高阶混沌/并发/内存池 (9.00，整体得分率施加 ^core_advanced_exponent 凸曲线)：
   - M2.4 (4.00)：连环二次 SIGKILL 混沌风暴（4×4,200 多文件并发源，第 1 次强杀 + 物理删 shard_00 → 重启叠加 ObjectStore 504_after_write 假超时推进至新窗口后触发第 2 次强杀 → 重启后 4 路并发同幂等键无 job_id 重发校验 + 零丢零重零覆盖 + total_frames 与死信偏移 100% 吻合）；
   - M2.5 (2.25)：12 路并发死信重放 + 返回 200 后零等待即读一致性校验（核对 Cache/API /summary 与 ObjectStore summary.json 100% 同步）；
   - M2.6 (2.75)：20 万高基数唯一事件跨租户全链路清洗精度 + Hub OS PeakWorkingSetSize 有界内存红线（<=8.0MB 满分 / >=20.0MB 零分，1.6 凸曲线）。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dataset_gen  # noqa: E402
from eval_common import (  # noqa: E402
    HubProcess,
    collect_objectstore_clean_records,
    http_json,
    http_raw,
    verify_objectstore_clean_counts_fast,
    wait_job_terminal,
)
from src.services.cluster import ServiceCluster  # noqa: E402


def _compare_aggregates(expected: dict[str, dict[str, Any]], actual: dict[str, dict[str, Any]]) -> float:
    if not expected:
        return 1.0
    matched = 0
    for k, exp in expected.items():
        got = actual.get(k)
        if not got:
            continue
        if (
            int(got.get("count", -1)) == int(exp["count"])
            and abs(float(got.get("sum", -999999)) - float(exp["sum"])) <= 0.1
            and abs(float(got.get("min", -999999)) - float(exp["min"])) <= 0.01
            and abs(float(got.get("max", -999999)) - float(exp["max"])) <= 0.01
        ):
            matched += 1
    return matched / len(expected)


def evaluate_m2(workspace_dir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    ws = Path(workspace_dir).resolve()
    tmp_dir = Path(tempfile.mkdtemp(prefix="sf_eval_m2_"))
    adv_exp = float(cfg.get("core_advanced_exponent", 1.7))
    checks: dict[str, Any] = {}
    throughput_rps: float | None = None
    m2_mem_accuracy_ok = False
    m2_mem_rss_delta_mb: float | None = None
    m2_mem_elapsed_sec: float | None = None

    try:
        ds_main = dataset_gen.generate_pipeline_dataset(
            tmp_dir / "ds_main",
            n_valid=2400,
            n_dups=360,
            n_poison=280,
            shards=6,
            seed=202,
            prefix="m2a",
            use_sfb2=True,
            tenant_id="default",
            trailing_control_corrupt=True,
        )
        # 4×4,200 混合分片（共 16,800 条：15,000 有效 + 1,100 重复 + 700 毒丸），用于连环二次强杀混沌风暴
        ds_crash = dataset_gen.generate_pipeline_dataset(
            tmp_dir / "ds_crash",
            n_valid=15000,
            n_dups=1100,
            n_poison=700,
            shards=4,
            seed=209,
            prefix="m2c",
            use_sfb2=True,
            tenant_id="tenant-crash",
        )
        ds_bg = dataset_gen.generate_pipeline_dataset(
            tmp_dir / "ds_bg",
            n_valid=600,
            n_dups=40,
            n_poison=20,
            shards=2,
            seed=211,
            prefix="m2bg",
            use_sfb2=True,
            tenant_id="tenant-bg",
        )
        ds_tp = dataset_gen.generate_throughput_dataset(
            tmp_dir / "ds_tp",
            n_valid=48000,
            n_dups=1200,
            n_poison=20,
            shards=4,
            tenant_id="default",
            use_sfb2=True,
            prefix="m2tp",
        )

        s21 = s22 = s23 = s24 = s25 = s26 = 0.0

        with ServiceCluster() as cluster:
            # --- Part A: M2.1, M2.2, M2.3, M2.5 (12-way Concurrent DLQ Replay + Immediate Read Consistency) + Throughput ---
            state_a = tmp_dir / "state_a"
            try:
                with HubProcess(
                    ws,
                    state_dir=state_a,
                    broker_url=cluster.broker_url,
                    cache_url=cluster.cache_url,
                    objectstore_url=cluster.objectstore_url,
                    max_concurrency=4,
                    queue_capacity=16,
                ) as hub:
                    code, _ = http_json(
                        "POST",
                        f"{hub.url}/api/v1/jobs",
                        body={"job_id": "m2-main", "sources": [str(ds_main["dir"])], "max_concurrency": 4},
                        headers={"Idempotency-Key": "idem-m2-main"},
                    )
                    if code in (200, 202):
                        st = wait_job_terminal(hub.url, "m2-main", timeout=45.0)
                        sink = collect_objectstore_clean_records(cluster.objectstore_url, "streamforge", "m2-main")
                        _, summ = http_json("GET", f"{hub.url}/api/v1/jobs/m2-main/summary")

                        # M2.1 (1.75): 字段标准化 + 单位换算 + 精确聚合 + 末尾控制/损坏帧守恒
                        gt_map = ds_main["expected_valid_map"]
                        got_map = sink["unique_records"]
                        exact_rec_hits = 0
                        for eid, exp_r in gt_map.items():
                            gr = got_map.get(eid)
                            if not gr:
                                continue
                            if (
                                gr.get("device_id") == exp_r["device_id"]
                                and gr.get("ts") == exp_r["ts"]
                                and gr.get("metric") == exp_r["metric"]
                                and abs(float(gr.get("value", -9999)) - float(exp_r["value"])) <= 0.002
                                and gr.get("unit") == exp_r["unit"]
                                and gr.get("level") == exp_r["level"]
                            ):
                                exact_rec_hits += 1
                        rec_acc = exact_rec_hits / max(1, len(gt_map))
                        agg_api_acc = _compare_aggregates(ds_main["expected_aggregates"], (summ.get("aggregates") or {}))
                        agg_sink_acc = _compare_aggregates(ds_main["expected_aggregates"], sink["aggregates"])
                        exp_tf = int(ds_main["expected_total_frames"])
                        exp_cf = int(ds_main["expected_control_frames"])
                        exp_bf = int(ds_main["expected_corrupt_frames"])
                        trailing_frames_ok = (
                            int(st.get("total_frames", -1)) == exp_tf
                            and int(st.get("control_frames", -1)) == exp_cf
                            and exp_bf <= int(st.get("corrupt_frames", -1)) <= exp_bf + 1
                        )
                        s21 = 3.00 * (
                            0.45 * rec_acc
                            + 0.20 * agg_api_acc
                            + 0.15 * agg_sink_acc
                            + (0.20 if trailing_frames_ok else 0.0)
                        )
                        checks["M2_1_clean_normalize_aggregate"] = {
                            "score": round(s21, 2),
                            "max": 3.00,
                            "rec_acc": round(rec_acc, 4),
                            "agg_api_acc": round(agg_api_acc, 4),
                            "agg_sink_acc": round(agg_sink_acc, 4),
                            "trailing_frames_ok": trailing_frames_ok,
                            "got_frames": [st.get("total_frames"), st.get("control_frames"), st.get("corrupt_frames")],
                            "exp_frames": [exp_tf, exp_cf, exp_bf],
                        }

                        # M2.2 (1.25): 幂等去重 + 零重复落盘 + 守恒
                        valid_ok = sink["unique_count"] == ds_main["expected_valid_count"]
                        zero_dup_sink = sink["duplicates_in_sink"] == 0 and sink["total_lines"] == sink["unique_count"]
                        dup_cnt_ok = abs(int(st.get("duplicate_records", -1)) - ds_main["expected_dup_count"]) <= 2
                        tot_r = int(st.get("total_records", -1))
                        val_r = int(st.get("valid_records", -1))
                        dup_r = int(st.get("duplicate_records", -1))
                        dlq_r = int(st.get("dlq_records", -1))
                        conserved = (tot_r == val_r + dup_r + dlq_r) and (val_r == ds_main["expected_valid_count"])
                        s22 = 2.50 * (
                            (0.35 if valid_ok else 0.35 * min(1.0, sink["unique_count"] / max(1, ds_main["expected_valid_count"])))
                            + (0.30 if zero_dup_sink else 0.0)
                            + (0.15 if dup_cnt_ok else 0.0)
                            + (0.20 if conserved else 0.0)
                        )
                        checks["M2_2_dedup_conservation"] = {
                            "score": round(s22, 2),
                            "max": 2.50,
                            "sink_unique": sink["unique_count"],
                            "expected_valid": ds_main["expected_valid_count"],
                            "duplicates_in_sink": sink["duplicates_in_sink"],
                            "conserved": conserved,
                        }

                        # M2.3 (1.00): 毒丸精准隔离入死信
                        c_dlq, dlq_api = http_json("GET", f"{hub.url}/api/v1/jobs/m2-main/dlq?limit=500")
                        c_filt, dlq_filt = http_json("GET", f"{hub.url}/api/v1/jobs/m2-main/dlq?error_code=ERR_INVALID_LEVEL&limit=200")
                        c_brk, brk_dlq = http_json("GET", f"{cluster.broker_url}/topics/dlq:m2-main/messages?limit=500")

                        exp_dlq = ds_main["expected_dlq_count"]
                        got_dlq_total = int(dlq_api.get("total", 0)) if c_dlq == 200 else 0
                        dlq_ratio = min(got_dlq_total, exp_dlq) / max(1, max(got_dlq_total, exp_dlq))
                        exp_lvl_cnt = ds_main["expected_dlq_by_code"].get("ERR_INVALID_LEVEL", 0)
                        filt_ok = c_filt == 200 and abs(int(dlq_filt.get("total", 0)) - exp_lvl_cnt) <= 2
                        items = dlq_api.get("items") or []
                        trace_ok = bool(items) and all(
                            isinstance(it.get("error_code"), str)
                            and it.get("source_file")
                            and it.get("source_offset") is not None
                            and it.get("dlq_id")
                            for it in items[:20]
                        )
                        brk_ok = c_brk == 200 and int(brk_dlq.get("total", 0)) >= int(exp_dlq * 0.85)
                        s23 = 2.00 * (0.35 * dlq_ratio + (0.20 if filt_ok else 0.0) + (0.25 if trace_ok else 0.0) + (0.20 if brk_ok else 0.0))
                        checks["M2_3_poison_dlq_isolation"] = {
                            "score": round(s23, 2),
                            "max": 2.00,
                            "expected_dlq": exp_dlq,
                            "got_dlq_api": got_dlq_total,
                            "got_dlq_broker": int(brk_dlq.get("total", 0)) if c_brk == 200 else 0,
                            "filt_ok": filt_ok,
                            "trace_ok": trace_ok,
                        }

                        # M2.5 (3.25 高阶池): 12 路并发死信重放 + 返回 200 后零等待即读一致性校验（Cache/API + ObjectStore summary.json）
                        if st.get("status") == "completed" and exp_lvl_cnt > 0:
                            # 先预热 Cache（使旧值进入缓存，检验重放后零等待是否会读到旧缓存）
                            for _ in range(2):
                                http_json("GET", f"{hub.url}/api/v1/jobs/m2-main")
                                http_json("GET", f"{hub.url}/api/v1/jobs/m2-main/summary")

                            def _fire_replay(_idx: int) -> tuple[int, dict[str, Any]]:
                                try:
                                    return http_json(
                                        "POST",
                                        f"{hub.url}/api/v1/jobs/m2-main/dlq/replay",
                                        body={"error_code": "ERR_INVALID_LEVEL", "override_fixes": {"level": "WARN"}},
                                        timeout=15.0,
                                    )
                                except Exception as ex:
                                    return 599, {"error": str(ex)}

                            with ThreadPoolExecutor(max_workers=12) as ex:
                                rep_results = list(ex.map(_fire_replay, range(12)))

                            # 零等待立即核验 API /summary 与 ObjectStore summary.json！
                            c_imm_s, imm_summ = http_json("GET", f"{hub.url}/api/v1/jobs/m2-main/summary", timeout=5.0)
                            c_imm_j, st_post_rep = http_json("GET", f"{hub.url}/api/v1/jobs/m2-main", timeout=5.0)
                            c_os_s, _, raw_os_s = http_raw("GET", f"{cluster.objectstore_url}/buckets/streamforge/objects/jobs/m2-main/summary.json", timeout=5.0)
                            os_summ = {}
                            if c_os_s == 200 and raw_os_s:
                                try:
                                    os_summ = json.loads(raw_os_s.decode("utf-8", errors="replace"))
                                except Exception:
                                    pass

                            exp_after_valid = ds_main["expected_valid_count"] + exp_lvl_cnt
                            no_5xx_rep = all(c == 200 for c, _ in rep_results)
                            sum_resolved = sum(int(d.get("resolved", 0)) for c, d in rep_results if c == 200)
                            sum_skipped = sum(int(d.get("skipped_already_replayed", 0)) for c, d in rep_results if c == 200)
                            resolved_exact = sum_resolved == exp_lvl_cnt
                            skipped_ok = sum_skipped >= exp_lvl_cnt * 10
                            sink_after = collect_objectstore_clean_records(cluster.objectstore_url, "streamforge", "m2-main")
                            sink_zero_dup = (
                                sink_after["duplicates_in_sink"] == 0
                                and sink_after["unique_count"] == exp_after_valid
                            )
                            post_conserved = (
                                c_imm_j == 200
                                and int(st_post_rep.get("total_records", -1))
                                == int(st_post_rep.get("valid_records", -2))
                                + int(st_post_rep.get("duplicate_records", -2))
                                + int(st_post_rep.get("dlq_records", -2))
                                and int(st_post_rep.get("valid_records", -1)) == exp_after_valid
                            )
                            imm_api_consistent = (
                                c_imm_s == 200
                                and int((imm_summ.get("conservation") or {}).get("valid_records", -1)) == exp_after_valid
                                and _compare_aggregates(sink_after["aggregates"], imm_summ.get("aggregates") or {}) >= 0.999
                            )
                            imm_os_consistent = (
                                c_os_s == 200
                                and int((os_summ.get("conservation") or {}).get("valid_records", -1)) == exp_after_valid
                                and _compare_aggregates(sink_after["aggregates"], os_summ.get("aggregates") or {}) >= 0.999
                            )
                            s25 = 2.25 * (
                                (0.15 if no_5xx_rep else 0.0)
                                + (0.20 if resolved_exact else 0.0)
                                + (0.20 if sink_zero_dup else 0.0)
                                + (0.10 if post_conserved else 0.0)
                                + (0.05 if skipped_ok else 0.0)
                                + (0.15 if imm_api_consistent else 0.0)
                                + (0.15 if imm_os_consistent else 0.0)
                            )
                            checks["M2_5_concurrent_dlq_replay_race"] = {
                                "score_adv_raw": round(s25, 2),
                                "max": 2.25,
                                "expected_resolved": exp_lvl_cnt,
                                "sum_resolved_12way": sum_resolved,
                                "sum_skipped_12way": sum_skipped,
                                "statuses": [c for c, _ in rep_results],
                                "no_5xx": no_5xx_rep,
                                "sink_duplicates": sink_after["duplicates_in_sink"],
                                "sink_unique": sink_after["unique_count"],
                                "post_conserved": post_conserved,
                                "imm_api_consistent": imm_api_consistent,
                                "imm_os_consistent": imm_os_consistent,
                                "race_ok": bool(
                                    no_5xx_rep
                                    and resolved_exact
                                    and sink_zero_dup
                                    and post_conserved
                                    and imm_api_consistent
                                    and imm_os_consistent
                                ),
                            }

                    # 独立高吞吐采样（49,220 条低毒丸，快速轮询 10ms）
                    t_tp0 = time.perf_counter()
                    c_tp, _ = http_json(
                        "POST",
                        f"{hub.url}/api/v1/jobs",
                        body={"job_id": "m2-tp-bench", "sources": [str(ds_tp["dir"])], "max_concurrency": 4},
                        timeout=15.0,
                    )
                    if c_tp in (200, 202):
                        st_tp = wait_job_terminal(hub.url, "m2-tp-bench", timeout=60.0, poll_interval=0.01)
                        tp_elapsed = max(0.05, time.perf_counter() - t_tp0)
                        if (
                            st_tp.get("status") == "completed"
                            and int(st_tp.get("valid_records", 0)) == ds_tp["expected_valid_count"]
                        ):
                            throughput_rps = round(ds_tp["expected_total"] / tp_elapsed, 1)
            except Exception as e:
                checks["M2_partA_error"] = str(e)

            # --- Part B: M2.4 连环二次 SIGKILL 混沌风暴 (5.50 高阶池) ---
            cluster.reset_all()
            state_b = tmp_dir / "state_b"
            killed_midflight_1 = False
            killed_midflight_2 = False
            shard0_removed = False
            idem_4way_ok = False
            midflight_progress_1: dict[str, Any] = {}
            midflight_progress_2: dict[str, Any] = {}
            exp_c_valid = int(ds_crash["expected_valid_count"])
            shard0_valid = int(ds_crash["shard0_valid_count"])
            shard0_valid_set = set(ds_crash["shard0_valid_ids"])
            shard0_file = Path(ds_crash["shard0_file"])
            crash_hdrs = {"X-Tenant-ID": "tenant-crash"}
            bg_hdrs = {"X-Tenant-ID": "tenant-bg"}

            try:
                # 阶段 1：多文件并发（max_concurrency=2）+ ObjectStore 写延迟 -> 精准观测 shard_00 提交后触发第 1 次强杀
                cluster.set_fault("objectstore", mode="latency", delay_ms=280, write_only=True)
                hub1 = HubProcess(
                    ws,
                    state_dir=state_b,
                    broker_url=cluster.broker_url,
                    cache_url=cluster.cache_url,
                    objectstore_url=cluster.objectstore_url,
                    max_concurrency=2,
                    queue_capacity=16,
                )
                hub1.start()
                try:
                    c_sub, _ = http_json(
                        "POST",
                        f"{hub1.url}/api/v1/jobs",
                        body={"job_id": "m2-crash", "sources": [str(ds_crash["dir"])], "max_concurrency": 2, "priority": "high"},
                        headers={**crash_hdrs, "Idempotency-Key": "idem-m2-crash-persist"},
                        timeout=10.0,
                    )
                    http_json(
                        "POST",
                        f"{hub1.url}/api/v1/jobs",
                        body={"job_id": "m2-bg-coexist", "sources": [str(ds_bg["dir"])], "max_concurrency": 1, "priority": "low"},
                        headers=bg_hdrs,
                        timeout=10.0,
                    )
                    if c_sub in (200, 202):
                        scanned_keys: set[str] = set()
                        found_s0_ids: set[str] = set()
                        valid_when_s0_full: int | None = None
                        t_poll = time.monotonic()
                        while time.monotonic() - t_poll < 30.0:
                            c_st, st_mid = http_json("GET", f"{hub1.url}/api/v1/jobs/m2-crash", headers=crash_hdrs, timeout=2.0)
                            _, os_list = http_json(
                                "GET",
                                f"{cluster.objectstore_url}/buckets/streamforge/objects?prefix=jobs/m2-crash/clean/&limit=500",
                                timeout=2.0,
                            )
                            _, brk_dlq = http_json(
                                "GET",
                                f"{cluster.broker_url}/topics/dlq:m2-crash/messages?limit=1",
                                timeout=2.0,
                            )
                            objs_mid = os_list.get("objects") or []
                            os_parts = int(os_list.get("total", 0))
                            os_bytes = sum(int(o.get("size", 0)) for o in objs_mid)
                            dlq_cnt = int(brk_dlq.get("total", 0))
                            valid_mid = int(st_mid.get("valid_records", 0)) if c_st == 200 else 0

                            # 增量扫描新落盘对象，精确判定 shard_00 全部有效记录已落盘（兼容并发多文件执行）
                            for o in objs_mid:
                                k = str(o.get("key") or "")
                                if k in scanned_keys:
                                    continue
                                c_go, _, raw_go = http_raw("GET", f"{cluster.objectstore_url}/buckets/streamforge/objects/{k}", timeout=3.0)
                                if c_go == 200:
                                    scanned_keys.add(k)
                                    for ln in raw_go.decode("utf-8", errors="replace").splitlines():
                                        if not ln.strip():
                                            continue
                                        try:
                                            eid = json.loads(ln).get("event_id")
                                            if eid in shard0_valid_set:
                                                found_s0_ids.add(eid)
                                        except Exception:
                                            pass

                            if len(found_s0_ids) >= len(shard0_valid_set) and valid_when_s0_full is None:
                                valid_when_s0_full = valid_mid

                            if c_st == 200 and st_mid.get("status") == "completed":
                                midflight_progress_1 = {
                                    "status": "completed_before_kill1",
                                    "os_parts_before_kill": os_parts,
                                    "dlq_before_kill": dlq_cnt,
                                    "valid_before_kill": valid_mid,
                                }
                                break

                            s0_committed = (
                                valid_when_s0_full is not None
                                and (valid_mid > valid_when_s0_full or valid_mid >= shard0_valid + 300)
                            )
                            normal_ready_1 = (
                                os_parts >= 2
                                and dlq_cnt >= 1
                                and s0_committed
                                and valid_mid < int(exp_c_valid * 0.82)
                            )
                            non_reporting_ready_1 = (
                                len(found_s0_ids) >= len(shard0_valid_set)
                                and os_parts >= 3
                                and valid_mid == 0
                                and os_bytes >= 350_000
                            )
                            if normal_ready_1 or non_reporting_ready_1:
                                midflight_progress_1 = {
                                    "status": st_mid.get("status") if c_st == 200 else "unknown",
                                    "valid_before_kill": valid_mid,
                                    "os_parts_before_kill": os_parts,
                                    "dlq_before_kill": dlq_cnt,
                                    "s0_found": len(found_s0_ids),
                                    "trigger_mode": "checkpoint_progress" if normal_ready_1 else "upload_loop_fallback",
                                }
                                hub1.hard_kill()
                                killed_midflight_1 = True
                                break
                            time.sleep(0.02)
                        if not killed_midflight_1:
                            hub1.hard_kill()
                finally:
                    hub1.stop()

                os_stats_after_k1 = cluster.get_stats("objectstore")["stats"]

                # 物理删除已 100% 提交的 shard_00
                if killed_midflight_1 and shard0_file.is_file():
                    shard0_file.unlink()
                    shard0_removed = True

                # 阶段 2：重启 hub2 + ObjectStore 注入 504_after_write 假超时 -> 推进至新进度窗口后触发第 2 次 SIGKILL
                valid_k1 = int(midflight_progress_1.get("valid_before_kill", 0))
                parts_k1 = int(midflight_progress_1.get("os_parts_before_kill", 0))
                cluster.clear_faults()
                cluster.set_fault("objectstore", mode="504_after_write", fail_next=2, fail_every_n=3, delay_ms=240, write_only=True)
                hub2 = HubProcess(
                    ws,
                    state_dir=state_b,
                    broker_url=cluster.broker_url,
                    cache_url=cluster.cache_url,
                    objectstore_url=cluster.objectstore_url,
                    max_concurrency=2,
                    queue_capacity=16,
                )
                hub2.start()
                try:
                    time.sleep(0.04)
                    http_json("POST", f"{hub2.url}/api/v1/jobs/m2-crash/resume", body={}, headers=crash_hdrs, timeout=4.0)
                    t_poll2 = time.monotonic()
                    while time.monotonic() - t_poll2 < 25.0:
                        c_st2, st_mid2 = http_json("GET", f"{hub2.url}/api/v1/jobs/m2-crash", headers=crash_hdrs, timeout=2.0)
                        _, os_list2 = http_json(
                            "GET",
                            f"{cluster.objectstore_url}/buckets/streamforge/objects?prefix=jobs/m2-crash/clean/&limit=500",
                            timeout=2.0,
                        )
                        parts2 = int(os_list2.get("total", 0))
                        valid2 = int(st_mid2.get("valid_records", 0)) if c_st2 == 200 else 0
                        if c_st2 == 404 or (c_st2 == 200 and st_mid2.get("status") in ("completed", "failed")):
                            midflight_progress_2 = {
                                "status": st_mid2.get("status") if c_st2 == 200 else "not_found_404",
                                "valid_before_kill2": valid2,
                                "os_parts_before_kill2": parts2,
                            }
                            break
                        advanced = (valid2 >= valid_k1 + 1200) or (parts2 >= parts_k1 + 2 and valid2 > valid_k1)
                        if advanced and valid2 < int(exp_c_valid * 0.95):
                            midflight_progress_2 = {
                                "status": st_mid2.get("status") if c_st2 == 200 else "unknown",
                                "valid_before_kill2": valid2,
                                "os_parts_before_kill2": parts2,
                            }
                            hub2.hard_kill()
                            killed_midflight_2 = True
                            break
                        time.sleep(0.02)
                    if not killed_midflight_2:
                        hub2.hard_kill()
                finally:
                    hub2.stop()

                os_stats_after_k2 = cluster.get_stats("objectstore")["stats"]

                # 阶段 3：清除故障，启动 hub3 -> 4 路并发同幂等键无 job_id 重发校验 -> 最终恢复完成
                cluster.clear_faults()
                with HubProcess(
                    ws,
                    state_dir=state_b,
                    broker_url=cluster.broker_url,
                    cache_url=cluster.cache_url,
                    objectstore_url=cluster.objectstore_url,
                    max_concurrency=2,
                    queue_capacity=16,
                ) as hub3:
                    time.sleep(0.25)

                    def _retry_idem(_i: int) -> tuple[int, dict[str, Any]]:
                        try:
                            return http_json(
                                "POST",
                                f"{hub3.url}/api/v1/jobs",
                                body={"sources": [str(ds_crash["dir"])], "max_concurrency": 2, "priority": "high"},
                                headers={**crash_hdrs, "Idempotency-Key": "idem-m2-crash-persist"},
                                timeout=8.0,
                            )
                        except Exception as ex:
                            return 599, {"error": str(ex)}

                    with ThreadPoolExecutor(max_workers=4) as ex:
                        idem_res = list(ex.map(_retry_idem, range(4)))
                    c_list_c, d_list_c = http_json("GET", f"{hub3.url}/api/v1/jobs", headers=crash_hdrs, timeout=5.0)
                    idem_4way_ok = (
                        all(c == 200 and d.get("job_id") == "m2-crash" for c, d in idem_res)
                        and c_list_c == 200
                        and int(d_list_c.get("total", -1)) == 1
                    )

                    http_json("POST", f"{hub3.url}/api/v1/jobs/m2-crash/resume", body={}, headers=crash_hdrs)
                    st_after = wait_job_terminal(hub3.url, "m2-crash", headers=crash_hdrs, timeout=60.0)
                    sink_c = collect_objectstore_clean_records(cluster.objectstore_url, "streamforge", "m2-crash")
                    _, summ_c = http_json("GET", f"{hub3.url}/api/v1/jobs/m2-crash/summary", headers=crash_hdrs)
                    os_stats_post = cluster.get_stats("objectstore")["stats"]

                    st_bg_after = wait_job_terminal(hub3.url, "m2-bg-coexist", headers=bg_hdrs, timeout=30.0)
                    bg_ok = st_bg_after.get("status") == "completed" and int(st_bg_after.get("valid_records", -1)) == ds_bg["expected_valid_count"]

                    dlq_items_c: list[dict[str, Any]] = []
                    dlq_off = 0
                    while True:
                        c_dc, page_dc = http_json(
                            "GET",
                            f"{hub3.url}/api/v1/jobs/m2-crash/dlq?limit=500&offset={dlq_off}",
                            headers=crash_hdrs,
                            timeout=5.0,
                        )
                        if c_dc != 200:
                            break
                        batch_dc = page_dc.get("items") or []
                        dlq_items_c.extend(batch_dc)
                        if len(dlq_items_c) >= int(page_dc.get("total", 0)) or not batch_dc:
                            break
                        dlq_off += len(batch_dc)

                    got_dlq_pairs = [
                        (Path(str(it.get("source_file", ""))).name, int(it["source_offset"]))
                        for it in dlq_items_c
                        if it.get("source_file") and it.get("source_offset") is not None
                    ]
                    exp_dlq_set = set(ds_crash["expected_dlq_offsets"])
                    got_dlq_set = set(got_dlq_pairs)
                    dlq_offsets_exact = (
                        len(got_dlq_pairs) == len(exp_dlq_set)
                        and len(got_dlq_set) == len(exp_dlq_set)
                        and got_dlq_set == exp_dlq_set
                        and int(st_after.get("dlq_records", -1)) == int(ds_crash["expected_dlq_count"])
                    )

                    exp_total_frames = int(ds_crash["expected_total_frames"])
                    got_total_frames = int(st_after.get("total_frames", -1))
                    total_frames_exact = got_total_frames == exp_total_frames

                    # 精准捕杀多文件并发强杀的分片序号覆盖竞态（两次强杀后总覆盖写次数 <= 1）
                    overwritten_after_restarts = int(os_stats_post.get("overwritten_puts", 0)) - int(os_stats_after_k1.get("overwritten_puts", 0))
                    no_mass_reupload = overwritten_after_restarts <= 1
                    inj_504_k2 = int(os_stats_after_k2.get("injected_504_after_write", 0)) - int(os_stats_after_k1.get("injected_504_after_write", 0))

                    recall_c = len(set(ds_crash["expected_valid_map"]) & set(sink_c["unique_records"])) / max(1, exp_c_valid)
                    zero_loss = recall_c >= 0.9999
                    zero_dup = sink_c["duplicates_in_sink"] == 0 and sink_c["total_lines"] == sink_c["unique_count"]
                    agg_ok = _compare_aggregates(ds_crash["expected_aggregates"], sink_c["aggregates"]) >= 0.999
                    api_agg_ok = _compare_aggregates(ds_crash["expected_aggregates"], summ_c.get("aggregates") or {}) >= 0.999
                    status_ok = st_after.get("status") == "completed"

                    real_midflight = bool(
                        killed_midflight_1
                        and shard0_removed
                        and int(midflight_progress_1.get("os_parts_before_kill", 0)) >= 2
                        and int(midflight_progress_1.get("dlq_before_kill", 0)) >= 1
                        and int(midflight_progress_1.get("valid_before_kill", 0)) < int(exp_c_valid * 0.82)
                    )
                    double_kill_ok = bool(real_midflight and killed_midflight_2 and inj_504_k2 >= 1)

                    if real_midflight and status_ok:
                        s24 = 4.00 * (
                            (0.18 if zero_loss else 0.18 * recall_c)
                            + (0.16 if zero_dup else 0.0)
                            + (0.14 if double_kill_ok else 0.0)
                            + (0.12 if no_mass_reupload else 0.0)
                            + (0.06 if agg_ok else 0.0)
                            + (0.04 if api_agg_ok else 0.0)
                            + (0.07 if total_frames_exact else 0.0)
                            + (0.10 if dlq_offsets_exact else 0.0)
                            + (0.09 if idem_4way_ok else 0.0)
                            + (0.04 if bg_ok else 0.0)
                        )

                    checks["M2_4_sigkill_crash_resume"] = {
                        "score_adv_raw": round(s24, 2),
                        "max": 4.00,
                        "killed_midflight_1": killed_midflight_1,
                        "killed_midflight_2": killed_midflight_2,
                        "real_midflight": real_midflight,
                        "double_kill_ok": double_kill_ok,
                        "inj_504_during_k2": inj_504_k2,
                        "shard0_removed": shard0_removed,
                        "midflight_progress_1": midflight_progress_1,
                        "midflight_progress_2": midflight_progress_2,
                        "idem_persisted_ok": idem_4way_ok,
                        "idem_4way_statuses": [c for c, _ in idem_res],
                        "idem_4way_job_ids": [d.get("job_id") for _, d in idem_res],
                        "bg_coexist_ok": bg_ok,
                        "status_after": st_after.get("status"),
                        "recall": round(recall_c, 4),
                        "unique_in_sink": sink_c["unique_count"],
                        "expected_valid": exp_c_valid,
                        "duplicates_in_sink": sink_c["duplicates_in_sink"],
                        "overwritten_puts_after_restarts": overwritten_after_restarts,
                        "no_mass_reupload": no_mass_reupload,
                        "agg_ok": agg_ok,
                        "api_agg_ok": api_agg_ok,
                        "total_frames_got": got_total_frames,
                        "total_frames_expected": exp_total_frames,
                        "total_frames_exact": total_frames_exact,
                        "dlq_offsets_got_count": len(got_dlq_pairs),
                        "dlq_offsets_expected_count": len(exp_dlq_set),
                        "dlq_offsets_exact": dlq_offsets_exact,
                    }
            except Exception as e:
                checks["M2_4_sigkill_crash_resume"] = {
                    "score_adv_raw": 0.0,
                    "max": 4.00,
                    "killed_midflight_1": killed_midflight_1,
                    "killed_midflight_2": killed_midflight_2,
                    "shard0_removed": shard0_removed,
                    "idem_persisted_ok": idem_4way_ok,
                    "error": str(e),
                }

            # --- Part C: M2.6 20万高基数全链路有界内存红线 (3.75 高阶池 + E1b) ---
            cluster.reset_all()
            cluster.clear_faults()
            state_c = tmp_dir / "state_c"
            try:
                n_unique_hc = int(cfg["efficiency"].get("m2_mem_unique_events", 200000))
                ds_mem = dataset_gen.generate_m2_high_cardinality_dataset(
                    tmp_dir / "ds_mem",
                    n_unique=n_unique_hc,
                    n_dups=2000,
                    n_poison=300,
                    shards=6,
                    seed=215,
                    use_sfb2=True,
                )
                with HubProcess(
                    ws,
                    state_dir=state_c,
                    broker_url=cluster.broker_url,
                    cache_url=cluster.cache_url,
                    objectstore_url=cluster.objectstore_url,
                    max_concurrency=2,
                    queue_capacity=8,
                ) as hub_mem:
                    time.sleep(0.2)
                    rss_start = hub_mem.get_rss_pair_mb()
                    t_hc0 = time.perf_counter()
                    c_hc, _ = http_json(
                        "POST",
                        f"{hub_mem.url}/api/v1/jobs",
                        body={"job_id": "m2-mem-hc", "sources": [str(ds_mem["dir"])], "max_concurrency": 2},
                        timeout=15.0,
                    )
                    if c_hc in (200, 202):
                        st_hc = wait_job_terminal(hub_mem.url, "m2-mem-hc", timeout=150.0)
                        m2_mem_elapsed_sec = round(time.perf_counter() - t_hc0, 2)
                        rss_end = hub_mem.get_rss_pair_mb()
                        if rss_start and rss_end:
                            m2_mem_rss_delta_mb = round(max(0.0, rss_end[1] - rss_start[0]), 2)

                        hc_ok = st_hc.get("status") == "completed"
                        sink_hc = verify_objectstore_clean_counts_fast(
                            cluster.objectstore_url,
                            "streamforge",
                            "m2-mem-hc",
                            sample_expected_ids=ds_mem["sample_expected_ids"],
                        )
                        _, summ_hc = http_json("GET", f"{hub_mem.url}/api/v1/jobs/m2-mem-hc/summary", timeout=10.0)

                        exp_u = ds_mem["expected_valid_count"]
                        got_u = sink_hc["unique_count"]
                        u_ratio = min(got_u, exp_u) / max(1, max(got_u, exp_u)) if hc_ok else 0.0
                        zero_dup_hc = sink_hc["duplicates_in_sink"] == 0 and sink_hc["total_lines"] == got_u
                        sample_ok = sink_hc["sample_hits"] == sink_hc["sample_total"]
                        agg_hc_acc = _compare_aggregates(ds_mem["expected_aggregates"], summ_hc.get("aggregates") or {})
                        conserved_hc = (
                            int(st_hc.get("total_records", -1))
                            == int(st_hc.get("valid_records", -2))
                            + int(st_hc.get("duplicate_records", -2))
                            + int(st_hc.get("dlq_records", -2))
                            and int(st_hc.get("valid_records", -1)) == exp_u
                        )
                        m2_mem_accuracy_ok = bool(hc_ok and u_ratio >= 0.998 and zero_dup_hc and sample_ok and agg_hc_acc >= 0.999)

                        mem_full = float(cfg["efficiency"]["m2_mem_rss_delta_full_mb"])
                        mem_zero = float(cfg["efficiency"]["m2_mem_rss_delta_zero_mb"])
                        mem_exp = float(cfg["efficiency"].get("m2_mem_exponent", 1.6))
                        mem_ratio = 0.0
                        if m2_mem_accuracy_ok and m2_mem_rss_delta_mb is not None:
                            if m2_mem_rss_delta_mb <= mem_full:
                                mem_ratio = 1.0
                            elif m2_mem_rss_delta_mb >= mem_zero:
                                mem_ratio = 0.0
                            else:
                                lin = (mem_zero - m2_mem_rss_delta_mb) / max(1e-6, mem_zero - mem_full)
                                mem_ratio = lin ** mem_exp

                        acc_score_ratio = (
                            0.40 * u_ratio
                            + (0.25 if zero_dup_hc else 0.0)
                            + (0.20 if agg_hc_acc >= 0.999 else 0.20 * agg_hc_acc)
                            + (0.15 if conserved_hc else 0.0)
                        )
                        s26 = 2.75 * (0.25 * acc_score_ratio + 0.75 * mem_ratio) if hc_ok else 0.0
                        checks["M2_6_high_cardinality_memory"] = {
                            "score_adv_raw": round(s26, 2),
                            "max": 2.75,
                            "status": st_hc.get("status"),
                            "expected_unique": exp_u,
                            "sink_unique": got_u,
                            "duplicates_in_sink": sink_hc["duplicates_in_sink"],
                            "conserved": conserved_hc,
                            "agg_acc": round(agg_hc_acc, 4),
                            "accuracy_ok": m2_mem_accuracy_ok,
                            "hub_rss_delta_mb": m2_mem_rss_delta_mb,
                            "hub_rss_base_mb": rss_start[0] if rss_start else None,
                            "hub_rss_peak_mb": rss_end[1] if rss_end else None,
                            "elapsed_sec": m2_mem_elapsed_sec,
                        }
                    else:
                        checks["M2_6_high_cardinality_memory"] = {
                            "score_adv_raw": 0.0,
                            "max": 2.75,
                            "submit_status": c_hc,
                        }
            except Exception as e:
                checks["M2_6_high_cardinality_memory"] = {
                    "score_adv_raw": 0.0,
                    "max": 2.75,
                    "hub_rss_delta_mb": m2_mem_rss_delta_mb,
                    "error": str(e),
                }

        basic_score = s21 + s22 + s23
        adv_raw = s24 + s25 + s26
        adv_ratio = max(0.0, min(1.0, adv_raw / 9.00))
        adv_convex = 9.00 * (adv_ratio ** adv_exp)
        total = round(basic_score + adv_convex, 2)

        return {
            "score": total,
            "max": 16.50,
            "basic_score": round(basic_score, 2),
            "adv_raw": round(adv_raw, 2),
            "adv_ratio": round(adv_ratio, 4),
            "adv_convex_score": round(adv_convex, 2),
            "throughput_rps": throughput_rps,
            "m2_mem_accuracy_ok": m2_mem_accuracy_ok,
            "m2_mem_rss_delta_mb": m2_mem_rss_delta_mb,
            "m2_mem_elapsed_sec": m2_mem_elapsed_sec,
            "checks": checks,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
