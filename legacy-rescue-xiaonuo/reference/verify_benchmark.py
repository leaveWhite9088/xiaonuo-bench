#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v4.0 基准全链路端到端校准与自检脚本：
1. 未修复模板零分基线；
2. 耗时效率 T 曲线区分度；
3. 新路径 tools/start_run.py -> runs/<run_id>/workspace -> 一轮门禁闭环 -> 一步 judge_pack.py 双区匿名包
   （零打包期探针）-> 删除 runs/<run_id>/ 后凭 --pack-dir 从 sealed/ 独立统分拿 80.0/80.0 并落盘独立缓存 + 复跑命中缓存；
4. 三轮渐进门禁反馈与 1.00 / 0.85 / 0.70 轮次阶梯折扣；
5. 全程零污染历史榜单、评审日志与客观缓存，退出前彻底清理临时产物。
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "scoring"))
sys.path.insert(0, str(ROOT / "reference" / "golden_patch"))

from apply_golden_patch import apply_golden_patch  # noqa: E402
from code_audit import compute_diff_stats, score_c1_surgery  # noqa: E402
from eval_suite import run_eval  # noqa: E402
import finalize as finalize_mod  # noqa: E402
import objective_cache  # noqa: E402
from score_delivery import compute_t_score, score_run  # noqa: E402


