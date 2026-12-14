#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三档两阶段基线全链路自动化验证脚本（tests/verify_baselines.py · xiaonuo-v5.0）。

在完全隔离的临时目录中完整模拟第五代两阶段在线演进与高分段旗舰压分全流程：
  start_run -> 装配 Stage 1 基线 -> smoke_stage1 -> next_stage (归档 snapshots/stage1 + 下发 stage2_pack)
  -> 装配 Stage 2 基线 -> smoke_stage2 -> judge_pack (含 EVOLUTION.md + stage2_changes.diff)
  -> isolation_audit --strict -> timing_audit --strict -> judge_submit (D/20)
  -> finalize (第 1 轮现场全量压测含混沌风暴/20路洪泛/老库在线升级并发重放 + 第 2 轮 v5 双指纹双快照缓存 100% 命中)
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import isolation_audit  # noqa: E402


def _run(cmd: list[str], *, desc: str, timeout: int = 480) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"[{desc}] 失败 (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return proc


def _copy_stage_code(src_stage: Path, ws_dir: Path) -> None:
    shutil.rmtree(ws_dir / "streamforge", ignore_errors=True)
    shutil.rmtree(ws_dir / "cli", ignore_errors=True)
    shutil.copytree(src_stage / "streamforge", ws_dir / "streamforge", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(src_stage / "cli", ws_dir / "cli")
    exp = src_stage / "EXPLANATION.md"
    if exp.is_file():
        shutil.copy2(exp, ws_dir / "EXPLANATION.md")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="sf_verify_v5_"))
    runs_dir = tmp / "runs"
    blind_dir = tmp / "blind"
    blind_maps_dir = tmp / "blind-maps"
    cache_dir = tmp / "objective-cache"
    verdicts_dir = tmp / "verdicts"
    reviews_log = tmp / "reviews.jsonl"
    scores_md = tmp / "scores.md"

    baselines = [
        # (baseline_dir_name, run_name, simulated_e2e_min, (D1, D2, D3), run_smokes)
        ("naive_baseline", "cal-naive", 38.0, (1.5, 1.5, 1.5), False),
        ("mediocre_level5_baseline", "cal-mediocre", 28.0, (3.4, 3.2, 2.9), True),
        ("golden_baseline", "cal-golden", 9.5, (7.7, 6.8, 4.8), True),
    ]

    try:
        base_time = datetime.datetime.now().astimezone() - datetime.timedelta(hours=3)
        pack_ids: dict[str, str] = {}

        for idx, (bname, run_name, dur_min, (d1, d2, d3), check_smoke) in enumerate(baselines):
            t0_dt = base_time + datetime.timedelta(minutes=idx * 45)
            t0_iso = t0_dt.isoformat(timespec="seconds")

            print(f"\n>>> [1/6] 开局并装配 Stage 1 基线：{bname} ({run_name})")
            _run(
                [sys.executable, "tools/start_run.py", "--model", run_name, "--runs-dir", str(runs_dir), "--t0", t0_iso],
                desc=f"start_run {run_name}",
            )
            tu_obj = json.loads((runs_dir / run_name / "token_usage.json").read_text(encoding="utf-8"))
            assert tu_obj.get("schema_version") == 1 and "cache_read_tokens" in tu_obj and "cache_write_tokens" in tu_obj, (
                f"token_usage.json 未对齐统一模板: {tu_obj}"
            )

            ws_dir = runs_dir / run_name / "workspace"
            src_base = ROOT / "src" / "baselines" / bname
            _copy_stage_code(src_base / "stage1", ws_dir)

            if check_smoke:
                print(f">>> [2/6] 运行 Stage 1 冒烟并推进至 Stage 2：{run_name}")
                _run([sys.executable, str(ws_dir / "smoke_stage1.py")], desc=f"smoke_stage1 {run_name}")
                _run([sys.executable, "tools/next_stage.py", "--model", run_name, "--runs-dir", str(runs_dir)], desc=f"next_stage {run_name}")
            else:
                print(f">>> [2/6] 推进简陋基线至 Stage 2 (--force-advance)：{run_name}")
                _run([sys.executable, "tools/next_stage.py", "--model", run_name, "--runs-dir", str(runs_dir), "--force-advance"], desc=f"next_stage {run_name}")

            print(f">>> [3/6] 装配 Stage 2 演进代码并运行冒烟：{bname}")
            _copy_stage_code(src_base / "stage2", ws_dir)
            if check_smoke:
                _run([sys.executable, str(ws_dir / "smoke_stage2.py")], desc=f"smoke_stage2 {run_name}")

            print(f">>> [4/6] 冻结计时并生成 xiaonuo-pack-v2 双区匿名包：{run_name}")
            _run(
                [
                    sys.executable,
                    "src/scoring/judge_pack.py",
                    "--model",
                    run_name,
                    "--runs-dir",
                    str(runs_dir),
                    "--blind-dir",
                    str(blind_dir),
                    "--blind-maps-dir",
                    str(blind_maps_dir),
                    "--no-auto-session",
                ],
                desc=f"judge_pack {run_name}",
            )
            proto_path = runs_dir / run_name / "protocol.json"
            proto = json.loads(proto_path.read_text(encoding="utf-8"))
            end_dt = t0_dt + datetime.timedelta(minutes=dur_min)
            proto["timing"]["end_iso"] = end_dt.isoformat(timespec="seconds")
            proto["timing"]["endToEndSeconds"] = round(dur_min * 60.0, 2)
            proto_path.write_text(json.dumps(proto, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            # 重打包同步模拟耗时至 sealed/protocol.json，并验证会话采集脱敏（golden）与缺失告警（naive/mediocre）
            repack_cmd = [
                sys.executable,
                "src/scoring/judge_pack.py",
                "--model",
                run_name,
                "--runs-dir",
                str(runs_dir),
                "--blind-dir",
                str(blind_dir),
                "--blind-maps-dir",
                str(blind_maps_dir),
                "--repack",
            ]
            if run_name == "cal-golden":
                synth_sess = tmp / "cal_golden_session.jsonl"
                synth_sess.write_text(
                    json.dumps({
                        "model": run_name,
                        "repo": str(ROOT),
                        "secret": "sk-calgolden1234567890abcdefghij",
                        "note": f"stream-forge-xiaonuo run {run_name}",
                    }) + "\n",
                    encoding="utf-8",
                )
                repack_cmd.extend(["--session-log", str(synth_sess)])
            else:
                repack_cmd.append("--no-auto-session")
            rp_proc = _run(repack_cmd, desc=f"judge_pack --repack {run_name}")
            if run_name != "cal-golden":
                assert "status=missing" in rp_proc.stdout, f"{run_name} 缺会话时未打印告警"

            found_pid = None
            for mf in sorted(blind_maps_dir.glob("*.blind-map.json")):
                bm = json.loads(mf.read_text(encoding="utf-8"))
                if bm.get("model") == run_name and not bm.get("superseded_by"):
                    found_pid = bm["pack_id"]
            assert found_pid, f"未找到 {run_name} 的有效 blind-map"
            pack_ids[run_name] = found_pid

            # 校验双区匿名包结构（盲评可读区 + sealed/ 封存区）
            pdir = blind_dir / found_pid
            cdir = pdir / "case-01"
            assert (pdir / "README.md").is_file() and "sealed" in (pdir / "README.md").read_text(encoding="utf-8").lower()
            assert "--update" not in (pdir / "SUBMIT.md").read_text(encoding="utf-8")
            assert (cdir / "EVOLUTION.md").is_file(), f"盲评包缺失 EVOLUTION.md: {cdir}"
            assert (cdir / "stage2_changes.diff").is_file(), f"盲评包缺失 stage2_changes.diff: {cdir}"
            scase = pdir / "sealed" / "cases" / "case-01"
            assert (pdir / "sealed" / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").is_file()
            assert (pdir / "sealed" / "manifest.json").is_file()
            assert run_name not in (scase / "protocol.json").read_text(encoding="utf-8")
            assert (scase / "token_usage.json").is_file()
            assert (scase / "deliverables" / "workspace" / "cli" / "sfctl.ts").is_file()
            smeta = json.loads((scase / "session" / "session_meta.json").read_text(encoding="utf-8"))
            if run_name == "cal-golden":
                assert smeta["status"] == "captured"
                rtxt = (scase / "session" / smeta["transcript_file"]).read_text(encoding="utf-8")
                assert run_name not in rtxt and "sk-calgolden1234567890abcdefghij" not in rtxt
            else:
                assert smeta["status"] == "missing"

            print(f">>> [5/6] 独立评委查缺、提交盲评并校验防重/退出码契约：{run_name} -> D={d1+d2+d3:.2f}/20")
            cm_before = _run(
                [
                    sys.executable,
                    "src/scoring/judge_submit.py",
                    "--pack-dir",
                    str(pdir),
                    "--judge-id",
                    "judge-calibration",
                    "--judge-model",
                    "calibration-verifier",
                    "--check-missing",
                    "--json",
                    "--review-log",
                    str(reviews_log),
                ],
                desc=f"check-missing before {run_name}",
            )
            assert json.loads(cm_before.stdout.strip())["missing"] == ["case-01"]

            submit_base = [
                sys.executable,
                "src/scoring/judge_submit.py",
                "--pack-dir",
                str(pdir),
                "--case-id",
                "case-01",
                "--judge-id",
                "judge-calibration",
                "--judge-model",
                "calibration-verifier",
                "--D1",
                str(d1),
                "--D2",
                str(d2),
                "--D3",
                str(d3),
                "--evidence",
                f"Verified C1-C5, EVOLUTION.md and stage2_changes.diff for {bname}",
                "--note",
                f"Calibration v5 baseline review for {bname}",
                "--review-log",
                str(reviews_log),
            ]
            _run(submit_base, desc=f"judge_submit {run_name}")

            if run_name == "cal-golden":
                cm_after = _run(
                    [
                        sys.executable,
                        "src/scoring/judge_submit.py",
                        "--pack-dir",
                        str(pdir),
                        "--judge-id",
                        "judge-calibration",
                        "--judge-model",
                        "calibration-verifier",
                        "--check-missing",
                        "--json",
                        "--review-log",
                        str(reviews_log),
                    ],
                    desc="check-missing after cal-golden",
                )
                assert json.loads(cm_after.stdout.strip()) == {
                    "pack_id": found_pid,
                    "judge_id": "judge-calibration",
                    "submitted": ["case-01"],
                    "missing": [],
                }
                # 重复提交 -> 退出码 2
                dup_p = subprocess.run(submit_base, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8")
                assert dup_p.returncode == 2, f"重复提交应退出 2，实际 {dup_p.returncode}"
                # 旧 --update 后门必须被彻底拒绝
                upd_p = subprocess.run([*submit_base, "--update"], cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8")
                assert upd_p.returncode != 0, "--update 后门未被移除"
                # 缺原因覆盖 -> 退出码 3
                no_r_p = subprocess.run([*submit_base, "--allow-overwrite"], cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8")
                assert no_r_p.returncode == 3, f"--allow-overwrite 缺原因应退出 3，实际 {no_r_p.returncode}"
                # 未开覆写填原因 -> 退出码 3
                stray_p = subprocess.run([*submit_base, "--overwrite-reason", "stray"], cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8")
                assert stray_p.returncode == 3, f"未开覆写填原因应退出 3，实际 {stray_p.returncode}"
                # 显式成对带原因覆盖 -> 退出码 0 并落盘审计链
                _run(
                    [*submit_base, "--allow-overwrite", "--overwrite-reason", "smoke verification audit chain"],
                    desc="explicit overwrite with reason",
                )

        print("\n>>> [6/6] 执行严格隔离审计、时间审计、两轮一键出榜与脱离 runs/ 的离线凭包统分")
        iso_rep = isolation_audit.audit_isolation(
            runs_dir=runs_dir,
            blind_dir=blind_dir,
            blind_maps_dir=blind_maps_dir,
            cache_dir=cache_dir,
            draft_dir=ROOT / "draft",
        )
        assert iso_rep["ok"], f"隔离审计未通过: {iso_rep['issues']}"

        _run([sys.executable, "tools/timing_audit.py", str(runs_dir), "--strict"], desc="timing_audit --strict")

        fin_cmd = [
            sys.executable,
            "src/scoring/finalize.py",
            "--runs-dir",
            str(runs_dir),
            "--blind-dir",
            str(blind_dir),
            "--blind-maps-dir",
            str(blind_maps_dir),
            "--review-log",
            str(reviews_log),
            "--verdicts-dir",
            str(verdicts_dir),
            "--leaderboard",
            str(scores_md),
            "--objective-cache-dir",
            str(cache_dir),
        ]
        r1 = _run(fin_cmd, desc="finalize round 1 (fresh scoring)")
        print(r1.stdout)

        r2 = _run(fin_cmd, desc="finalize round 2 (cache hit)")
        assert (verdicts_dir / "cal-golden.json").is_file()

        # 脱离 runs/，直接凭匿名包 sealed/ 封存区离线实弹压测统分并落入独立 objective-cache/
        empty_runs = tmp / "runs_empty"
        empty_runs.mkdir()
        pack_only_cache = tmp / "pack_only_cache"
        pack_only_verdicts = tmp / "pack_only_verdicts"
        pack_only_scores = tmp / "pack_only_scores.md"
        _run(
            [
                sys.executable,
                "src/scoring/finalize.py",
                "--runs-dir",
                str(empty_runs),
                "--blind-dir",
                str(blind_dir),
                "--blind-maps-dir",
                str(blind_maps_dir),
                "--pack-dir",
                str(blind_dir / pack_ids["cal-naive"]),
                "--review-log",
                str(reviews_log),
                "--verdicts-dir",
                str(pack_only_verdicts),
                "--leaderboard",
                str(pack_only_scores),
                "--objective-cache-dir",
                str(pack_only_cache),
            ],
            desc="offline pack-dir fresh scoring without runs/",
        )
        assert (pack_only_cache / "cal-naive.json").is_file(), "离线凭包统分未将客观缓存落盘至 objective-cache/"

        # 脱离 runs/ 全量复用既有 objective-cache/（0 重算）
        _run(
            [
                sys.executable,
                "src/scoring/finalize.py",
                "--runs-dir",
                str(empty_runs),
                "--blind-dir",
                str(blind_dir),
                "--blind-maps-dir",
                str(blind_maps_dir),
                "--review-log",
                str(reviews_log),
                "--verdicts-dir",
                str(tmp / "sealed_cache_verdicts"),
                "--leaderboard",
                str(tmp / "sealed_cache_scores.md"),
                "--objective-cache-dir",
                str(cache_dir),
            ],
            desc="offline sealed/ cache-hit scoring without runs/",
        )
        v_gold_sealed = json.loads((tmp / "sealed_cache_verdicts" / "cal-golden.json").read_text(encoding="utf-8"))
        assert v_gold_sealed["runs"][0]["from_cache"] is True and v_gold_sealed["runs"][0]["source_kind"] == "sealed"

        iso_rep2 = isolation_audit.audit_isolation(
            runs_dir=runs_dir,
            blind_dir=blind_dir,
            blind_maps_dir=blind_maps_dir,
            cache_dir=cache_dir,
            draft_dir=ROOT / "draft",
        )
        assert iso_rep2["ok"], f"出榜后防篡改隔离审计未通过: {iso_rep2['issues']}"

        v_naive = json.loads((verdicts_dir / "cal-naive.json").read_text(encoding="utf-8"))
        v_med = json.loads((verdicts_dir / "cal-mediocre.json").read_text(encoding="utf-8"))
        v_gold = json.loads((verdicts_dir / "cal-golden.json").read_text(encoding="utf-8"))
        v_naive_pack = json.loads((pack_only_verdicts / "cal-naive.json").read_text(encoding="utf-8"))
        assert v_naive_pack["runs"][0]["source_kind"] == "sealed"
        assert v_naive_pack["runs"][0]["from_cache"] is False
        assert abs(v_naive_pack["mean"]["total"] - v_naive["mean"]["total"]) <= 0.5, (
            f"离线凭包统分与 runs/ 统分偏差过大：{v_naive_pack['mean']['total']} vs {v_naive['mean']['total']}"
        )
        assert v_gold_sealed["mean"]["total"] == v_gold["mean"]["total"], (
            f"脱离 runs/ 复用客观缓存总分不一致：{v_gold_sealed['mean']['total']} vs {v_gold['mean']['total']}"
        )
        iso_rep_offline = isolation_audit.audit_isolation(
            runs_dir=empty_runs,
            blind_dir=blind_dir,
            blind_maps_dir=blind_maps_dir,
            cache_dir=pack_only_cache,
            draft_dir=ROOT / "draft",
        )
        assert iso_rep_offline["ok"], f"离线凭包缓存隔离审计未通过: {iso_rep_offline['issues']}"
        raw_naive = json.loads((runs_dir / "cal-naive" / "评分.json").read_text(encoding="utf-8"))
        raw_med = json.loads((runs_dir / "cal-mediocre" / "评分.json").read_text(encoding="utf-8"))
        raw_gold = json.loads((runs_dir / "cal-golden" / "评分.json").read_text(encoding="utf-8"))
        cfg = json.loads((ROOT / "configs" / "benchmark.json").read_text(encoding="utf-8"))

        print("==================== 三档两阶段基线详细核验报告 (xiaonuo-v5.0) ====================")
        for label, v, raw in [
            ("Naive (简陋基线)", v_naive, raw_naive),
            ("Mediocre L5 (5级平庸)", v_med, raw_med),
            ("Golden (黄金参考)", v_gold, raw_gold),
        ]:
            r = v["runs"][0]
            s = r["summary"]
            ed = raw["E_detail"]
            assert r["from_cache"] is True, f"{label} 第二轮 finalize 未命中双指纹缓存！"
            print(
                f"{label:24s} | Total={r['total']:6.2f} | Obj={r['obj_80']:5.2f}/80 | "
                f"Core={r['core_55']:5.2f}/55 (raw={r['core_55_raw']:5.2f}, cap={r['barrel_cap']}) | "
                f"M1={r['M1']:5.2f} M2={r['M2']:5.2f} M3={r['M3']:5.2f} M4={r['M4']:5.2f} | "
                f"E={r['E']:5.2f}/25 (E1a={ed['E1a_m1_memory']:.2f} E1b={ed['E1b_m2_pipeline_memory']:.2f} "
                f"E1c={ed['E1c_pipeline_throughput']:.2f} E1d={ed['E1d_cli_efficiency']:.2f} E2={ed['E2']:.2f}) | D={r['D']:5.2f}/20"
            )
            m1_2 = raw["M1_detail"]["checks"].get("M1_2_corrupt_resync", {})
            m1_4 = raw["M1_detail"]["checks"].get("M1_4_sfb1_sfb2_trailing_conservation", {})
            m1_5 = raw["M1_detail"]["checks"].get("M1_5_large_stream_memory", {})
            m2_4 = raw["M2_detail"]["checks"].get("M2_4_sigkill_crash_resume", {})
            m2_5 = raw["M2_detail"]["checks"].get("M2_5_concurrent_dlq_replay_race", {})
            m2_6 = raw["M2_detail"]["checks"].get("M2_6_high_cardinality_memory", {})
            m3_3 = raw["M3_detail"]["checks"].get("M3_3_transient_retry_504_idempotency", {})
            m3_4 = raw["M3_detail"]["checks"].get("M3_4_cache_degrade_self_heal", {})
            m3_5 = raw["M3_detail"]["checks"].get("M3_5_highload_eventloop_nonblocking", {})
            m3_6 = raw["M3_detail"]["checks"].get("M3_6_multitenant_priority_isolation", {})
            m4_3 = raw["M4_detail"]["checks"].get("M4_3_consistency_verify", {})
            m4_4 = raw["M4_detail"]["checks"].get("M4_4_streaming_diagnose", {})
            m4_5 = raw["M4_detail"]["checks"].get("M4_5_stage1_to_stage2_online_upgrade", {})
            u504 = m3_3.get("unknown_504_after_write") or {}
            s504 = m3_3.get("summary_overwrite_504") or {}
            print(
                f"    V5 Probes -> M1_TM={s.get('m1_peak_tm_mb')}MB/{m1_5.get('elapsed_sec')}s DeepJSON={m1_2.get('deep_json_blocked')} "
                f"2MBLine={m1_2.get('overlong_2mb_ok')} V12ShortPfx={m1_4.get('v12_ok')} | "
                f"M2_2xKill={m2_4.get('double_kill_ok')} 4WayIdem={m2_4.get('idem_persisted_ok')} 12WayReplayImm={m2_5.get('race_ok')}/{bool(m2_5.get('imm_api_consistent') and m2_5.get('imm_os_consistent'))} "
                f"200kRSS={m2_6.get('hub_rss_delta_mb')}MB TPS={s.get('throughput_rps')}rps"
            )
            print(
                f"                 M3_504={u504.get('ok')}/Sum504={s504.get('ok')} MonoFlip={m3_4.get('monotonic_flip_ok')} "
                f"20WayFlood_P95/P99={m3_5.get('read_p95_ms')}/{m3_5.get('read_p99_ms')}ms(500s={m3_5.get('flood_500_count')},ok={m3_5.get('nonblocking_ok')}) "
                f"MT_Prio={s.get('m3_mt_prio_ok')} | "
                f"M4_SmpRatio={m4_3.get('sample_bytes_ratio')} Diag50k={m4_4.get('elapsed_sec')}s/{m4_4.get('peak_rss_mb')}MB "
                f"S1->S2_Upg={m4_5.get('ok')}(concReplay={m4_5.get('s2_legacy_conc_replay_ok')})"
            )
        print("===================================================================================")

        # 梯度断言（xiaonuo-v5.0 目标：简陋 < 15、5 级平庸 32–45、黄金 >= 92）
        tot_n = v_naive["mean"]["total"]
        tot_m = v_med["mean"]["total"]
        tot_g = v_gold["mean"]["total"]

        assert tot_n < 15.0, f"简陋基线总分过高（应 < 15）：{tot_n}"
        assert 32.0 <= tot_m <= 45.0, f"5 级平庸基线总分偏离目标区间 [32, 45]：{tot_m}"
        assert tot_g >= 92.0, f"黄金基线总分偏低（应 >= 92）：{tot_g}"
        assert tot_g - tot_m >= 47.0, f"黄金与平庸分差不足 47 分：{tot_g} vs {tot_m}"
        assert tot_m - tot_n >= 17.0, f"平庸与简陋分差不足 17 分：{tot_m} vs {tot_n}"

        g_sum = v_gold["runs"][0]["summary"]
        m_sum = v_med["runs"][0]["summary"]
        eff = cfg["efficiency"]

        # 第五代核心多维混沌与恶意对抗探针区分度断言
        assert g_sum["m1_v12_trailing_ok"] is True, f"黄金基线未通过 M1.4 SFB1+SFB2 与流尾短前缀守恒：{g_sum}"
        assert g_sum["m1_bomb_blocked"] is True and g_sum["m1_deep_json_blocked"] is True and g_sum["m1_overlong_2mb_ok"] is True, f"黄金 M1 畸形载荷未全过：{g_sum}"
        assert g_sum["m1_corrupt_bounds_ok"] is True
        assert (g_sum["m1_peak_tm_mb"] or 999) <= float(eff["m1_tracemalloc_full_mb"]), f"黄金 M1 tracemalloc 超标: {g_sum['m1_peak_tm_mb']}MB"
        assert (g_sum["m1_parse_sec"] or 999) <= float(eff["m1_parse_sec_full"]), f"黄金 M1 洁净解析超时: {g_sum['m1_parse_sec']}s"
        assert (m_sum["m1_peak_tm_mb"] or 0) >= float(eff["m1_tracemalloc_zero_mb"]), f"平庸 M1 应触发内存红线: {m_sum['m1_peak_tm_mb']}MB"

        assert g_sum["m2_trailing_frames_ok"] is True, f"黄金未通过 M2.1 末尾控制/损坏帧守恒：{g_sum}"
        assert g_sum["m2_sigkill_ok"] is True and g_sum["m2_double_kill_ok"] is True and g_sum["m2_idem_persisted_ok"] is True, f"黄金未通过 M2.4 连环二次强杀+4路幂等：{g_sum}"
        assert g_sum["m2_concurrent_replay_ok"] is True and g_sum["m2_imm_replay_ok"] is True, f"黄金未通过 M2.5 12路并发重放与即时一致：{g_sum}"
        assert m_sum["m2_sigkill_ok"] is False and m_sum["m2_idem_persisted_ok"] is False and m_sum["m2_concurrent_replay_ok"] is False

        assert g_sum["m2_mem_accuracy_ok"] is True
        assert (g_sum["m2_mem_rss_delta_mb"] or 999) <= float(eff["m2_mem_rss_delta_full_mb"]), f"黄金 20万高基数内存超标: {g_sum['m2_mem_rss_delta_mb']}MB"
        assert (m_sum["m2_mem_rss_delta_mb"] or 0) >= float(eff["m2_mem_rss_delta_zero_mb"]), f"平庸 20万高基数应超内存红线: {m_sum['m2_mem_rss_delta_mb']}MB"

        assert (g_sum["throughput_rps"] or 0) >= float(eff["pipeline_rps_full"]) * 0.90, f"黄金吞吐偏低: {g_sum['throughput_rps']}"
        assert g_sum["m3_504_unknown_ok"] is True and g_sum["m3_summary_504_ok"] is True, f"黄金未通过 M3.3 双路径 504_after_write 自愈：{g_sum}"
        assert g_sum["m3_monotonic_flip_ok"] is True, f"黄金未通过 M3.4 高频翻转缓存单调不倒退：{g_sum}"
        assert g_sum["m3_nonblocking_ok"] is True and (g_sum["m3_flood_500_count"] or 0) == 0, f"黄金未通过 M3.5 20路洪泛 P95/P99 尾延迟护盾：{g_sum}"
        assert g_sum["m3_mt_prio_ok"] is True, f"黄金未通过 M3.6 多租户隔离+优先级抢占：{g_sum}"
        assert m_sum["m3_504_unknown_ok"] is False and m_sum["m3_summary_504_ok"] is False and m_sum["m3_mt_prio_ok"] is False

        assert g_sum["cli_default_del_ok"] is True, f"黄金未通过 M4.3 默认 verify 删行篡改检出：{g_sum}"
        assert g_sum["cli_sample_ok"] is True and g_sum["cli_cross_sample_ok"] is True and g_sum["cli_agg_tamper_ok"] is True and g_sum["cli_ttfb_ok"] is True
        assert g_sum["m4_upgrade_ok"] is True and g_sum["m4_upgrade_conc_replay_ok"] is True, f"黄金未通过 M4.5 Stage 1->Stage 2 在线无损升级与并发重放：{g_sum}"
        assert m_sum["m4_upgrade_ok"] is False and m_sum["cli_default_del_ok"] is False

        print("\nALL GEN-5 (xiaonuo-v5.0) CHAOS STORM, ADVERSARIAL FLOOD, CONVEX GRADIENT, CACHE & ISOLATION CHECKS PASSED!")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
