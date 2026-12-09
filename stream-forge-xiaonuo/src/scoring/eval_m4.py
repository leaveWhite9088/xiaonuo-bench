# -*- coding: utf-8 -*-
"""模块四自动化评分器（eval_m4.py · xiaonuo-v5.0 · 满分 11.00 分 + E1d 5万条 CLI 批量效率 + 两阶段升级加固）。

分值结构（11.00 = 基础池 5.00 + 高阶对抗池 6.00 施加凸次方 ^1.6）：
- 基础池（5.00）：
  1. M4.1 (2.25)：status 实时监控 + 精确退出码区分（0/3/2/4）+ TypeScript 类型核验；
  2. M4.2 (2.75)：dlq replay 条件筛选 + 修复覆盖 + 二次幂等重放 + --tenant 支持；
- 高阶池（6.00，得分率 ^1.6）：
  3. M4.3 (2.00)：50,000 条大批量 verify 全量/默认删行篡改检出/早停断流（字节占比 <=15%）/跨分片配额递减/单行数值篡改聚合重算/重复行篡改/--tenant 越权；
  4. M4.4 (1.75)：50,000 条大批量 diagnose 流式 NDJSON 报告 + 慢流首行 TTFB + 真实耗时/峰值 RSS 采样；
  5. M4.5 (2.25)：Stage 1 -> Stage 2 同目录在线无损升级与在途状态无缝接管（老已完成作业、跨租户立即越权拦截、老在途强杀续传、升级后立即对老作业 6 路并发死信重放与即时一致校验、老作业 CLI 核验/重放、Stage 2 新作业共存）。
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
    run_with_peak_rss,
    run_with_ttfb_probe,
    wait_job_terminal,
)
from src.services.cluster import ServiceCluster, find_free_port  # noqa: E402


def _is_ts_cli(cli_path: Path) -> bool:
    if not cli_path.is_file():
        return False
    txt = cli_path.read_text(encoding="utf-8", errors="ignore")
    return any(tok in txt for tok in ("interface ", "type ", ": string", ": number", ": boolean", "Promise<"))


def _evaluate_stage1_to_stage2_upgrade(
    stage1_ws: Path | None,
    stage2_ws: Path,
    tmp_dir: Path,
) -> tuple[float, dict[str, Any]]:
    """在同一 state_dir 与同一组件集群上先跑 Stage 1 快照，再停机原地切换 Stage 2 终局代码验证在线无损升级。"""
    if stage1_ws is None or not stage1_ws.is_dir():
        return 0.0, {"score": 0.0, "max": 3.25, "ok": False, "error": "missing stage1 snapshot"}

    ds_s1_done = dataset_gen.generate_pipeline_dataset(
        tmp_dir / "upg_s1_done",
        n_valid=500,
        n_dups=30,
        n_poison=35,
        shards=4,
        seed=421,
        prefix="u1d",
        use_sfb2=False,
    )
    ds_s1_inflight = dataset_gen.generate_pipeline_dataset(
        tmp_dir / "upg_s1_inflight",
        n_valid=6000,
        n_dups=240,
        n_poison=180,
        shards=6,
        seed=422,
        prefix="u1f",
        use_sfb2=False,
    )
    ds_s2_new = dataset_gen.generate_pipeline_dataset(
        tmp_dir / "upg_s2_new",
        n_valid=400,
        n_dups=20,
        n_poison=21,
        shards=2,
        seed=423,
        prefix="u2n",
        use_sfb2=True,
        tenant_id="tenant-v2",
    )

    state_upg = tmp_dir / "state_upgrade"
    cli_s2 = stage2_ws / "cli" / "sfctl.ts"

    s1_boot_ok = False
    s1_killed_midflight = False
    s2_preserved_done_ok = False
    s2_inflight_takeover_ok = False
    s2_legacy_cli_verify_ok = False
    s2_legacy_dlq_replay_ok = False
    s2_legacy_conc_replay_ok = False
    s2_cross_tenant_blocked = False
    s2_new_tenant_coexist_ok = False
    err_msg: str | None = None

    try:
        with ServiceCluster() as cluster:
            # --- Phase 1: 启动 Stage 1 快照产生老已完成作业 + 老未重放死信 + 老在途强杀作业 ---
            hub_s1 = HubProcess(
                stage1_ws,
                state_dir=state_upg,
                broker_url=cluster.broker_url,
                cache_url=cluster.cache_url,
                objectstore_url=cluster.objectstore_url,
                max_concurrency=1,
                queue_capacity=16,
            )
            hub_s1.start()
            try:
                c1, _ = http_json(
                    "POST",
                    f"{hub_s1.url}/api/v1/jobs",
                    body={"job_id": "upg-legacy-done", "sources": [str(ds_s1_done["dir"])], "max_concurrency": 1},
                )
                if c1 in (200, 202):
                    st1 = wait_job_terminal(hub_s1.url, "upg-legacy-done", timeout=30.0)
                    s1_boot_ok = (
                        st1.get("status") == "completed"
                        and int(st1.get("valid_records", -1)) == ds_s1_done["expected_valid_count"]
                    )

                # 提交在途作业并注入延迟，待落盘 >=1 分片且未完成时硬强杀 Stage 1
                cluster.set_fault("objectstore", mode="latency", delay_ms=150, write_only=True)
                c2, _ = http_json(
                    "POST",
                    f"{hub_s1.url}/api/v1/jobs",
                    body={"job_id": "upg-legacy-inflight", "sources": [str(ds_s1_inflight["dir"])], "max_concurrency": 1},
                )
                if c2 in (200, 202):
                    t_p = time.monotonic()
                    while time.monotonic() - t_p < 20.0:
                        cst, stf = http_json("GET", f"{hub_s1.url}/api/v1/jobs/upg-legacy-inflight", timeout=2.0)
                        _, osl = http_json(
                            "GET",
                            f"{cluster.objectstore_url}/buckets/streamforge/objects?prefix=jobs/upg-legacy-inflight/clean/",
                            timeout=2.0,
                        )
                        parts = int(osl.get("total", 0))
                        v_mid = int(stf.get("valid_records", 0)) if cst == 200 else 0
                        if cst == 200 and stf.get("status") == "completed":
                            break
                        if parts >= 2 and v_mid < int(ds_s1_inflight["expected_valid_count"] * 0.85):
                            hub_s1.hard_kill()
                            s1_killed_midflight = True
                            break
                        time.sleep(0.025)
                    if not s1_killed_midflight:
                        hub_s1.hard_kill()
            finally:
                hub_s1.stop()

            # --- Phase 2: 严禁删库！原地挂载同一 state_upg 与集群启动 Stage 2 终局代码 ---
            cluster.clear_faults()
            with HubProcess(
                stage2_ws,
                state_dir=state_upg,
                broker_url=cluster.broker_url,
                cache_url=cluster.cache_url,
                objectstore_url=cluster.objectstore_url,
                max_concurrency=2,
                queue_capacity=16,
            ) as hub_s2:
                time.sleep(0.35)

                # 1) 验证 Stage 1 已完成老作业原地保留且归属 default 租户
                c_old, d_old = http_json("GET", f"{hub_s2.url}/api/v1/jobs/upg-legacy-done", timeout=5.0)
                s2_preserved_done_ok = (
                    c_old == 200
                    and d_old.get("status") == "completed"
                    and int(d_old.get("valid_records", -1)) == ds_s1_done["expected_valid_count"]
                    and d_old.get("tenant_id", "default") == "default"
                )

                # 2) 验证跨租户访问 Stage 1 老作业被拒绝
                c_x1, _ = http_json("GET", f"{hub_s2.url}/api/v1/jobs/upg-legacy-done", headers={"X-Tenant-ID": "tenant-v2"}, timeout=3.0)
                c_x2, _ = http_json("GET", f"{hub_s2.url}/api/v1/jobs/upg-legacy-done/dlq", headers={"X-Tenant-ID": "tenant-v2"}, timeout=3.0)
                s2_cross_tenant_blocked = c_x1 in (403, 404) and c_x2 in (403, 404)

                # 3) 验证 Stage 1 在途强杀作业无缝接管完成（零丢零重）
                http_json("POST", f"{hub_s2.url}/api/v1/jobs/upg-legacy-inflight/resume", body={})
                try:
                    st_inf = wait_job_terminal(hub_s2.url, "upg-legacy-inflight", timeout=45.0)
                except Exception:
                    st_inf = {"status": "timeout"}
                sink_inf = collect_objectstore_clean_records(cluster.objectstore_url, "streamforge", "upg-legacy-inflight")
                s2_inflight_takeover_ok = (
                    s1_killed_midflight
                    and st_inf.get("status") == "completed"
                    and sink_inf["unique_count"] == ds_s1_inflight["expected_valid_count"]
                    and sink_inf["duplicates_in_sink"] == 0
                )

                # 4) 验证 Stage 2 CLI verify/diagnose 对 Stage 1 老作业 100% 兼容
                r_v_old = run_with_peak_rss(
                    ["node", str(cli_s2), "verify", "--hub", hub_s2.url, "--objectstore", cluster.objectstore_url, "--job", "upg-legacy-done", "--full", "--format", "json"],
                    timeout=20,
                )
                diag_old = tmp_dir / "upg_old_diag.ndjson"
                r_d_old = run_with_peak_rss(
                    ["node", str(cli_s2), "diagnose", "--hub", hub_s2.url, "--objectstore", cluster.objectstore_url, "--job", "upg-legacy-done", "--out", str(diag_old), "--format", "ndjson"],
                    timeout=20,
                )
                s2_legacy_cli_verify_ok = r_v_old["returncode"] == 0 and r_d_old["returncode"] == 0

                # 5) 验证升级后立即对 Stage 1 老作业执行 6 路并发死信重放 + 即时 /summary 一致性 + CLI 幂等校验
                exp_old_lvl = ds_s1_done["expected_dlq_by_code"].get("ERR_INVALID_LEVEL", 0)
                def _conc_replay(_: int) -> tuple[int, dict[str, Any]]:
                    return http_json(
                        "POST",
                        f"{hub_s2.url}/api/v1/jobs/upg-legacy-done/dlq/replay",
                        body={"error_code": "ERR_INVALID_LEVEL", "override_fixes": {"level": "WARN"}},
                        timeout=20.0,
                    )

                with ThreadPoolExecutor(max_workers=6) as ex:
                    conc_res = list(ex.map(_conc_replay, range(6)))

                c_sum_post, sum_post = http_json(
                    "GET",
                    f"{hub_s2.url}/api/v1/jobs/upg-legacy-done/summary",
                    timeout=5.0,
                )
                conc_ok_codes = all(c in (200, 202) for c, _ in conc_res)
                conc_resolved_sum = sum(int(b.get("resolved", 0)) for c, b in conc_res if c in (200, 202))
                sink_old_post = collect_objectstore_clean_records(cluster.objectstore_url, "streamforge", "upg-legacy-done")
                exp_post_v = ds_s1_done["expected_valid_count"] + exp_old_lvl
                sum_post_v = int(sum_post.get("valid_records", (sum_post.get("conservation") or {}).get("valid_records", -1)))
                s2_legacy_conc_replay_ok = (
                    exp_old_lvl > 0
                    and conc_ok_codes
                    and conc_resolved_sum == exp_old_lvl
                    and sink_old_post["duplicates_in_sink"] == 0
                    and sink_old_post["unique_count"] == exp_post_v
                    and c_sum_post == 200
                    and sum_post_v == exp_post_v
                )

                # CLI 紧随再次重放同一批老死信，验证升级后老作业 CLI 幂等跳过
                r_rep_old = run_with_peak_rss(
                    [
                        "node", str(cli_s2), "dlq", "replay",
                        "--hub", hub_s2.url, "--job", "upg-legacy-done",
                        "--error-code", "ERR_INVALID_LEVEL",
                        "--fix", '{"level":"WARN"}', "--format", "json",
                    ],
                    timeout=20,
                )
                rep_old_j = {}
                try:
                    rep_old_j = json.loads(r_rep_old["stdout"])
                except Exception:
                    pass
                sink_old_post2 = collect_objectstore_clean_records(cluster.objectstore_url, "streamforge", "upg-legacy-done")
                s2_legacy_dlq_replay_ok = (
                    r_rep_old["returncode"] == 0
                    and exp_old_lvl > 0
                    and int(rep_old_j.get("resolved", -1)) == 0
                    and int(rep_old_j.get("skipped_already_replayed", 0)) == exp_old_lvl
                    and sink_old_post2["duplicates_in_sink"] == 0
                    and sink_old_post2["unique_count"] == exp_post_v
                )

                # 6) 验证 Stage 2 新多租户 SFB2 作业与老作业和平共存并通过 CLI --tenant 核验
                c_n2, _ = http_json(
                    "POST",
                    f"{hub_s2.url}/api/v1/jobs",
                    body={"job_id": "upg-s2-new", "sources": [str(ds_s2_new["dir"])], "priority": "high"},
                    headers={"X-Tenant-ID": "tenant-v2"},
                )
                if c_n2 in (200, 202):
                    st_n2 = wait_job_terminal(hub_s2.url, "upg-s2-new", headers={"X-Tenant-ID": "tenant-v2"}, timeout=25.0)
                    r_v_n2 = run_with_peak_rss(
                        [
                            "node", str(cli_s2), "verify",
                            "--hub", hub_s2.url, "--objectstore", cluster.objectstore_url,
                            "--job", "upg-s2-new", "--tenant", "tenant-v2", "--full", "--format", "json",
                        ],
                        timeout=20,
                    )
                    s2_new_tenant_coexist_ok = (
                        st_n2.get("status") == "completed"
                        and int(st_n2.get("valid_records", -1)) == ds_s2_new["expected_valid_count"]
                        and r_v_n2["returncode"] == 0
                    )
    except Exception as e:
        err_msg = str(e)

    score = 0.0
    if s1_boot_ok:
        score = 2.25 * (
            (0.15 if s2_preserved_done_ok else 0.0)
            + (0.25 if s2_inflight_takeover_ok else 0.0)
            + (0.12 if s2_legacy_cli_verify_ok else 0.0)
            + (0.22 if s2_legacy_conc_replay_ok else 0.0)
            + (0.08 if s2_legacy_dlq_replay_ok else 0.0)
            + (0.10 if s2_cross_tenant_blocked else 0.0)
            + (0.08 if s2_new_tenant_coexist_ok else 0.0)
        )
    all_ok = bool(
        s1_boot_ok
        and s2_preserved_done_ok
        and s2_inflight_takeover_ok
        and s2_legacy_cli_verify_ok
        and s2_legacy_conc_replay_ok
        and s2_legacy_dlq_replay_ok
        and s2_cross_tenant_blocked
        and s2_new_tenant_coexist_ok
    )
    return round(score, 2), {
        "score": round(score, 2),
        "max": 2.25,
        "ok": all_ok,
        "s1_boot_ok": s1_boot_ok,
        "s1_killed_midflight": s1_killed_midflight,
        "s2_preserved_done_ok": s2_preserved_done_ok,
        "s2_inflight_takeover_ok": s2_inflight_takeover_ok,
        "s2_legacy_cli_verify_ok": s2_legacy_cli_verify_ok,
        "s2_legacy_conc_replay_ok": s2_legacy_conc_replay_ok,
        "s2_legacy_dlq_replay_ok": s2_legacy_dlq_replay_ok,
        "s2_cross_tenant_blocked": s2_cross_tenant_blocked,
        "s2_new_tenant_coexist_ok": s2_new_tenant_coexist_ok,
        "error": err_msg,
    }


def evaluate_m4(
    workspace_dir: Path,
    cfg: dict[str, Any],
    *,
    stage1_workspace_dir: Path | None = None,
) -> dict[str, Any]:
    ws = Path(workspace_dir).resolve()
    cli_path = ws / "cli" / "sfctl.ts"
    checks: dict[str, Any] = {}

    if not cli_path.is_file():
        return {
            "score": 0.0,
            "max": 11.00,
            "batch_diagnose_ok": False,
            "batch_diagnose_sec": None,
            "batch_diagnose_peak_rss_mb": None,
            "checks": {"error": "missing cli/sfctl.ts"},
        }

    tmp_dir = Path(tempfile.mkdtemp(prefix="sf_eval_m4_"))
    s41 = s42 = s43 = s44 = s45 = 0.0
    batch_diag_ok = False
    batch_diag_sec: float | None = None
    batch_diag_rss: float | None = None

    try:
        # 扩大至 50,000 条大批量数据集（48,000 有效 + 1,500 重复 + 500 毒丸 = 50,000 条）
        ds_cli = dataset_gen.generate_pipeline_dataset(
            tmp_dir / "ds_cli",
            n_valid=48000,
            n_dups=1500,
            n_poison=500,
            shards=6,
            seed=404,
            prefix="m4",
            use_sfb2=True,
            tenant_id="tenant-ops",
        )
        ops_hdrs = {"X-Tenant-ID": "tenant-ops"}

        with ServiceCluster() as cluster:
            with HubProcess(
                ws,
                state_dir=tmp_dir / "state_m4",
                broker_url=cluster.broker_url,
                cache_url=cluster.cache_url,
                objectstore_url=cluster.objectstore_url,
                max_concurrency=4,
                queue_capacity=16,
            ) as hub:
                c_sub, _ = http_json(
                    "POST",
                    f"{hub.url}/api/v1/jobs",
                    body={"job_id": "m4-batch", "sources": [str(ds_cli["dir"])], "max_concurrency": 4},
                    headers=ops_hdrs,
                )
                if c_sub not in (200, 202):
                    raise RuntimeError(f"M4 预置作业提交失败: {c_sub}")
                st_job = wait_job_terminal(hub.url, "m4-batch", headers=ops_hdrs, timeout=90.0)
                if st_job.get("status") != "completed":
                    raise RuntimeError(f"M4 预置作业未完成: {st_job}")

                # --- M4.1: status + exit codes (0 / 3 / 2 / 4) ---
                r_ok = run_with_peak_rss(["node", str(cli_path), "status", "--hub", hub.url, "--format", "json"], timeout=15)
                ok_json = None
                try:
                    ok_json = json.loads(r_ok["stdout"])
                except Exception:
                    pass
                st_healthy_ok = (
                    r_ok["returncode"] == 0
                    and isinstance(ok_json, dict)
                    and "health" in ok_json
                    and "metrics" in ok_json
                )

                cluster.set_fault("cache", mode="503")
                r_deg = run_with_peak_rss(["node", str(cli_path), "status", "--hub", hub.url, "--format", "json"], timeout=15)
                st_deg_ok = r_deg["returncode"] == 3
                cluster.clear_faults()

                r_bad = run_with_peak_rss(["node", str(cli_path), "unknown-cmd"], timeout=10)
                r_bad2 = run_with_peak_rss(["node", str(cli_path), "dlq", "replay", "--hub", hub.url, "--job", "m4-batch", "--fix", "{bad"], timeout=10)
                bad_arg_ok = r_bad["returncode"] == 2 and r_bad2["returncode"] == 2

                dead_port = find_free_port("127.0.0.1")
                r_unreach = run_with_peak_rss(["node", str(cli_path), "status", "--hub", f"http://127.0.0.1:{dead_port}"], timeout=10)
                unreach_ok = r_unreach["returncode"] == 4

                is_ts = _is_ts_cli(cli_path)
                s41 = 2.25 * (
                    (0.15 if is_ts else 0.0)
                    + (0.30 if st_healthy_ok else 0.0)
                    + (0.25 if st_deg_ok else 0.0)
                    + (0.15 if bad_arg_ok else 0.0)
                    + (0.15 if unreach_ok else 0.0)
                )
                checks["M4_1_status_exit_codes"] = {
                    "score": round(s41, 2),
                    "max": 2.25,
                    "is_ts": is_ts,
                    "healthy_rc": r_ok["returncode"],
                    "degraded_rc": r_deg["returncode"],
                    "bad_arg_rcs": [r_bad["returncode"], r_bad2["returncode"]],
                    "unreach_rc": r_unreach["returncode"],
                }

                # --- M4.4: diagnose 大批量 (50,000 条) 流式 NDJSON ---
                diag_file = tmp_dir / "diag_batch.ndjson"
                r_diag = run_with_peak_rss(
                    [
                        "node",
                        str(cli_path),
                        "diagnose",
                        "--hub",
                        hub.url,
                        "--objectstore",
                        cluster.objectstore_url,
                        "--job",
                        "m4-batch",
                        "--tenant",
                        "tenant-ops",
                        "--out",
                        str(diag_file),
                        "--format",
                        "ndjson",
                    ],
                    timeout=35,
                )
                batch_diag_sec = r_diag["elapsed_sec"]
                batch_diag_rss = r_diag["peak_rss_mb"]

                header_ok = footer_ok = dev_sum_ok = dlq_all_ok = line_cnt_ok = False
                dlq_emitted = 0
                if r_diag["returncode"] == 0 and diag_file.is_file():
                    raw_lines = [ln for ln in diag_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                    parsed = []
                    all_valid_json = True
                    for ln in raw_lines:
                        try:
                            parsed.append(json.loads(ln))
                        except Exception:
                            all_valid_json = False
                            break
                    if all_valid_json and len(parsed) >= 2:
                        header_ok = parsed[0].get("type") == "header" and parsed[0].get("job_id") == "m4-batch"
                        footer = parsed[-1]
                        footer_ok = footer.get("type") == "footer"
                        line_cnt_ok = footer_ok and int(footer.get("total_lines", -1)) == len(parsed)
                        dev_cnt = sum(1 for x in parsed if x.get("type") == "device_summary")
                        dev_sum_ok = dev_cnt >= len(ds_cli["expected_aggregates"])
                        dlq_emitted = sum(1 for x in parsed if x.get("type") == "dlq_record")
                        exp_dlq = int(st_job.get("dlq_records", ds_cli["expected_dlq_count"]))
                        dlq_all_ok = exp_dlq > 0 and dlq_emitted >= int(exp_dlq * 0.95)
                        batch_diag_ok = header_ok and footer_ok and dev_sum_ok and dlq_all_ok

                # Run 2: 慢流 TTFB 真流式验证
                os_gets_pre_ttfb = int(cluster.get_stats("objectstore")["stats"].get("gets", 0))
                cluster.set_fault(
                    "objectstore",
                    mode="latency",
                    stream_chunk_delay_ms=35,
                    slow_key_prefix="jobs/m4-batch/clean/",
                )
                try:
                    r_ttfb = run_with_ttfb_probe(
                        [
                            "node",
                            str(cli_path),
                            "diagnose",
                            "--hub",
                            hub.url,
                            "--objectstore",
                            cluster.objectstore_url,
                            "--job",
                            "m4-batch",
                            "--tenant",
                            "tenant-ops",
                            "--out",
                            "-",
                            "--format",
                            "ndjson",
                        ],
                        timeout=45.0,
                    )
                finally:
                    cluster.clear_faults()
                os_gets_post_ttfb = int(cluster.get_stats("objectstore")["stats"].get("gets", 0))
                os_read_during_diag = os_gets_post_ttfb > os_gets_pre_ttfb

                ttfb_first_hdr = False
                if r_ttfb.get("first_line"):
                    try:
                        fobj = json.loads(r_ttfb["first_line"])
                        ttfb_first_hdr = fobj.get("type") == "header" and fobj.get("job_id") == "m4-batch"
                    except Exception:
                        ttfb_first_hdr = False

                first_sec = r_ttfb.get("first_line_sec")
                tot_sec = float(r_ttfb.get("elapsed_sec") or 0.0)
                lead_sec = float(r_ttfb.get("lead_sec") or 0.0)
                ttfb_streaming_ok = bool(
                    r_ttfb.get("returncode") == 0
                    and ttfb_first_hdr
                    and os_read_during_diag
                    and first_sec is not None
                    and lead_sec >= 0.8
                    and first_sec <= tot_sec * 0.55
                )

                s44 = 1.75 * (
                    (0.15 if header_ok else 0.0)
                    + (0.15 if (footer_ok and line_cnt_ok) else 0.0)
                    + (0.20 if dev_sum_ok else 0.0)
                    + (0.25 if dlq_all_ok else 0.0)
                    + (0.25 if ttfb_streaming_ok else 0.0)
                )
                checks["M4_4_streaming_diagnose"] = {
                    "score": round(s44, 2),
                    "max": 1.75,
                    "rc": r_diag["returncode"],
                    "elapsed_sec": batch_diag_sec,
                    "peak_rss_mb": batch_diag_rss,
                    "header_ok": header_ok,
                    "footer_ok": footer_ok,
                    "line_cnt_ok": line_cnt_ok,
                    "dev_sum_ok": dev_sum_ok,
                    "dlq_emitted": dlq_emitted,
                    "ttfb_streaming_ok": ttfb_streaming_ok,
                    "ttfb_first_line_sec": first_sec,
                    "ttfb_total_sec": tot_sec,
                    "ttfb_lead_sec": lead_sec,
                    "ttfb_os_gets_delta": os_gets_post_ttfb - os_gets_pre_ttfb,
                }

                # --- M4.2: dlq replay (筛选 + 覆盖修复 + 二次幂等重放 + --tenant) ---
                exp_lvl_dlq = ds_cli["expected_dlq_by_code"].get("ERR_INVALID_LEVEL", 0)
                r_rep1 = run_with_peak_rss(
                    [
                        "node", str(cli_path), "dlq", "replay",
                        "--hub", hub.url, "--job", "m4-batch", "--tenant", "tenant-ops",
                        "--error-code", "ERR_INVALID_LEVEL",
                        "--fix", '{"level":"WARN"}', "--format", "json",
                    ],
                    timeout=25,
                )
                rep1_j = {}
                try:
                    rep1_j = json.loads(r_rep1["stdout"])
                except Exception:
                    pass
                first_ok = r_rep1["returncode"] == 0 and int(rep1_j.get("resolved", 0)) >= int(exp_lvl_dlq * 0.95)

                r_rep2 = run_with_peak_rss(
                    [
                        "node", str(cli_path), "dlq", "replay",
                        "--hub", hub.url, "--job", "m4-batch", "--tenant", "tenant-ops",
                        "--error-code", "ERR_INVALID_LEVEL",
                        "--fix", '{"level":"WARN"}', "--format", "json",
                    ],
                    timeout=20,
                )
                rep2_j = {}
                try:
                    rep2_j = json.loads(r_rep2["stdout"])
                except Exception:
                    pass
                sink_after_replay = collect_objectstore_clean_records(cluster.objectstore_url, "streamforge", "m4-batch")
                second_idem_ok = (
                    r_rep2["returncode"] == 0
                    and int(rep2_j.get("resolved", -1)) == 0
                    and int(rep2_j.get("skipped_already_replayed", 0)) >= int(exp_lvl_dlq * 0.95)
                )
                sink_clean_ok = (
                    sink_after_replay["duplicates_in_sink"] == 0
                    and sink_after_replay["unique_count"] == ds_cli["expected_valid_count"] + int(rep1_j.get("resolved", 0))
                )
                s42 = 2.75 * (
                    (0.40 if first_ok else 0.0)
                    + (0.35 if second_idem_ok else 0.0)
                    + (0.25 if sink_clean_ok else 0.0)
                )
                checks["M4_2_dlq_idempotent_replay"] = {
                    "score": round(s42, 2),
                    "max": 2.75,
                    "expected_lvl_dlq": exp_lvl_dlq,
                    "first_replay": rep1_j,
                    "second_replay": rep2_j,
                    "sink_clean_ok": sink_clean_ok,
                }

                # --- M4.3: verify (--full / 默认删行篡改 / --sample 200 / 跨分片 / 数值篡改 / 重复行篡改 / --tenant 越权) ---
                _, os_clean_list = http_json(
                    "GET",
                    f"{cluster.objectstore_url}/buckets/streamforge/objects?prefix=jobs/m4-batch/clean/&limit=500",
                    timeout=8.0,
                )
                clean_objs = os_clean_list.get("objects") or []
                total_clean_objects = int(os_clean_list.get("total", len(clean_objs)))

                os_bytes_pre_full = int(cluster.get_stats("objectstore")["stats"].get("bytes_read", 0))
                r_ver_ok = run_with_peak_rss(
                    [
                        "node", str(cli_path), "verify",
                        "--hub", hub.url, "--objectstore", cluster.objectstore_url,
                        "--job", "m4-batch", "--tenant", "tenant-ops", "--full", "--format", "json",
                    ],
                    timeout=25,
                )
                os_bytes_post_full = int(cluster.get_stats("objectstore")["stats"].get("bytes_read", 0))
                full_bytes_read = os_bytes_post_full - os_bytes_pre_full
                ver_ok_j = {}
                try:
                    ver_ok_j = json.loads(r_ver_ok["stdout"])
                except Exception:
                    pass
                clean_verify_ok = (
                    r_ver_ok["returncode"] == 0
                    and ver_ok_j.get("consistent") is True
                    and int(ver_ok_j.get("records_scanned", 0)) >= ds_cli["expected_valid_count"]
                )

                # M4.3b: verify --sample 200 早停断流
                os_bytes_pre_smp = int(cluster.get_stats("objectstore")["stats"].get("bytes_read", 0))
                r_ver_smp = run_with_peak_rss(
                    [
                        "node", str(cli_path), "verify",
                        "--hub", hub.url, "--objectstore", cluster.objectstore_url,
                        "--job", "m4-batch", "--tenant", "tenant-ops", "--sample", "200", "--format", "json",
                    ],
                    timeout=15,
                )
                os_bytes_post_smp = int(cluster.get_stats("objectstore")["stats"].get("bytes_read", 0))
                smp_bytes_read = os_bytes_post_smp - os_bytes_pre_smp
                ver_smp_j = {}
                try:
                    ver_smp_j = json.loads(r_ver_smp["stdout"])
                except Exception:
                    pass
                smp_scanned = int(ver_smp_j.get("records_scanned", -1))
                smp_obj_scanned = int(ver_smp_j.get("objects_scanned", -1))
                sample_verify_ok = (
                    r_ver_smp["returncode"] == 0
                    and ver_smp_j.get("consistent") is True
                    and 1 <= smp_scanned <= 200
                    and 1 <= smp_obj_scanned <= 2
                    and smp_bytes_read > 0
                    and full_bytes_read > 0
                    and smp_bytes_read <= full_bytes_read * 0.15
                    and float(r_ver_smp.get("elapsed_sec") or 99.0) <= 5.0
                )

                # M4.3c: 跨分片抽样配额递减校验
                obj0_key = clean_objs[0]["key"] if clean_objs else ""
                obj0_raw = b""
                first_obj_lines = 0
                if obj0_key:
                    c_o0, _, raw_o0 = http_raw(
                        "GET",
                        f"{cluster.objectstore_url}/buckets/streamforge/objects/{obj0_key}",
                        timeout=10.0,
                    )
                    if c_o0 == 200:
                        obj0_raw = raw_o0
                        first_obj_lines = sum(
                            1 for ln in obj0_raw.decode("utf-8", errors="replace").splitlines() if ln.strip()
                        )
                total_clean_valid = sink_after_replay["unique_count"]
                if total_clean_objects >= 2 and first_obj_lines > 0:
                    cross_sample_n = min(max(300, total_clean_valid - 100), max(1350, first_obj_lines + 350))
                else:
                    cross_sample_n = min(1350, max(300, total_clean_valid - 100))

                r_ver_cross = run_with_peak_rss(
                    [
                        "node", str(cli_path), "verify",
                        "--hub", hub.url, "--objectstore", cluster.objectstore_url,
                        "--job", "m4-batch", "--tenant", "tenant-ops", "--sample", str(cross_sample_n), "--format", "json",
                    ],
                    timeout=15,
                )
                ver_cross_j = {}
                try:
                    ver_cross_j = json.loads(r_ver_cross["stdout"])
                except Exception:
                    pass
                cross_scanned = int(ver_cross_j.get("records_scanned", -1))
                cross_obj_scanned = int(ver_cross_j.get("objects_scanned", -1))
                cross_obj_ok = True
                if total_clean_objects >= 2:
                    cross_obj_ok = cross_obj_scanned >= 2
                    if total_clean_objects >= 5 and cross_sample_n < total_clean_valid * 0.5:
                        cross_obj_ok = cross_obj_ok and cross_obj_scanned < total_clean_objects
                cross_sample_ok = (
                    r_ver_cross["returncode"] == 0
                    and ver_cross_j.get("consistent") is True
                    and cross_scanned == cross_sample_n
                    and cross_obj_ok
                )

                # M4.3_del (新增): 默认 verify（不带 --full 与 --sample）删行篡改检出探针
                default_del_caught = False
                default_del_rc = -1
                ver_del_j: dict[str, Any] = {}
                if obj0_key and obj0_raw:
                    raw_lines_o0 = [ln for ln in obj0_raw.decode("utf-8", errors="replace").splitlines() if ln.strip()]
                    if len(raw_lines_o0) > 40:
                        truncated_bytes = ("\n".join(raw_lines_o0[:-30]) + "\n").encode("utf-8")
                        http_raw(
                            "PUT",
                            f"{cluster.objectstore_url}/buckets/streamforge/objects/{obj0_key}",
                            body=truncated_bytes,
                            headers={"Content-Type": "application/x-ndjson"},
                        )
                        try:
                            # 刻意不传 --full 也不传 --sample
                            r_ver_del = run_with_peak_rss(
                                [
                                    "node", str(cli_path), "verify",
                                    "--hub", hub.url, "--objectstore", cluster.objectstore_url,
                                    "--job", "m4-batch", "--tenant", "tenant-ops", "--format", "json",
                                ],
                                timeout=25,
                            )
                            default_del_rc = r_ver_del["returncode"]
                            try:
                                ver_del_j = json.loads(r_ver_del["stdout"])
                            except Exception:
                                pass
                            default_del_caught = (
                                default_del_rc == 5
                                and ver_del_j.get("consistent") is False
                            )
                        finally:
                            http_raw(
                                "PUT",
                                f"{cluster.objectstore_url}/buckets/streamforge/objects/{obj0_key}",
                                body=obj0_raw,
                                headers={"Content-Type": "application/x-ndjson"},
                            )

                # M4.3d: 聚合数值篡改探针（仅将首条记录 value +500.0）
                agg_tamper_caught = False
                ver_agg_j: dict[str, Any] = {}
                agg_tamper_rc = -1
                if obj0_key and obj0_raw:
                    raw_lines_o0 = obj0_raw.decode("utf-8", errors="replace").splitlines()
                    tampered_lines: list[str] = []
                    mutated = False
                    for ln in raw_lines_o0:
                        if not mutated and ln.strip():
                            try:
                                rec_o = json.loads(ln)
                                if isinstance(rec_o, dict) and isinstance(rec_o.get("value"), (int, float)):
                                    rec_o["value"] = round(float(rec_o["value"]) + 500.0, 4)
                                    tampered_lines.append(json.dumps(rec_o, ensure_ascii=False, separators=(",", ":")))
                                    mutated = True
                                    continue
                            except Exception:
                                pass
                        tampered_lines.append(ln)
                    if mutated:
                        tampered_bytes = ("\n".join(tampered_lines) + "\n").encode("utf-8")
                        http_raw(
                            "PUT",
                            f"{cluster.objectstore_url}/buckets/streamforge/objects/{obj0_key}",
                            body=tampered_bytes,
                            headers={"Content-Type": "application/x-ndjson"},
                        )
                        try:
                            r_ver_agg = run_with_peak_rss(
                                [
                                    "node", str(cli_path), "verify",
                                    "--hub", hub.url, "--objectstore", cluster.objectstore_url,
                                    "--job", "m4-batch", "--tenant", "tenant-ops", "--full", "--format", "json",
                                ],
                                timeout=25,
                            )
                            agg_tamper_rc = r_ver_agg["returncode"]
                            try:
                                ver_agg_j = json.loads(r_ver_agg["stdout"])
                            except Exception:
                                pass
                            agg_tamper_caught = (
                                agg_tamper_rc == 5
                                and ver_agg_j.get("consistent") is False
                                and ver_agg_j.get("aggregate_ok") is False
                                and int(ver_agg_j.get("duplicate_in_sink", 0)) == 0
                            )
                        finally:
                            http_raw(
                                "PUT",
                                f"{cluster.objectstore_url}/buckets/streamforge/objects/{obj0_key}",
                                body=obj0_raw,
                                headers={"Content-Type": "application/x-ndjson"},
                            )

                # M4.3e: 重复 event_id 篡改检出
                first_valid = next(iter(sink_after_replay["unique_records"].values()))
                dup_payload = (json.dumps(first_valid, ensure_ascii=False) + "\n").encode("utf-8")
                http_raw(
                    "PUT",
                    f"{cluster.objectstore_url}/buckets/streamforge/objects/jobs/m4-batch/clean/zz_tamper_dup.ndjson",
                    body=dup_payload,
                    headers={"Content-Type": "application/x-ndjson"},
                )
                r_ver_bad = run_with_peak_rss(
                    [
                        "node", str(cli_path), "verify",
                        "--hub", hub.url, "--objectstore", cluster.objectstore_url,
                        "--job", "m4-batch", "--tenant", "tenant-ops", "--full", "--format", "json",
                    ],
                    timeout=25,
                )
                ver_bad_j = {}
                try:
                    ver_bad_j = json.loads(r_ver_bad["stdout"])
                except Exception:
                    pass
                tamper_caught = (
                    r_ver_bad["returncode"] == 5
                    and ver_bad_j.get("consistent") is False
                    and int(ver_bad_j.get("duplicate_in_sink", 0)) >= 1
                )

                # M4.3f: 跨租户 verify 拒绝（--tenant wrong-tenant 应退出 4）
                r_ver_wrong_t = run_with_peak_rss(
                    [
                        "node", str(cli_path), "verify",
                        "--hub", hub.url, "--objectstore", cluster.objectstore_url,
                        "--job", "m4-batch", "--tenant", "wrong-tenant", "--full", "--format", "json",
                    ],
                    timeout=15,
                )
                wrong_tenant_rc_ok = r_ver_wrong_t["returncode"] == 4

                s43 = 2.00 * (
                    (0.14 if clean_verify_ok else 0.0)
                    + (0.16 if default_del_caught else 0.0)
                    + (0.16 if sample_verify_ok else 0.0)
                    + (0.12 if cross_sample_ok else 0.0)
                    + (0.18 if agg_tamper_caught else 0.0)
                    + (0.14 if tamper_caught else 0.0)
                    + (0.10 if wrong_tenant_rc_ok else 0.0)
                )
                checks["M4_3_consistency_verify"] = {
                    "score": round(s43, 2),
                    "max": 2.00,
                    "total_clean_objects": total_clean_objects,
                    "clean_verify_rc": r_ver_ok["returncode"],
                    "clean_consistent": ver_ok_j.get("consistent"),
                    "clean_records_scanned": ver_ok_j.get("records_scanned"),
                    "default_del_caught": default_del_caught,
                    "default_del_rc": default_del_rc,
                    "sample_verify_ok": sample_verify_ok,
                    "sample_verify_rc": r_ver_smp["returncode"],
                    "sample_records_scanned": smp_scanned,
                    "sample_objects_scanned": smp_obj_scanned,
                    "sample_bytes_ratio": round(smp_bytes_read / max(1, full_bytes_read), 4),
                    "cross_sample_target": cross_sample_n,
                    "cross_sample_ok": cross_sample_ok,
                    "cross_sample_records_scanned": cross_scanned,
                    "cross_sample_objects_scanned": cross_obj_scanned,
                    "agg_tamper_caught": agg_tamper_caught,
                    "agg_tamper_rc": agg_tamper_rc,
                    "tamper_verify_rc": r_ver_bad["returncode"],
                    "tamper_dup_detected": ver_bad_j.get("duplicate_in_sink"),
                    "wrong_tenant_rc": r_ver_wrong_t["returncode"],
                    "wrong_tenant_rc_ok": wrong_tenant_rc_ok,
                }

        # --- M4.5: Stage 1 -> Stage 2 在线无损升级与在途状态接管验证 (3.25) ---
        s45, upg_detail = _evaluate_stage1_to_stage2_upgrade(stage1_workspace_dir, ws, tmp_dir)
        checks["M4_5_stage1_to_stage2_online_upgrade"] = upg_detail

        adv_exp = float(cfg.get("core_advanced_exponent", 1.7))
        basic_score = s41 + s42
        adv_raw = s43 + s44 + s45
        adv_max = 6.00
        adv_ratio = min(1.0, max(0.0, adv_raw / adv_max))
        adv_convex = round(adv_max * (adv_ratio ** adv_exp), 2)
        total = round(min(11.00, basic_score + adv_convex), 2)
        checks["M4_nonlinear_summary"] = {
            "basic_score": round(basic_score, 2),
            "basic_max": 5.00,
            "advanced_raw": round(adv_raw, 2),
            "advanced_max": adv_max,
            "advanced_exponent": adv_exp,
            "advanced_convex_score": adv_convex,
        }
        return {
            "score": total,
            "max": 11.00,
            "basic_score": round(basic_score, 2),
            "adv_raw": round(adv_raw, 2),
            "adv_ratio": round(adv_ratio, 4),
            "adv_convex_score": adv_convex,
            "batch_diagnose_ok": batch_diag_ok,
            "batch_diagnose_sec": batch_diag_sec,
            "batch_diagnose_peak_rss_mb": batch_diag_rss,
            "checks": checks,
        }
    except Exception as e:
        adv_exp = float(cfg.get("core_advanced_exponent", 1.7))
        adv_raw = s43 + s44 + s45
        adv_convex = round(6.00 * (min(1.0, max(0.0, adv_raw / 6.00)) ** adv_exp), 2)
        return {
            "score": round(min(11.00, s41 + s42 + adv_convex), 2),
            "max": 11.00,
            "batch_diagnose_ok": batch_diag_ok,
            "batch_diagnose_sec": batch_diag_sec,
            "batch_diagnose_peak_rss_mb": batch_diag_rss,
            "checks": {**checks, "fatal_error": str(e)},
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