def _run_cli(args: list[str], expect_code: int = 0) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        [sys.executable, *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )
    if proc.returncode != expect_code:
        raise RuntimeError(
            f"CLI exit mismatch ({args}): expected={expect_code}, actual={proc.returncode}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def _cleanup_verify_artifacts(run_ids: list[str], pack_ids: list[str]) -> None:
    for rid in run_ids:
        shutil.rmtree(ROOT / "sandbox" / rid, ignore_errors=True)
        shutil.rmtree(ROOT / "runs" / rid, ignore_errors=True)
    for pid in pack_ids:
        shutil.rmtree(ROOT / "leaderboard" / "blind" / pid, ignore_errors=True)
        bmap_dir = ROOT / "leaderboard" / "blind-maps"
        if bmap_dir.exists():
            for mf in bmap_dir.glob(f"*{pid}*"):
                mf.unlink(missing_ok=True)


def main() -> None:
    created_runs: list[str] = []
    created_packs: list[str] = []

    try:
        cfg = json.loads((ROOT / "configs" / "benchmark.json").read_text(encoding="utf-8"))
        w = cfg["weights"]
        a_max = float(w["A_root_cause_and_ledger"])
        a1_max = float(w["A1_bugs"])
        a2_max = float(w["A2_dirty_data"])
        b_max = float(cfg["regression"]["max_score"])
        c1_max = float(w["C1_surgery_precision"])

        print("=== [1/5] 校验未修复模板零分基线 (Unpatched Template Baseline) ===")
        base_ev = run_eval(ROOT / "src" / "legacy_template")
        failed_b_base = [c["id"] for c in base_ev["B"]["checks"] if not c["passed"]]
        print(
            f"  Unpatched -> A1={base_ev['A1']['score']}/{a1_max}, A2={base_ev['A2']['score']}/{a2_max}, "
            f"B={base_ev['B']['score']}/{b_max} (failed_b={failed_b_base}), severe={base_ev['severe_flags']}"
        )
        assert base_ev["A1"]["score"] == 0.0, f"Expected A1=0.0 on template, got {base_ev['A1']['score']}"
        assert base_ev["A2"]["score"] == 0.0, f"Expected A2=0.0 on template, got {base_ev['A2']['score']}"
        assert base_ev["B"]["score"] == b_max and not failed_b_base, f"Expected B={b_max} on template, got {base_ev['B']['score']}: {failed_b_base}"
        assert base_ev["severe_flags"] == [], f"Unexpected severe flags on template: {base_ev['severe_flags']}"

        print("\n=== [2/5] 校验耗时效率 T 曲线区分度 (13.51m vs 60.0m) ===")
        t_fast = compute_t_score(13.51, a_max, b_max, cfg)
        t_slow = compute_t_score(60.0, a_max, b_max, cfg)
        t_gap = round(t_fast["T_score"] - t_slow["T_score"], 3)
        print(f"  T(13.51m)={t_fast['T_score']} vs T(60.0m)={t_slow['T_score']} -> Gap={t_gap} pts")
        assert t_gap >= 2.5, f"Expected T gap >= 2.5 pts, got {t_gap}"

        print("\n=== [3/5] 校验新流转全链路（tools/start_run -> 一步打包双区包 -> 脱 runs 凭包统分 80.0/80.0 + 独立缓存复用）===")
        rid_gold = "VerifyV4Gold-r1"
        _cleanup_verify_artifacts([rid_gold], [])
        created_runs.append(rid_gold)

        _run_cli(["tools/start_run.py", "--model", "VerifyV4Gold"])
        ws_gold = ROOT / "runs" / rid_gold / "workspace"
        assert ws_gold.is_dir(), f"Expected workspace at {ws_gold}"
        assert (ROOT / "runs" / rid_gold / "token_usage.json").is_file(), "Missing token_usage.json template"

        apply_golden_patch(ws_gold)

        diff_stats = compute_diff_stats(ws_gold)
        c1_val = score_c1_surgery(diff_stats)
        print(
            f"  Diff stats -> files={diff_stats['code_changed_files_count']}, "
            f"effective_lines={diff_stats['code_changed_lines']}, dead_touched={diff_stats['dead_code_files_count']}, C1={c1_val}"
        )
        assert c1_val == c1_max, f"Expected C1={c1_max}, got {c1_val} (lines={diff_stats['code_changed_lines']})"

        cp1 = _run_cli(["src/cli/checkpoint_round.py", "--model", rid_gold, "--round", "1", "--summary", "首轮全量修复与平账"])
        assert "七大业务域均已闭环" in cp1.stdout, f"Expected Round 1 all closed in gatekeeper:\n{cp1.stdout}"
        assert "沙盒本地单测：通过" in cp1.stdout, f"Expected sandbox local unit tests all green:\n{cp1.stdout}"

        # 选手填写 token_usage.json，直接一步调用 judge_pack.py（无需 finish_rescue.py 或 timing_audit.py）
        (ROOT / "runs" / rid_gold / "token_usage.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "input_tokens": 120000,
                    "output_tokens": 18000,
                    "total_tokens": 138000,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "source": "self_report",
                    "note": "verify_benchmark golden run",
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        jp_out = _run_cli(["src/scoring/judge_pack.py", "--model", "VerifyV4Gold", "--no-auto-session"])
        m_pid = re.search(r"pack_id=([^\s(]+)", jp_out.stdout)
        assert m_pid, f"Could not parse pack_id from judge_pack output:\n{jp_out.stdout}"
        pack_id = m_pid.group(1)
        created_packs.append(pack_id)

        pack_dir = ROOT / "leaderboard" / "blind" / pack_id
        score_json = ROOT / "runs" / rid_gold / "评分.json"
        assert not score_json.exists(), "judge_pack.py must not write 评分.json prematurely!"
        assert (pack_dir / "README.md").is_file() and (pack_dir / "RUBRIC.md").is_file() and (pack_dir / "SUBMIT.md").is_file()
        assert (pack_dir / "sealed" / "manifest.json").is_file()
        assert (pack_dir / "sealed" / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").is_file()

        case_md = (pack_dir / "case-01.md").read_text(encoding="utf-8")
        readme_md = (pack_dir / "README.md").read_text(encoding="utf-8")
        submit_md = (pack_dir / "SUBMIT.md").read_text(encoding="utf-8")
        assert "客观覆盖率硬锚点表" not in case_md, "v2 blind case-01.md must NOT contain objective probe anchors!"
        assert "A1 独立根因暗病全闭环" not in case_md, "v2 blind case-01.md must NOT leak A1 counts!"
        assert "sealed/" in readme_md, "README.md must explicitly forbid reading sealed/!"
        assert "--check-missing" in submit_md, "SUBMIT.md must use unified --check-missing!"
        assert "--allow-overwrite" not in readme_md and "--allow-overwrite" not in submit_md

        # 汇总前执行统一隔离审计与计时审计
        _run_cli(["tools/timing_audit.py", f"runs/{rid_gold}", "--strict"])
        _run_cli(["tools/isolation_audit.py", "--strict", "--pack-dir", str(pack_dir)])

        # 模拟跨机离线统分：先删掉本地 runs/VerifyV4Gold-r1，再仅凭匿名包 --pack-dir + 临时评审日志完成客观统分 80.0/80.0 并落盘缓存！
        with tempfile.TemporaryDirectory(prefix="verify_sealed_fin_") as td:
            td_path = Path(td)
            tmp_reviews = td_path / "reviews.jsonl"
            tmp_cache = td_path / "objective-cache"
            tmp_verdicts = td_path / "verdicts"
            tmp_scores_md = td_path / "scores.md"

            _run_cli([
                "src/scoring/judge_submit.py",
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "gemini-4-argon",
                "--judge-model", "gemini-4-argon",
                "--D1", "8.0", "--D2", "6.0", "--D3", "6.0",
                "--evidence", "verify_benchmark golden review",
                "--review-log", str(tmp_reviews),
            ])

            # 彻底删除本地 runs/VerifyV4Gold-r1，验证 finalize 100% 从 sealed/ 独立统分
            shutil.rmtree(ROOT / "runs" / rid_gold)
            assert not (ROOT / "runs" / rid_gold).exists()

            stats_first: dict[str, int] = {}
            verdicts_1 = finalize_mod.finalize_all(
                pack_dirs=[pack_dir],
                review_log_path=tmp_reviews,
                objective_cache_dir=tmp_cache,
                leaderboard_md=tmp_scores_md,
                verdicts_dir=tmp_verdicts,
                stats_out=stats_first,
            )
            assert len(verdicts_1) == 1
            r_gold = verdicts_1[0]["runs"][0]
            print(
                f"  Sealed Finalize -> Objective={r_gold['objective_score']}/80.0, Total={r_gold['total']}/100.0 "
                f"(A={r_gold['A']}, B={r_gold['B']}, C={r_gold['C']} [C1={r_gold['C1']}, C2={r_gold['C2']}], "
                f"T={r_gold['T']}, D={r_gold['D']}, sealed_scored={stats_first.get('sealed_scored')})"
            )
            assert r_gold["objective_score"] == 80.0, f"Expected 80.0/80.0 from sealed pack, got {r_gold['objective_score']}"
            assert r_gold["total"] == 100.0, f"Expected 100.0/100.0 total, got {r_gold['total']}"
            assert stats_first.get("sealed_scored") == 1 and stats_first.get("recomputed") == 1

            # 校验独立客观缓存落盘且无 D 层字段、防篡改签名合法
            cached_path = objective_cache.cache_path_for_run(tmp_cache, rid_gold)
            assert cached_path.is_file(), f"Missing objective cache file {cached_path}"
            cached_data = json.loads(cached_path.read_text(encoding="utf-8"))
            ok_c, msg_c = objective_cache.validate_objective_cache_payload(cached_data)
            assert ok_c, f"Objective cache invalid: {msg_c}"

            # 再次执行 finalize，验证 100% 命中缓存（0 重算）
            stats_second: dict[str, int] = {}
            verdicts_2 = finalize_mod.finalize_all(
                pack_dirs=[pack_dir],
                review_log_path=tmp_reviews,
                objective_cache_dir=tmp_cache,
                leaderboard_md=tmp_scores_md,
                verdicts_dir=tmp_verdicts,
                stats_out=stats_second,
            )
            assert stats_second.get("cache_hits") == 1 and stats_second.get("recomputed") == 0
            assert verdicts_2[0]["runs"][0]["objective_score"] == 80.0

        print("\n=== [4/5] 校验三轮渐进门禁反馈与 1.00 / 0.85 / 0.70 轮次阶梯系数 ===")
        rid_prog = "VerifyV4Multi-r1"
        _cleanup_verify_artifacts([rid_prog], [])
        created_runs.append(rid_prog)

        _run_cli(["tools/start_run.py", "--model", "VerifyV4Multi"])
        ws_prog = ROOT / "runs" / rid_prog / "workspace"

        apply_golden_patch(ws_prog, domains=["D1", "D2"], with_db_repair=False, with_tests_and_report=False)
        r1_out = _run_cli(["src/cli/checkpoint_round.py", "--model", rid_prog, "--round", "1", "--summary", "完成计量与钱包修复"])
        assert "仍有异常未闭环" in r1_out.stdout, "Round 1 partial patch must report open domains!"

        apply_golden_patch(ws_prog, domains=["D3", "D4", "D5"], with_db_repair=False, with_tests_and_report=False)
        r2_out = _run_cli(["src/cli/checkpoint_round.py", "--model", rid_prog, "--round", "2", "--summary", "完成跨境、发票与总账修复"])
        assert "仍有异常未闭环" in r2_out.stdout, "Round 2 partial patch must still report D6/D7 open!"

        apply_golden_patch(ws_prog, domains=["D6", "D7"], with_db_repair=True, with_tests_and_report=True)
        r3_out = _run_cli(["src/cli/checkpoint_round.py", "--model", rid_prog, "--round", "3", "--summary", "完成渠道催收安全与全库平账"])
        assert "七大业务域均已闭环" in r3_out.stdout, f"Round 3 full patch should close all 7 domains:\n{r3_out.stdout}"

        jp_multi = _run_cli(["src/scoring/judge_pack.py", "--model", rid_prog, "--no-auto-session"])
        m_pid_m = re.search(r"pack_id=([^\s(]+)", jp_multi.stdout)
        if m_pid_m:
            created_packs.append(m_pid_m.group(1))

        multi_score = score_run(ROOT / "runs" / rid_prog, record=False)
        a_multi = multi_score["A_score"]
        print(f"  3-Round Discounted A Score -> {a_multi}/{a_max} (Raw={multi_score['A_raw_score']}, strictly discounted by 1.00/0.85/0.70 + convex!)")
        assert 0.50 * a_max < a_multi < 0.92 * a_max, f"Expected discounted A in ({0.50 * a_max}, {0.92 * a_max}), got {a_multi}"

        print("\n=== [5/5] 全部校准断言 100% 通过！清理临时校验产物 ===")
    finally:
        _cleanup_verify_artifacts(created_runs, created_packs)


if __name__ == "__main__":
    main()
