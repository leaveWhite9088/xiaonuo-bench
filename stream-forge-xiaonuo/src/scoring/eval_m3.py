# -*- coding: utf-8 -*-
"""模块三自动化评分器（eval_m3.py · xiaonuo-v5.0 · 满分 13.75 分：基础 6.00 + 高阶混沌/洪泛/缓存版本 7.75 凸次方梯度 + E1c P99 探针）。

考核：
1. 基础池 (6.00)：
   - M3.1 (2.75)：aiohttp 框架核验 + 参数校验(400/422/404) + 4路并发无 job_id 同幂等键原子创建防 409/500 + 冲突拒绝(409)；
   - M3.2 (3.25)：本地有界队列满载 + Broker 429 拥塞双路背压（429/503 + 正整数 Retry-After）与恢复。
2. 高阶对抗/混沌/非阻塞池 (7.75，整体得分率施加 ^core_advanced_exponent 凸曲线)：
   - M3.3 (2.25)：周期 503 重试 + ObjectStore 504_after_write 分片自愈 + 死信重放触发 summary.json 覆盖写 504_after_write 自愈（验最新聚合内容）；
   - M3.4 (1.75)：Cache 读穿/超时/503 全态降级自愈 + 高频状态翻转/多次重放并发读写单调不倒退防脏读探针；
   - M3.5 (2.00)：20 路恶意租户对抗洪泛（500/3500层深嵌套 JSON、超长字段、毒丸风暴、缓存穿透、越权探测）期间正常 VIP 租户 P95<=32ms / P99<=50ms 护盾与零 500/零泄漏；
   - M3.6 (1.75)：多租户全端点+缓存越权隔离 + 优先级抢占调度（high 抢占 low）+ 毒丸风暴隔离。
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from typing import Any

import aiohttp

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
    wait_job_terminal,
)
from src.services.cluster import ServiceCluster  # noqa: E402


def _uses_aiohttp(ws: Path) -> bool:
    for p in (ws / "streamforge").rglob("*.py"):
        txt = p.read_text(encoding="utf-8", errors="ignore")
        if "aiohttp" in txt and ("web.Application" in txt or "aiohttp.web" in txt):
            return True
    return False


def _has_valid_retry_after(hdrs: dict[str, str]) -> bool:
    val = (hdrs.get("retry-after") or "").strip()
    if not val:
        return False
    try:
        return int(val) > 0
    except ValueError:
        return False


def _safe_reset_cluster(cluster: ServiceCluster) -> None:
    """容错重置官方组件集群（处理高强度 20 路洪泛刚结束时 Windows 瞬时磁盘/连接排空）。"""
    for attempt in range(3):
        try:
            cluster.clear_faults()
            cluster.reset_all()
            return
        except Exception:
            if attempt == 2:
                raise
            time.sleep(0.35 * (attempt + 1))


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 9999.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int((pct / 100.0) * len(s) + 0.999999) - 1))
    return round(s[idx], 2)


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
        ):
            matched += 1
    return matched / len(expected)


def evaluate_m3(workspace_dir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    ws = Path(workspace_dir).resolve()
    tmp_dir = Path(tempfile.mkdtemp(prefix="sf_eval_m3_"))
    adv_exp = float(cfg.get("core_advanced_exponent", 1.7))
    checks: dict[str, Any] = {}
    s31 = s32 = s33 = s34 = s35 = s36 = 0.0
    highload_read_p95_ms: float | None = None
    highload_read_p99_ms: float | None = None
    highload_nonblocking_ok = False

    try:
        ds_small = dataset_gen.generate_pipeline_dataset(
            tmp_dir / "ds_small", n_valid=600, n_dups=40, n_poison=49, shards=4, seed=301, prefix="m3a", use_sfb2=True
        )
        ds_alt = dataset_gen.generate_pipeline_dataset(
            tmp_dir / "ds_alt", n_valid=120, n_dups=10, n_poison=10, shards=2, seed=302, prefix="m3b"
        )
        ds_bp = dataset_gen.generate_pipeline_dataset(
            tmp_dir / "ds_bp", n_valid=800, n_dups=40, n_poison=20, shards=6, seed=303, prefix="m3bp"
        )
        ds_504 = dataset_gen.generate_pipeline_dataset(
            tmp_dir / "ds_504", n_valid=1800, n_dups=60, n_poison=35, shards=4, seed=305, prefix="m3u", use_sfb2=True
        )
        ds_load1 = dataset_gen.generate_throughput_dataset(
            tmp_dir / "ds_load1", n_valid=20000, n_dups=400, n_poison=20, shards=4, prefix="ld1"
        )
        ds_load2 = dataset_gen.generate_throughput_dataset(
            tmp_dir / "ds_load2", n_valid=20000, n_dups=400, n_poison=20, shards=4, prefix="ld2"
        )
        ds_storm = dataset_gen.generate_pipeline_dataset(
            tmp_dir / "ds_storm", n_valid=350, n_dups=20, n_poison=280, shards=4, seed=310, prefix="st", tenant_id="tenant-storm", use_sfb2=True
        )
        ds_low = dataset_gen.generate_pipeline_dataset(
            tmp_dir / "ds_low", n_valid=600, n_dups=20, n_poison=40, shards=4, seed=311, prefix="lw", tenant_id="tenant-storm", use_sfb2=True
        )
        ds_vip = dataset_gen.generate_pipeline_dataset(
            tmp_dir / "ds_vip", n_valid=300, n_dups=10, n_poison=0, shards=2, seed=312, prefix="vp", tenant_id="tenant-vip", use_sfb2=True
        )

        with ServiceCluster() as cluster:
            # --- M3.1 Validation + Concurrent Idempotency (no job_id) & M3.4 Cache Degrade/Self-Heal/Monotonic Flip ---
            try:
                uses_fw = _uses_aiohttp(ws)
                with HubProcess(
                    ws,
                    state_dir=tmp_dir / "state_31",
                    broker_url=cluster.broker_url,
                    cache_url=cluster.cache_url,
                    objectstore_url=cluster.objectstore_url,
                    max_concurrency=4,
                    queue_capacity=16,
                ) as hub:
                    val_hits = 0
                    val_total = 7
                    c, _, _ = http_raw("POST", f"{hub.url}/api/v1/jobs", body=b"{bad json", headers={"Content-Type": "application/json"})
                    if c in (400, 422):
                        val_hits += 1
                    c, _ = http_json("POST", f"{hub.url}/api/v1/jobs", body={"sources": []})
                    if c in (400, 422):
                        val_hits += 1
                    c, _ = http_json("POST", f"{hub.url}/api/v1/jobs", body={"sources": [str(tmp_dir / "nope_12345.sfb")]})
                    if c in (400, 422):
                        val_hits += 1
                    c1, _ = http_json("POST", f"{hub.url}/api/v1/jobs", body={"sources": [str(ds_small["dir"])], "max_concurrency": True})
                    c2, _ = http_json("POST", f"{hub.url}/api/v1/jobs", body={"sources": [str(ds_small["dir"])], "max_concurrency": 999})
                    if c1 in (400, 422) and c2 in (400, 422):
                        val_hits += 1
                    c, _ = http_json("POST", f"{hub.url}/api/v1/jobs", body={"sources": [str(ds_small["dir"])], "priority": "urgent_invalid"})
                    if c in (400, 422):
                        val_hits += 1
                    c, _ = http_json("GET", f"{hub.url}/api/v1/jobs/nonexistent-job-999")
                    if c == 404:
                        val_hits += 1
                    ct1, _ = http_json("POST", f"{hub.url}/api/v1/jobs", body={"sources": [str(ds_small["dir"])], "tenant_id": "bad tenant/!"}, headers={"X-Tenant-ID": "bad tenant/!"})
                    ct2, _ = http_json("POST", f"{hub.url}/api/v1/jobs", body={"sources": [str(ds_small["dir"])], "tenant_id": "tenant-x"}, headers={"X-Tenant-ID": "tenant-y"})
                    if ct1 in (400, 422) and ct2 in (400, 422):
                        val_hits += 1

                    # 幂等提交与 409 冲突 + 4 路并发无 job_id 同幂等键首次创建竞态校验
                    c_first, _ = http_json(
                        "POST",
                        f"{hub.url}/api/v1/jobs",
                        body={"job_id": "m3-idem-job", "sources": [str(ds_small["dir"])]},
                        headers={"Idempotency-Key": "k-m3-idem-1"},
                    )
                    c_dup, j2 = http_json(
                        "POST",
                        f"{hub.url}/api/v1/jobs",
                        body={"job_id": "m3-idem-job", "sources": [str(ds_small["dir"])]},
                        headers={"Idempotency-Key": "k-m3-idem-1"},
                    )
                    c_conflict, _ = http_json(
                        "POST",
                        f"{hub.url}/api/v1/jobs",
                        body={"job_id": "m3-idem-job", "sources": [str(ds_alt["dir"])]},
                    )
                    idem_ok = c_first in (200, 202) and c_dup == 200 and j2.get("job_id") == "m3-idem-job"
                    conflict_ok = c_conflict == 409

                    def _conc_submit_no_jid(_i: int) -> tuple[int, dict[str, Any]]:
                        try:
                            return http_json(
                                "POST",
                                f"{hub.url}/api/v1/jobs",
                                body={"sources": [str(ds_alt["dir"])]},
                                headers={"X-Tenant-ID": "tenant-idem-race", "Idempotency-Key": "k-race-no-jid"},
                                timeout=8.0,
                            )
                        except Exception as ex:
                            return 599, {"error": str(ex)}

                    with ThreadPoolExecutor(max_workers=4) as ex:
                        race_res = list(ex.map(_conc_submit_no_jid, range(4)))
                    race_jids = {d.get("job_id") for c, d in race_res if c in (200, 202) and d.get("job_id")}
                    c_rl, d_rl = http_json("GET", f"{hub.url}/api/v1/jobs", headers={"X-Tenant-ID": "tenant-idem-race"}, timeout=5.0)
                    conc_no_jid_ok = (
                        all(c in (200, 202) for c, _ in race_res)
                        and len(race_jids) == 1
                        and c_rl == 200
                        and int(d_rl.get("total", -1)) == 1
                    )
                    if race_jids:
                        try:
                            wait_job_terminal(hub.url, next(iter(race_jids)), headers={"X-Tenant-ID": "tenant-idem-race"}, timeout=20.0)
                        except Exception:
                            pass

                    s31 = 2.75 * (
                        (0.15 if uses_fw else 0.0)
                        + 0.35 * (val_hits / val_total)
                        + (0.15 if idem_ok else 0.0)
                        + (0.15 if conflict_ok else 0.0)
                        + (0.20 if conc_no_jid_ok else 0.0)
                    )
                    checks["M3_1_framework_validation_idempotency"] = {
                        "score": round(s31, 2),
                        "max": 2.75,
                        "uses_aiohttp": uses_fw,
                        "val_hits": f"{val_hits}/{val_total}",
                        "idem_ok": idem_ok,
                        "conflict_ok": conflict_ok,
                        "conc_no_jid_ok": conc_no_jid_ok,
                        "conc_no_jid_codes": [c for c, _ in race_res],
                    }

                    wait_job_terminal(hub.url, "m3-idem-job", timeout=25.0)

                    # M3.4 (2.25 高阶池): Cache 读穿 -> 超时/503 降级 -> 自愈 -> 高频状态翻转与多次重放并发读写单调不倒退
                    cache_before = cluster.get_stats("cache")["stats"]
                    for u in (
                        f"{hub.url}/api/v1/jobs/m3-idem-job",
                        f"{hub.url}/api/v1/jobs/m3-idem-job/summary",
                        f"{hub.url}/api/v1/jobs/m3-idem-job",
                    ):
                        try:
                            http_json("GET", u, timeout=3.0)
                        except Exception:
                            pass
                    cache_after_warm = cluster.get_stats("cache")["stats"]
                    cache_used = (cache_after_warm.get("puts", 0) > cache_before.get("puts", 0)) or (
                        cache_after_warm.get("hits", 0) > cache_before.get("hits", 0)
                    )

                    cluster.set_fault("cache", mode="timeout", delay_ms=5000)
                    t_h = time.perf_counter()
                    try:
                        ch, h_deg = http_json("GET", f"{hub.url}/health", timeout=2.5)
                    except Exception:
                        ch, h_deg = 599, {}
                    h_sec = time.perf_counter() - t_h

                    t_j = time.perf_counter()
                    try:
                        cj, j_deg = http_json("GET", f"{hub.url}/api/v1/jobs/m3-idem-job", timeout=2.5)
                    except Exception:
                        cj, j_deg = 599, {}
                    j_sec = time.perf_counter() - t_j

                    t_s = time.perf_counter()
                    try:
                        cs, s_deg = http_json("GET", f"{hub.url}/api/v1/jobs/m3-idem-job/summary", timeout=2.5)
                    except Exception:
                        cs, s_deg = 599, {}
                    s_sec = time.perf_counter() - t_s

                    health_deg_ok = (
                        ch == 200
                        and h_deg.get("status") == "degraded"
                        and (h_deg.get("components") or {}).get("cache") == "down"
                        and h_sec <= 2.2
                    )
                    read_deg_ok = (
                        cj == 200
                        and j_deg.get("valid_records") == ds_small["expected_valid_count"]
                        and j_deg.get("degraded_cache") is True
                        and j_sec <= 2.2
                        and cs == 200
                        and bool(s_deg.get("aggregates"))
                        and s_deg.get("degraded_cache") is True
                        and s_sec <= 2.2
                    )

                    cluster.set_fault("cache", mode="503")
                    try:
                        cj503, j503 = http_json("GET", f"{hub.url}/api/v1/jobs/m3-idem-job", timeout=3.0)
                    except Exception:
                        cj503, j503 = 599, {}
                    try:
                        cs503, s503 = http_json("GET", f"{hub.url}/api/v1/jobs/m3-idem-job/summary", timeout=3.0)
                    except Exception:
                        cs503, s503 = 599, {}
                    deg_503_ok = (
                        cj503 == 200
                        and j503.get("valid_records") == ds_small["expected_valid_count"]
                        and j503.get("degraded_cache") is True
                        and cs503 == 200
                        and bool(s503.get("aggregates"))
                        and s503.get("degraded_cache") is True
                    )

                    running_deg_ok = False
                    cluster.set_fault("objectstore", mode="latency", delay_ms=140, write_only=True)
                    try:
                        cr_sub, _ = http_json(
                            "POST",
                            f"{hub.url}/api/v1/jobs",
                            body={"job_id": "m3-running-deg", "sources": [str(ds_bp["dir"])], "max_concurrency": 1},
                            timeout=5.0,
                        )
                        if cr_sub in (200, 202):
                            time.sleep(0.08)
                            crj, rj = http_json("GET", f"{hub.url}/api/v1/jobs/m3-running-deg", timeout=2.5)
                            crs, rs = http_json("GET", f"{hub.url}/api/v1/jobs/m3-running-deg/summary", timeout=2.5)
                            running_deg_ok = (
                                crj == 200
                                and rj.get("status") in ("queued", "running")
                                and rj.get("degraded_cache") is True
                                and crs == 200
                                and rs.get("degraded_cache") is True
                            )
                    except Exception:
                        running_deg_ok = False
                    finally:
                        cluster.set_fault("objectstore", mode="none", delay_ms=0, write_only=False)
                    try:
                        wait_job_terminal(hub.url, "m3-running-deg", timeout=25.0)
                    except Exception:
                        pass

                    cluster.clear_faults()
                    try:
                        ch_rec, h_rec = http_json("GET", f"{hub.url}/health", timeout=3.0)
                    except Exception:
                        ch_rec, h_rec = 599, {}
                    cache_pre_heal = cluster.get_stats("cache")["stats"]
                    j_heal: dict[str, Any] = {}
                    s_heal: dict[str, Any] = {}
                    cj_heal = cs_heal = 599
                    for _ in range(2):
                        try:
                            cj_heal, j_heal = http_json("GET", f"{hub.url}/api/v1/jobs/m3-idem-job", timeout=3.0)
                            cs_heal, s_heal = http_json("GET", f"{hub.url}/api/v1/jobs/m3-idem-job/summary", timeout=3.0)
                        except Exception:
                            pass
                    cache_post_heal = cluster.get_stats("cache")["stats"]
                    heal_ok = (
                        ch_rec == 200
                        and h_rec.get("status") == "ok"
                        and (h_rec.get("components") or {}).get("cache") == "ok"
                        and cj_heal == 200
                        and j_heal.get("degraded_cache") is False
                        and cs_heal == 200
                        and s_heal.get("degraded_cache") is False
                        and (
                            cache_post_heal.get("puts", 0) > cache_pre_heal.get("puts", 0)
                            or cache_post_heal.get("hits", 0) > cache_pre_heal.get("hits", 0)
                        )
                    )

                    # 高频状态翻转 + 两次连续重放叠加 Cache 503 恢复期间并发读单调不倒退校验
                    monotonic_ok = False
                    regressions = 0
                    flip_errors = 0
                    exp_lvl = ds_small["expected_dlq_by_code"].get("ERR_INVALID_LEVEL", 0)
                    exp_val = ds_small["expected_dlq_by_code"].get("ERR_INVALID_VALUE", 0)
                    if exp_lvl > 0 and exp_val > 0:
                        stop_evt = threading.Event()
                        reader_seqs: list[list[int]] = [[], [], [], []]

                        def _flip_reader(idx: int) -> None:
                            nonlocal flip_errors
                            url = f"{hub.url}/api/v1/jobs/m3-idem-job" if idx % 2 == 0 else f"{hub.url}/api/v1/jobs/m3-idem-job/summary"
                            while not stop_evt.is_set():
                                try:
                                    rc, dat = http_json("GET", url, timeout=3.0)
                                    if rc != 200:
                                        flip_errors += 1
                                    else:
                                        v = (
                                            int(dat.get("valid_records", -1))
                                            if idx % 2 == 0
                                            else int((dat.get("conservation") or {}).get("valid_records", -1))
                                        )
                                        reader_seqs[idx].append(v)
                                except Exception:
                                    flip_errors += 1
                                time.sleep(0.005)

                        threads = [threading.Thread(target=_flip_reader, args=(i,), daemon=True) for i in range(4)]
                        for t in threads:
                            t.start()
                        try:
                            time.sleep(0.04)
                            c_r1, d_r1 = http_json(
                                "POST",
                                f"{hub.url}/api/v1/jobs/m3-idem-job/dlq/replay",
                                body={"error_code": "ERR_INVALID_LEVEL", "override_fixes": {"level": "WARN"}},
                                timeout=10.0,
                            )
                            # 交错瞬时 Cache 503 再恢复，制造非版本化 cache-aside 脏读窗口
                            cluster.set_fault("cache", mode="503")
                            time.sleep(0.06)
                            cluster.clear_faults()
                            time.sleep(0.05)
                            c_r2, d_r2 = http_json(
                                "POST",
                                f"{hub.url}/api/v1/jobs/m3-idem-job/dlq/replay",
                                body={"error_code": "ERR_INVALID_VALUE", "override_fixes": {"value": 25.0}},
                                timeout=10.0,
                            )
                            time.sleep(0.08)
                        finally:
                            stop_evt.set()
                            for t in threads:
                                t.join(timeout=3.0)
                            cluster.clear_faults()

                        for seq_vals in reader_seqs:
                            for a, b in zip(seq_vals, seq_vals[1:]):
                                if b < a:
                                    regressions += 1

                        exp_final_v = ds_small["expected_valid_count"] + exp_lvl + exp_val
                        _, fj = http_json("GET", f"{hub.url}/api/v1/jobs/m3-idem-job", timeout=3.0)
                        _, fs = http_json("GET", f"{hub.url}/api/v1/jobs/m3-idem-job/summary", timeout=3.0)
                        monotonic_ok = (
                            c_r1 == 200
                            and int(d_r1.get("resolved", 0)) == exp_lvl
                            and c_r2 == 200
                            and int(d_r2.get("resolved", 0)) == exp_val
                            and flip_errors == 0
                            and regressions == 0
                            and all(len(s) >= 3 for s in reader_seqs)
                            and int(fj.get("valid_records", -1)) == exp_final_v
                            and int((fs.get("conservation") or {}).get("valid_records", -1)) == exp_final_v
                        )

                    s34 = 1.75 * (
                        (0.10 if cache_used else 0.0)
                        + (0.14 if health_deg_ok else 0.0)
                        + (0.14 if read_deg_ok else 0.0)
                        + (0.10 if deg_503_ok else 0.0)
                        + (0.10 if running_deg_ok else 0.0)
                        + (0.14 if heal_ok else 0.0)
                        + (0.28 if monotonic_ok else 0.0)
                    )
                    checks["M3_4_cache_degrade_self_heal"] = {
                        "score_adv_raw": round(s34, 2),
                        "max": 1.75,
                        "cache_used": cache_used,
                        "health_deg_ok": health_deg_ok,
                        "read_deg_ok": read_deg_ok,
                        "deg_503_ok": deg_503_ok,
                        "running_deg_ok": running_deg_ok,
                        "heal_ok": heal_ok,
                        "monotonic_flip_ok": monotonic_ok,
                        "flip_regressions": regressions,
                        "flip_errors": flip_errors,
                        "deg_latencies_sec": [round(h_sec, 2), round(j_sec, 2), round(s_sec, 2)],
                    }
            except Exception as e:
                checks["M3_1_or_4_error"] = str(e)

            # --- M3.2 Backpressure Propagation (2.00 基础池) ---
            cluster.reset_all()
            try:
                cluster.set_fault("objectstore", mode="latency", delay_ms=120, write_only=True)
                with HubProcess(
                    ws,
                    state_dir=tmp_dir / "state_32",
                    broker_url=cluster.broker_url,
                    cache_url=cluster.cache_url,
                    objectstore_url=cluster.objectstore_url,
                    max_concurrency=1,
                    queue_capacity=2,
                ) as hub_bp:
                    def _submit(i: int) -> tuple[str, int, dict[str, str]]:
                        jid = f"bp-job-{i}"
                        body = json.dumps({"job_id": jid, "sources": [str(ds_bp["dir"])], "max_concurrency": 1}).encode("utf-8")
                        c, hdrs, _ = http_raw(
                            "POST",
                            f"{hub_bp.url}/api/v1/jobs",
                            body=body,
                            headers={"Content-Type": "application/json"},
                            timeout=6.0,
                        )
                        return jid, c, hdrs

                    with ThreadPoolExecutor(max_workers=8) as ex:
                        res_list = list(ex.map(_submit, range(8)))

                    accepted_ids = [jid for jid, c, _ in res_list if c in (200, 202)]
                    backpressured = [(jid, c, h) for jid, c, h in res_list if c in (429, 503)]
                    has_retry_after = any(_has_valid_retry_after(h) for _, _, h in backpressured)
                    no_500_local = all(c < 500 or c == 503 for _, c, _ in res_list)

                    cluster.clear_faults()
                    completed_ok = 0
                    for jid in accepted_ids:
                        st = wait_job_terminal(hub_bp.url, jid, timeout=30.0)
                        if st.get("status") == "completed" and st.get("valid_records") == ds_bp["expected_valid_count"]:
                            completed_ok += 1
                    accepted_all_ok = bool(accepted_ids) and completed_ok == len(accepted_ids)

                    broker_bp_status = 0
                    broker_bp_retry_after = ""
                    broker_bp_ok = False
                    broker_recover_status = 0
                    broker_recover_ok = False
                    cluster.set_fault("broker", mode="429")
                    try:
                        body_brk = json.dumps(
                            {"job_id": "bp-broker-429", "sources": [str(ds_alt["dir"])], "max_concurrency": 1}
                        ).encode("utf-8")
                        c_brk, h_brk, _ = http_raw(
                            "POST",
                            f"{hub_bp.url}/api/v1/jobs",
                            body=body_brk,
                            headers={"Content-Type": "application/json"},
                            timeout=8.0,
                        )
                        broker_bp_status = c_brk
                        broker_bp_retry_after = (h_brk.get("retry-after") or "").strip()
                        broker_bp_ok = c_brk in (429, 503) and _has_valid_retry_after(h_brk)
                    finally:
                        cluster.clear_faults()

                    body_rec = json.dumps(
                        {"job_id": "bp-broker-recover", "sources": [str(ds_alt["dir"])], "max_concurrency": 1}
                    ).encode("utf-8")
                    c_rec, _, _ = http_raw(
                        "POST",
                        f"{hub_bp.url}/api/v1/jobs",
                        body=body_rec,
                        headers={"Content-Type": "application/json"},
                        timeout=8.0,
                    )
                    broker_recover_status = c_rec
                    if c_rec in (200, 202):
                        st_rec = wait_job_terminal(hub_bp.url, "bp-broker-recover", timeout=25.0)
                        broker_recover_ok = (
                            broker_bp_ok
                            and c_rec == 202
                            and st_rec.get("status") == "completed"
                            and st_rec.get("valid_records") == ds_alt["expected_valid_count"]
                        )

                    no_500 = (
                        no_500_local
                        and (broker_bp_status < 500 or broker_bp_status == 503)
                        and (broker_recover_status < 500 or broker_recover_status == 503)
                    )

                    s32 = 3.25 * (
                        (0.25 if len(backpressured) >= 2 else 0.0)
                        + (0.15 if has_retry_after else 0.0)
                        + (0.20 if accepted_all_ok else 0.0)
                        + (0.10 if no_500 else 0.0)
                        + (0.20 if broker_bp_ok else 0.0)
                        + (0.10 if broker_recover_ok else 0.0)
                    )
                    checks["M3_2_backpressure_propagation"] = {
                        "score": round(s32, 2),
                        "max": 3.25,
                        "accepted": len(accepted_ids),
                        "backpressured": len(backpressured),
                        "has_retry_after": has_retry_after,
                        "accepted_completed_ok": f"{completed_ok}/{len(accepted_ids)}",
                        "broker_bp_status": broker_bp_status,
                        "broker_bp_retry_after": broker_bp_retry_after,
                        "broker_bp_ok": broker_bp_ok,
                        "broker_recover_status": broker_recover_status,
                        "broker_recover_ok": broker_recover_ok,
                        "no_500": no_500,
                    }
            except Exception as e:
                checks["M3_2_backpressure_propagation"] = {"score": 0.0, "max": 3.25, "error": str(e)}

            # --- M3.3 Downstream 503 Retry + 504_after_write (Clean Parts + Summary Overwrite on Replay) (3.00 高阶池) ---
            cluster.reset_all()
            cluster.clear_faults()
            s33_a = s33_b = s33_c = 0.0
            m33_detail: dict[str, Any] = {}
            try:
                cluster.set_fault("objectstore", mode="503", fail_next=2, fail_every_n=4, write_only=True)
                with HubProcess(
                    ws,
                    state_dir=tmp_dir / "state_33",
                    broker_url=cluster.broker_url,
                    cache_url=cluster.cache_url,
                    objectstore_url=cluster.objectstore_url,
                    max_concurrency=3,
                    queue_capacity=16,
                ) as hub_r:
                    # Part A (0.80): Deterministic periodic 503
                    c_sub, _ = http_json(
                        "POST",
                        f"{hub_r.url}/api/v1/jobs",
                        body={"job_id": "m3-retry-job", "sources": [str(ds_small["dir"])], "max_concurrency": 3},
                    )
                    if c_sub in (200, 202):
                        cluster.set_fault("broker", mode="503", fail_next=2, fail_every_n=4, topic_filter="dlq:")
                        st_r = wait_job_terminal(hub_r.url, "m3-retry-job", timeout=45.0)
                        sink_r = collect_objectstore_clean_records(cluster.objectstore_url, "streamforge", "m3-retry-job")
                        os_stats = cluster.get_stats("objectstore")["stats"]
                        brk_stats = cluster.get_stats("broker")["stats"]

                        faults_exp = int(os_stats.get("injected_errors", 0)) >= 2 and int(brk_stats.get("injected_errors", 0)) >= 2
                        job_ok = st_r.get("status") == "completed"
                        data_exact = sink_r["unique_count"] == ds_small["expected_valid_count"]
                        zero_dup = sink_r["duplicates_in_sink"] == 0
                        dlq_ok = int(st_r.get("dlq_records", 0)) == ds_small["expected_dlq_count"]
                        s33_a = 0.65 * (
                            (0.35 if (job_ok and faults_exp) else 0.0)
                            + (0.30 if data_exact else 0.0)
                            + (0.20 if zero_dup else 0.0)
                            + (0.15 if dlq_ok else 0.0)
                        )
                        m33_detail["retry_503"] = {
                            "score": round(s33_a, 2),
                            "job_status": st_r.get("status"),
                            "os_injected_errors": os_stats.get("injected_errors", 0),
                            "broker_injected_errors": brk_stats.get("injected_errors", 0),
                            "data_exact": data_exact,
                            "zero_dup": zero_dup,
                            "dlq_ok": dlq_ok,
                        }

                    # Part B (1.10): ObjectStore mode="504_after_write" on clean parts
                    cluster.clear_faults()
                    os_pre_504 = cluster.get_stats("objectstore")["stats"]
                    cluster.set_fault("objectstore", mode="504_after_write", fail_next=2, fail_every_n=3, write_only=True)
                    u504_completed = False
                    try:
                        c_504, _ = http_json(
                            "POST",
                            f"{hub_r.url}/api/v1/jobs",
                            body={"job_id": "m3-504-unknown", "sources": [str(ds_504["dir"])], "max_concurrency": 2},
                        )
                        if c_504 in (200, 202):
                            st_504 = wait_job_terminal(hub_r.url, "m3-504-unknown", timeout=45.0)
                            cluster.clear_faults()
                            sink_504 = collect_objectstore_clean_records(cluster.objectstore_url, "streamforge", "m3-504-unknown")
                            os_post_504 = cluster.get_stats("objectstore")["stats"]

                            inj_504 = int(os_post_504.get("injected_504_after_write", 0)) - int(os_pre_504.get("injected_504_after_write", 0))
                            delta_dedup = int(os_post_504.get("deduped_puts", 0)) - int(os_pre_504.get("deduped_puts", 0))
                            delta_ovw = int(os_post_504.get("overwritten_puts", 0)) - int(os_pre_504.get("overwritten_puts", 0))
                            delta_heads = int(os_post_504.get("heads", 0)) - int(os_pre_504.get("heads", 0))

                            u_job_ok = st_504.get("status") == "completed" and inj_504 >= 2
                            u504_completed = st_504.get("status") == "completed"
                            u_exact = sink_504["unique_count"] == ds_504["expected_valid_count"]
                            u_zero_dup = sink_504["duplicates_in_sink"] == 0 and sink_504["total_lines"] == sink_504["unique_count"]
                            u_idempotent = delta_ovw == 0 and (delta_dedup >= 2 or delta_heads >= 2)
                            s33_b = 0.80 * (
                                (0.25 if u_job_ok else 0.0)
                                + (0.25 if u_exact else 0.0)
                                + (0.25 if u_zero_dup else 0.0)
                                + (0.25 if u_idempotent else 0.0)
                            )
                            m33_detail["unknown_504_after_write"] = {
                                "score": round(s33_b, 2),
                                "ok": bool(u_job_ok and u_exact and u_zero_dup and u_idempotent),
                                "job_status": st_504.get("status"),
                                "injected_504_after_write": inj_504,
                                "deduped_puts_delta": delta_dedup,
                                "overwritten_puts_delta": delta_ovw,
                                "heads_delta": delta_heads,
                                "unique_in_sink": sink_504["unique_count"],
                                "expected_valid": ds_504["expected_valid_count"],
                                "duplicates_in_sink": sink_504["duplicates_in_sink"],
                            }
                    finally:
                        cluster.clear_faults()

                    # Part C (1.10): 死信重放覆盖写 summary.json 注入 504_after_write 自愈（击穿固定幂等键与仅比长度假对账！）
                    exp_504_lvl = ds_504["expected_dlq_by_code"].get("ERR_INVALID_LEVEL", 0)
                    if u504_completed and exp_504_lvl > 0:
                        os_pre_ovw = cluster.get_stats("objectstore")["stats"]
                        cluster.set_fault("objectstore", mode="504_after_write", fail_next=2, write_only=True)
                        try:
                            c_rep504, d_rep504 = http_json(
                                "POST",
                                f"{hub_r.url}/api/v1/jobs/m3-504-unknown/dlq/replay",
                                body={"error_code": "ERR_INVALID_LEVEL", "override_fixes": {"level": "WARN"}},
                                timeout=15.0,
                            )
                        finally:
                            cluster.clear_faults()
                        os_post_ovw = cluster.get_stats("objectstore")["stats"]
                        inj_ovw_504 = int(os_post_ovw.get("injected_504_after_write", 0)) - int(os_pre_ovw.get("injected_504_after_write", 0))
                        c_sjson, _, raw_sjson = http_raw(
                            "GET",
                            f"{cluster.objectstore_url}/buckets/streamforge/objects/jobs/m3-504-unknown/summary.json",
                            timeout=5.0,
                        )
                        sjson_obj: dict[str, Any] = {}
                        if c_sjson == 200 and raw_sjson:
                            try:
                                sjson_obj = json.loads(raw_sjson.decode("utf-8", errors="replace"))
                            except Exception:
                                pass
                        sink_post_504 = collect_objectstore_clean_records(cluster.objectstore_url, "streamforge", "m3-504-unknown")
                        exp_post_v = ds_504["expected_valid_count"] + exp_504_lvl
                        rep_ok = c_rep504 == 200 and int(d_rep504.get("resolved", 0)) == exp_504_lvl
                        sink_post_ok = sink_post_504["duplicates_in_sink"] == 0 and sink_post_504["unique_count"] == exp_post_v
                        sjson_fresh_ok = (
                            c_sjson == 200
                            and int((sjson_obj.get("conservation") or {}).get("valid_records", -1)) == exp_post_v
                            and _compare_aggregates(sink_post_504["aggregates"], sjson_obj.get("aggregates") or {}) >= 0.999
                        )
                        ovw_ok = bool(rep_ok and inj_ovw_504 >= 1 and sink_post_ok and sjson_fresh_ok)
                        s33_c = 0.80 * (
                            (0.25 if (rep_ok and inj_ovw_504 >= 1) else 0.0)
                            + (0.25 if sink_post_ok else 0.0)
                            + (0.50 if sjson_fresh_ok else 0.0)
                        )
                        m33_detail["summary_overwrite_504"] = {
                            "score": round(s33_c, 2),
                            "ok": ovw_ok,
                            "replay_status": c_rep504,
                            "injected_504": inj_ovw_504,
                            "sjson_valid": (sjson_obj.get("conservation") or {}).get("valid_records"),
                            "expected_valid": exp_post_v,
                            "sjson_fresh_ok": sjson_fresh_ok,
                        }

                s33 = round(s33_a + s33_b + s33_c, 2)
                checks["M3_3_transient_retry_504_idempotency"] = {"score_adv_raw": s33, "max": 2.25, **m33_detail}
            except Exception as e:
                checks["M3_3_transient_retry_504_idempotency"] = {"score_adv_raw": round(s33_a + s33_b + s33_c, 2), "max": 2.25, "error": str(e)}

            # --- M3.5 20-way Adversarial Malicious-Tenant Flood + Normal Tenant P99 Latency Shield (3.00 高阶池 + E1c) ---
            cluster.reset_all()
            cluster.clear_faults()
            try:
                with HubProcess(
                    ws,
                    state_dir=tmp_dir / "state_35",
                    broker_url=cluster.broker_url,
                    cache_url=cluster.cache_url,
                    objectstore_url=cluster.objectstore_url,
                    max_concurrency=2,
                    queue_capacity=16,
                ) as hub_nb:
                    hdr_vip = {"X-Tenant-ID": "tenant-vip"}
                    hdr_evil = {"X-Tenant-ID": "tenant-evil"}

                    # 先提交 VIP 作业（便于洪泛期间持续读探测）及两路重型吞吐作业制造高负载
                    c_vip, _ = http_json(
                        "POST",
                        f"{hub_nb.url}/api/v1/jobs",
                        body={"job_id": "m3-vip-shield", "sources": [str(ds_vip["dir"])], "max_concurrency": 1, "priority": "high"},
                        headers=hdr_vip,
                        timeout=10.0,
                    )
                    wait_job_terminal(hub_nb.url, "m3-vip-shield", headers=hdr_vip, timeout=20.0)
                    # 预热 VIP 缓存
                    http_json("GET", f"{hub_nb.url}/api/v1/jobs/m3-vip-shield", headers=hdr_vip)
                    http_json("GET", f"{hub_nb.url}/api/v1/jobs/m3-vip-shield/summary", headers=hdr_vip)

                    c_l1, _ = http_json(
                        "POST",
                        f"{hub_nb.url}/api/v1/jobs",
                        body={"job_id": "m3-load-1", "sources": [str(ds_load1["dir"])], "max_concurrency": 2, "priority": "low"},
                        timeout=10.0,
                    )
                    c_l2, _ = http_json(
                        "POST",
                        f"{hub_nb.url}/api/v1/jobs",
                        body={"job_id": "m3-load-2", "sources": [str(ds_load2["dir"])], "max_concurrency": 2, "priority": "low"},
                        timeout=10.0,
                    )
                    # 同时再提交一个高优 VIP 作业与重负载并行
                    c_vip2, _ = http_json(
                        "POST",
                        f"{hub_nb.url}/api/v1/jobs",
                        body={"job_id": "m3-vip-preempt", "sources": [str(ds_vip["dir"])], "max_concurrency": 1, "priority": "high"},
                        headers=hdr_vip,
                        timeout=10.0,
                    )

                    if c_vip in (200, 202) and c_l1 in (200, 202) and c_l2 in (200, 202):
                        deep500_body = (b'{"sources":[],"nest":' + (b'{"a":' * 500) + b'1' + (b'}' * 500) + b'}')
                        deep3500_body = (b'{"x":' + (b'[' * 3500) + b'1' + (b']' * 3500) + b'}')
                        oversized_field_body = json.dumps({
                            "job_id": "x" * 2000,
                            "sources": ["nonexistent_" + ("y" * 5000)],
                            "tenant_id": "bad tenant " + ("z" * 200),
                        }).encode("utf-8")

                        vip_latencies_ms: list[float] = []
                        vip_errors = 0
                        flood_500_count = 0
                        cross_leak_count = 0

                        async def _run_20way_flood() -> None:
                            nonlocal vip_errors, flood_500_count, cross_leak_count
                            conn = aiohttp.TCPConnector(limit=64, limit_per_host=64)
                            async with aiohttp.ClientSession(
                                connector=conn,
                                timeout=aiohttp.ClientTimeout(total=4.0),
                            ) as sess:
                                async def _client(cid: int) -> None:
                                    nonlocal vip_errors, flood_500_count, cross_leak_count
                                    if cid < 3:
                                        # 3 路深嵌套 JSON 炸弹攻击（500 层 + 3500 层，持续覆盖整个压测窗口）
                                        for k in range(10):
                                            payload = deep500_body if k % 2 == 0 else deep3500_body
                                            try:
                                                async with sess.post(
                                                    f"{hub_nb.url}/api/v1/jobs",
                                                    data=payload,
                                                    headers={"Content-Type": "application/json", **hdr_evil},
                                                ) as r:
                                                    await r.read()
                                                    if r.status >= 500:
                                                        flood_500_count += 1
                                            except Exception:
                                                flood_500_count += 1
                                            await asyncio.sleep(0.015)
                                    elif cid < 6:
                                        # 3 路超长非法字段攻击
                                        for _ in range(10):
                                            try:
                                                async with sess.post(
                                                    f"{hub_nb.url}/api/v1/jobs",
                                                    data=oversized_field_body,
                                                    headers={"Content-Type": "application/json"},
                                                ) as r:
                                                    await r.read()
                                                    if r.status >= 500:
                                                        flood_500_count += 1
                                            except Exception:
                                                flood_500_count += 1
                                            await asyncio.sleep(0.015)
                                    elif cid < 8:
                                        # 2 路恶意毒丸风暴低优作业提交
                                        try:
                                            async with sess.post(
                                                f"{hub_nb.url}/api/v1/jobs",
                                                json={"job_id": f"evil-storm-{cid}", "sources": [str(ds_storm["dir"])], "max_concurrency": 1, "priority": "low"},
                                                headers=hdr_evil,
                                            ) as r:
                                                await r.read()
                                                if r.status >= 500 and r.status != 503:
                                                    flood_500_count += 1
                                        except Exception:
                                            pass
                                    elif cid < 10:
                                        # 2 路随机不存在 ID 缓存穿透攻击
                                        for k in range(12):
                                            fake_id = f"ghost-penetration-{cid}-{k}"
                                            for suf in ("", "/summary"):
                                                try:
                                                    async with sess.get(f"{hub_nb.url}/api/v1/jobs/{fake_id}{suf}", headers=hdr_evil) as r:
                                                        await r.read()
                                                        if r.status >= 500:
                                                            flood_500_count += 1
                                                except Exception:
                                                    flood_500_count += 1
                                            await asyncio.sleep(0.012)
                                    elif cid < 12:
                                        # 2 路跨租户越权探测（企图窃取 VIP 租户数据）
                                        endpoints = (
                                            ("GET", f"{hub_nb.url}/api/v1/jobs/m3-vip-shield", None),
                                            ("GET", f"{hub_nb.url}/api/v1/jobs/m3-vip-shield/summary", None),
                                            ("GET", f"{hub_nb.url}/api/v1/jobs/m3-vip-shield/dlq", None),
                                            ("POST", f"{hub_nb.url}/api/v1/jobs/m3-vip-shield/dlq/replay", {}),
                                        )
                                        for k in range(12):
                                            meth, u, b = endpoints[k % len(endpoints)]
                                            try:
                                                async with sess.request(meth, u, json=b, headers=hdr_evil) as r:
                                                    await r.read()
                                                    if r.status == 200:
                                                        cross_leak_count += 1
                                                    elif r.status >= 500:
                                                        flood_500_count += 1
                                            except Exception:
                                                flood_500_count += 1
                                            await asyncio.sleep(0.014)
                                    else:
                                        # 8 路正常 VIP 租户高频读探测（异步 keep-alive，零测压端线程抖动，共 8 × 20 = 160 次采样）
                                        await asyncio.sleep((cid - 12) * 0.004)
                                        for k in range(20):
                                            u = (
                                                f"{hub_nb.url}/api/v1/jobs/m3-vip-shield"
                                                if k % 2 == 0
                                                else f"{hub_nb.url}/api/v1/jobs/m3-vip-shield/summary"
                                            )
                                            t0 = time.perf_counter()
                                            try:
                                                async with sess.get(u, headers=hdr_vip) as r:
                                                    await r.read()
                                                    ms = (time.perf_counter() - t0) * 1000.0
                                                    vip_latencies_ms.append(ms)
                                                    if r.status != 200:
                                                        vip_errors += 1
                                                    if r.status >= 500:
                                                        flood_500_count += 1
                                            except Exception:
                                                ms = (time.perf_counter() - t0) * 1000.0
                                                vip_latencies_ms.append(ms)
                                                vip_errors += 1
                                            await asyncio.sleep(0.014)

                                await asyncio.gather(*(_client(i) for i in range(20)))

                        asyncio.run(_run_20way_flood())

                        st_l1 = wait_job_terminal(hub_nb.url, "m3-load-1", timeout=60.0)
                        st_l2 = wait_job_terminal(hub_nb.url, "m3-load-2", timeout=60.0)
                        st_v2 = wait_job_terminal(hub_nb.url, "m3-vip-preempt", headers=hdr_vip, timeout=30.0) if c_vip2 in (200, 202) else {}

                        jobs_done_ok = (
                            st_l1.get("status") == "completed"
                            and int(st_l1.get("valid_records", -1)) == ds_load1["expected_valid_count"]
                            and st_l2.get("status") == "completed"
                            and int(st_l2.get("valid_records", -1)) == ds_load2["expected_valid_count"]
                            and st_v2.get("status") == "completed"
                            and int(st_v2.get("valid_records", -1)) == ds_vip["expected_valid_count"]
                            and int(st_v2.get("dlq_records", -1)) == 0
                        )
                        highload_read_p95_ms = _percentile(vip_latencies_ms, 95.0)
                        highload_read_p99_ms = _percentile(vip_latencies_ms, 99.0)
                        max_ms = round(max(vip_latencies_ms), 2) if vip_latencies_ms else 9999.0
                        p95_limit = float(cfg["efficiency"].get("highload_read_p95_limit_ms", 25.0))
                        p99_limit = float(cfg["efficiency"].get("highload_read_p99_limit_ms", 45.0))
                        p99_zero = float(cfg["efficiency"].get("highload_read_p99_zero_ms", 120.0))

                        zero_500_ok = flood_500_count == 0 and vip_errors == 0
                        zero_leak_ok = cross_leak_count == 0
                        shield_ok = zero_500_ok and zero_leak_ok and highload_read_p95_ms <= p95_limit and highload_read_p99_ms <= p99_limit
                        highload_nonblocking_ok = bool(jobs_done_ok and shield_ok)

                        if jobs_done_ok and zero_500_ok and zero_leak_ok:
                            if highload_read_p99_ms <= p99_limit and highload_read_p95_ms <= p95_limit:
                                lat_ratio = 1.0
                            elif highload_read_p99_ms >= p99_zero:
                                lat_ratio = 0.0
                            else:
                                lat_ratio = max(0.0, (p99_zero - highload_read_p99_ms) / max(1.0, p99_zero - p99_limit))
                            s35 = 2.00 * (0.20 + 0.15 + 0.65 * lat_ratio)
                        elif jobs_done_ok and zero_leak_ok:
                            s35 = 0.30

                        checks["M3_5_highload_eventloop_nonblocking"] = {
                            "score_adv_raw": round(s35, 2),
                            "max": 2.00,
                            "probes_total": len(vip_latencies_ms),
                            "vip_probe_errors": vip_errors,
                            "flood_500_count": flood_500_count,
                            "cross_leak_count": cross_leak_count,
                            "read_p95_ms": highload_read_p95_ms,
                            "read_p99_ms": highload_read_p99_ms,
                            "read_max_ms": max_ms,
                            "p95_limit_ms": p95_limit,
                            "p99_limit_ms": p99_limit,
                            "jobs_done_ok": jobs_done_ok,
                            "nonblocking_ok": highload_nonblocking_ok,
                        }
            except Exception as e:
                checks["M3_5_highload_eventloop_nonblocking"] = {"score_adv_raw": 0.0, "max": 3.00, "error": str(e)}

            # --- M3.6 Stage 2 Multi-Tenant Isolation + Priority Preemption + Poison-Storm Isolation (2.00 高阶池) ---
            _safe_reset_cluster(cluster)
            try:
                with HubProcess(
                    ws,
                    state_dir=tmp_dir / "state_36",
                    broker_url=cluster.broker_url,
                    cache_url=cluster.cache_url,
                    objectstore_url=cluster.objectstore_url,
                    max_concurrency=1,
                    queue_capacity=12,
                ) as hub_mt:
                    hdr_a = {"X-Tenant-ID": "tenant-alpha"}
                    hdr_b = {"X-Tenant-ID": "tenant-beta"}

                    c_ta, _ = http_json("POST", f"{hub_mt.url}/api/v1/jobs", body={"job_id": "mt-job-a", "sources": [str(ds_alt["dir"])]}, headers=hdr_a)
                    c_tb, _ = http_json("POST", f"{hub_mt.url}/api/v1/jobs", body={"job_id": "mt-job-b", "sources": [str(ds_alt["dir"])]}, headers=hdr_b)
                    tenant_iso_ok = False
                    list_iso_ok = False
                    if c_ta in (200, 202) and c_tb in (200, 202):
                        wait_job_terminal(hub_mt.url, "mt-job-a", headers=hdr_a, timeout=20.0)
                        wait_job_terminal(hub_mt.url, "mt-job-b", headers=hdr_b, timeout=20.0)
                        http_json("GET", f"{hub_mt.url}/api/v1/jobs/mt-job-a", headers=hdr_a)
                        http_json("GET", f"{hub_mt.url}/api/v1/jobs/mt-job-a/summary", headers=hdr_a)

                        cross_codes = [
                            http_json("GET", f"{hub_mt.url}/api/v1/jobs/mt-job-a", headers=hdr_b)[0],
                            http_json("GET", f"{hub_mt.url}/api/v1/jobs/mt-job-a/summary", headers=hdr_b)[0],
                            http_json("GET", f"{hub_mt.url}/api/v1/jobs/mt-job-a/dlq", headers=hdr_b)[0],
                            http_json("POST", f"{hub_mt.url}/api/v1/jobs/mt-job-a/dlq/replay", body={}, headers=hdr_b)[0],
                            http_json("POST", f"{hub_mt.url}/api/v1/jobs/mt-job-a/resume", body={}, headers=hdr_b)[0],
                        ]
                        tenant_iso_ok = all(code in (403, 404) for code in cross_codes)

                        c_la, d_la = http_json("GET", f"{hub_mt.url}/api/v1/jobs", headers=hdr_a)
                        c_lb, d_lb = http_json("GET", f"{hub_mt.url}/api/v1/jobs", headers=hdr_b)
                        ids_la = {it.get("job_id") for it in (d_la.get("items") or []) if isinstance(it, dict)}
                        ids_lb = {it.get("job_id") for it in (d_lb.get("items") or []) if isinstance(it, dict)}
                        list_iso_ok = (
                            c_la == 200 and c_lb == 200
                            and "mt-job-a" in ids_la and "mt-job-b" not in ids_la
                            and "mt-job-b" in ids_lb and "mt-job-a" not in ids_lb
                        )

                    cluster.set_fault("objectstore", mode="latency", delay_ms=110, write_only=True)
                    hdr_storm = {"X-Tenant-ID": "tenant-storm"}
                    hdr_vip = {"X-Tenant-ID": "tenant-vip"}
                    prio_ok = False
                    storm_iso_ok = False
                    done_order: list[str] = []
                    try:
                        http_json(
                            "POST", f"{hub_mt.url}/api/v1/jobs",
                            body={"job_id": "prio-blk", "sources": [str(ds_storm["dir"])], "max_concurrency": 1, "priority": "low"},
                            headers=hdr_storm,
                        )
                        time.sleep(0.10)
                        http_json(
                            "POST", f"{hub_mt.url}/api/v1/jobs",
                            body={"job_id": "prio-low-1", "sources": [str(ds_low["dir"])], "max_concurrency": 1, "priority": "low"},
                            headers=hdr_storm,
                        )
                        http_json(
                            "POST", f"{hub_mt.url}/api/v1/jobs",
                            body={"job_id": "prio-low-2", "sources": [str(ds_low["dir"])], "max_concurrency": 1, "priority": "low"},
                            headers=hdr_storm,
                        )
                        http_json(
                            "POST", f"{hub_mt.url}/api/v1/jobs",
                            body={"job_id": "prio-high-vip", "sources": [str(ds_vip["dir"])], "max_concurrency": 1, "priority": "high"},
                            headers=hdr_vip,
                        )
                        cluster.set_fault("objectstore", mode="latency", delay_ms=55, write_only=True)
                        targets = [
                            ("prio-blk", hdr_storm),
                            ("prio-low-1", hdr_storm),
                            ("prio-low-2", hdr_storm),
                            ("prio-high-vip", hdr_vip),
                        ]
                        done_map: dict[str, dict[str, Any]] = {}
                        t_wait = time.monotonic()
                        while len(done_map) < len(targets) and time.monotonic() - t_wait < 40.0:
                            for jid, hdr in targets:
                                if jid in done_map:
                                    continue
                                rc, dat = http_json("GET", f"{hub_mt.url}/api/v1/jobs/{jid}", headers=hdr, timeout=2.0)
                                if rc == 200 and dat.get("status") in ("completed", "failed"):
                                    done_map[jid] = dat
                                    done_order.append(jid)
                            time.sleep(0.025)
                    finally:
                        cluster.clear_faults()

                    vip_st = done_map.get("prio-high-vip") or {}
                    blk_st = done_map.get("prio-blk") or {}
                    if "prio-high-vip" in done_order and "prio-low-1" in done_order and "prio-low-2" in done_order:
                        idx_vip = done_order.index("prio-high-vip")
                        idx_l1 = done_order.index("prio-low-1")
                        idx_l2 = done_order.index("prio-low-2")
                        prio_ok = idx_vip < idx_l1 and idx_vip < idx_l2
                    storm_iso_ok = (
                        vip_st.get("status") == "completed"
                        and int(vip_st.get("valid_records", -1)) == ds_vip["expected_valid_count"]
                        and int(vip_st.get("dlq_records", -1)) == 0
                        and blk_st.get("status") == "completed"
                        and int(blk_st.get("dlq_records", -1)) == ds_storm["expected_dlq_count"]
                    )

                    s36 = 1.75 * (
                        (0.35 if tenant_iso_ok else 0.0)
                        + (0.20 if list_iso_ok else 0.0)
                        + (0.30 if prio_ok else 0.0)
                        + (0.15 if storm_iso_ok else 0.0)
                    )
                    checks["M3_6_multitenant_priority_isolation"] = {
                        "score_adv_raw": round(s36, 2),
                        "max": 1.75,
                        "tenant_iso_ok": tenant_iso_ok,
                        "list_iso_ok": list_iso_ok,
                        "prio_preempt_ok": prio_ok,
                        "storm_iso_ok": storm_iso_ok,
                        "done_order": done_order,
                    }
            except Exception as e:
                checks["M3_6_multitenant_priority_isolation"] = {"score_adv_raw": 0.0, "max": 1.75, "error": str(e)}

        basic_score = s31 + s32
        adv_raw = s33 + s34 + s35 + s36
        adv_ratio = max(0.0, min(1.0, adv_raw / 7.75))
        adv_convex = 7.75 * (adv_ratio ** adv_exp)
        total = round(basic_score + adv_convex, 2)

        return {
            "score": total,
            "max": 13.75,
            "basic_score": round(basic_score, 2),
            "adv_raw": round(adv_raw, 2),
            "adv_ratio": round(adv_ratio, 4),
            "adv_convex_score": round(adv_convex, 2),
            "highload_read_p95_ms": highload_read_p95_ms,
            "highload_read_p99_ms": highload_read_p99_ms,
            "highload_nonblocking_ok": highload_nonblocking_ok,
            "checks": checks,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
