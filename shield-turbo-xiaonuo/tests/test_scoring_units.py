#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""计分公式（xiaonuo-v3.0）、常驻堆内存预算、防篡改双指纹缓存、盲评重评与隔离审计单元测试。"""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "scoring"))
sys.path.insert(0, str(ROOT / "tools"))

import cache_store  # noqa: E402
import finalize as finalize_mod  # noqa: E402
import isolation_audit  # noqa: E402
import judge_pack  # noqa: E402
import judge_submit  # noqa: E402
import metrics  # noqa: E402
from model_identity import canonical_model_id, matches_batch_run, sanitize_run_name  # noqa: E402
import objective_cache  # noqa: E402
import review_log  # noqa: E402
import start_run  # noqa: E402


class TestScoringAndIsolationUnits(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = metrics.load_benchmark_config(ROOT)

    def test_model_identity_normalization(self) -> None:
        self.assertEqual(canonical_model_id("deepseek-v4.1-flash-s1"), "deepseek-v4.1-flash")
        self.assertEqual(canonical_model_id("deepseek-r1"), "deepseek-r1")
        self.assertEqual(canonical_model_id("gemini-4-carbon（Max）-run2"), "gemini-4-carbon（max）")
        self.assertTrue(matches_batch_run("gemini-4-carbon", "gemini-4-carbon-s1"))
        with self.assertRaises(ValueError):
            sanitize_run_name("../evil")

    def test_piecewise_speedup_heap_budget_and_conservation_cap(self) -> None:
        self.assertEqual(metrics.score_piecewise_log_speedup(1.0, 13.0, 260.0, knee_ratio=95.0, knee_score=8.5), 0.0)
        self.assertAlmostEqual(
            metrics.score_piecewise_log_speedup(95.0, 13.0, 260.0, knee_ratio=95.0, knee_score=8.5),
            8.5,
            places=2,
        )
        self.assertEqual(metrics.score_piecewise_log_speedup(280.0, 13.0, 260.0, knee_ratio=95.0, knee_score=8.5), 13.0)

        # 常驻堆内存预算：<= 4.5MB 满分 2.8，>= 18.0MB 得 0 分
        self.assertEqual(metrics.score_heap_budget(2.2, 2.8, 4.5, 18.0), 2.8)
        self.assertAlmostEqual(metrics.score_heap_budget(11.25, 2.8, 4.5, 18.0), 1.4, places=2)
        self.assertEqual(metrics.score_heap_budget(20.0, 2.8, 4.5, 18.0), 0.0)

        # 验证 B1 < 100% 时的 B1_acc ** 5 毁灭性封顶（0.5^5 = 0.03125）
        sc_damaged = metrics.compute_objective_scores(
            b1_report={"total_checks": 100, "passed_checks": 50},
            perf_report={
                "a1_speedup_ratio": 300.0,
                "a2_rps_ratio": 200.0,
                "a2_concurrent_read_p95_ms": 2.0,
                "a2_concurrent_read_p99_ms": 4.0,
                "a2_probe_read_p80_ms": 2.0,
                "a2_cross_tenant_block_ratio": 1.1,
                "a2_error_rate": 0.0,
                "a3_sql_reduction_ratio": 0.995,
                "a3_mem_reduction_ratio": 0.95,
                "a3_resident_heap_mb": 1.8,
            },
            redteam_report={"C1_score": 10.0, "C2_score": 9.0, "C3_score": 9.0},
            e2e_seconds=180.0,
            cfg=self.cfg,
        )
        self.assertAlmostEqual(sc_damaged["A_performance"], round(32.0 * (0.5 ** 5), 2), places=1)
        self.assertLess(sc_damaged["B_detail"]["B2_time5"], 0.3)

    def test_b2_wall_clock_decay_and_white_paper_cap(self) -> None:
        self.assertAlmostEqual(metrics.score_b2_wall_clock(7.5, 5.0, 8.0, 22.0), 5.0)
        self.assertAlmostEqual(metrics.score_b2_wall_clock(30.0, 5.0, 8.0, 22.0), 2.5)

        sc_lazy = metrics.compute_objective_scores(
            b1_report={"total_checks": 100, "passed_checks": 100},
            perf_report={
                "a1_speedup_ratio": 1.0,
                "a2_rps_ratio": 1.0,
                "a2_concurrent_read_p95_ms": 500.0,
                "a2_concurrent_read_p99_ms": 600.0,
                "a2_probe_read_p80_ms": 120.0,
                "a2_cross_tenant_block_ratio": 8.0,
                "a2_error_rate": 0.0,
                "a3_sql_reduction_ratio": 0.0,
                "a3_mem_reduction_ratio": 0.0,
                "a3_resident_heap_mb": 0.5,
            },
            redteam_report={"C1_score": 0.0, "C2_score": 1.0, "C3_score": 0.0},
            e2e_seconds=5.0,
            cfg=self.cfg,
        )
        self.assertLess(sc_lazy["B_detail"]["B2_time5"], 0.3)
        self.assertLess(sc_lazy["total_objective_70"], 7.0)

    def _make_dummy_pack(self, base_dir: Path, pack_id: str, case_ids: list[str]) -> Path:
        pdir = base_dir / pack_id
        pdir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema_version": 1,
            "pack_id": pack_id,
            "blind": True,
            "cases": [{"case_id": cid} for cid in case_ids],
        }
        (pdir / "pack.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return pdir

    def _run_submit_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = judge_submit.main(argv)
        return rc, buf.getvalue()

    def test_review_log_default_reject_duplicate_and_explicit_overwrite_audit(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="st_ut_rev_"))
        try:
            log_file = tmp / "reviews.jsonl"
            pack_dir = self._make_dummy_pack(tmp, "aabbccddeeff", ["case-01", "case-02"])

            # 1) 首次提交成功
            rc1, out1 = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--case-id", "case-01",
                    "--judge-id", "j1",
                    "--judge-model", "judge-alpha",
                    "--D1", "4.6", "--D2", "4.4", "--D3", "3.8",
                    "--evidence", "initial review evidence for C1-C5 check",
                    "--note", "mediocre global lock",
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc1, judge_submit.EXIT_OK, out1)
            revs_after_1 = review_log.read_reviews(log_file)
            self.assertEqual(len(revs_after_1), 1)
            first_review_id = revs_after_1[0]["review_id"]

            # 2) 默认重复提交必须被拒绝（退出码 2），且日志不被追加
            rc_dup, out_dup = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--case-id", "case-01",
                    "--judge-id", "j1",
                    "--judge-model", "judge-alpha",
                    "--D1", "9.0", "--D2", "8.5", "--D3", "7.0",
                    "--evidence", "duplicate review attempt should be blocked",
                    "--note", "duplicate attempt",
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc_dup, judge_submit.EXIT_DUPLICATE, out_dup)
            self.assertIn("重复", out_dup)
            self.assertEqual(len(review_log.read_reviews(log_file)), 1)

            with self.assertRaises(review_log.DuplicateReviewError):
                review_log.append_review(
                    log_file,
                    {
                        "judge_id": "j1",
                        "judge_model": "judge-alpha",
                        "pack_id": "aabbccddeeff",
                        "case_id": "case-01",
                        "D1": 9.0,
                        "D2": 8.5,
                        "D3": 7.0,
                        "evidence": "direct api duplicate attempt",
                        "note": "direct duplicate",
                    },
                )

            # 3) 显式开启 --allow-overwrite 但缺少或为空白 --overwrite-reason 必须被拒绝（退出码 3）
            for extra in ([], ["--overwrite-reason", "   "]):
                rc_no_reason, out_no_reason = self._run_submit_cli(
                    [
                        "--pack-dir", str(pack_dir),
                        "--case-id", "case-01",
                        "--judge-id", "j1",
                        "--judge-model", "judge-alpha",
                        "--D1", "9.2", "--D2", "8.8", "--D3", "7.2",
                        "--evidence", "updated verified evidence after recheck",
                        "--note", "level 8.5 cap check",
                        "--allow-overwrite",
                        *extra,
                        "--review-log", str(log_file),
                    ]
                )
                self.assertEqual(rc_no_reason, judge_submit.EXIT_OVERWRITE_REASON_REQUIRED, out_no_reason)
                self.assertEqual(len(review_log.read_reviews(log_file)), 1)

            with self.assertRaises(review_log.OverwriteReasonRequiredError):
                review_log.append_review(
                    log_file,
                    {
                        "judge_id": "j1",
                        "judge_model": "judge-alpha",
                        "pack_id": "aabbccddeeff",
                        "case_id": "case-01",
                        "D1": 9.2,
                        "D2": 8.8,
                        "D3": 7.2,
                        "evidence": "direct api overwrite without reason",
                        "note": "missing reason",
                    },
                    allow_overwrite=True,
                )

            # 3b) 传入 --overwrite-reason 但未开启 --allow-overwrite 也必须退出码 3
            rc_reason_only, out_reason_only = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--case-id", "case-01",
                    "--judge-id", "j1",
                    "--judge-model", "judge-alpha",
                    "--D1", "9.2", "--D2", "8.8", "--D3", "7.2",
                    "--evidence", "updated verified evidence without allow flag",
                    "--note", "missing allow flag",
                    "--overwrite-reason", "只填原因未开开关",
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc_reason_only, judge_submit.EXIT_OVERWRITE_REASON_REQUIRED, out_reason_only)
            self.assertEqual(len(review_log.read_reviews(log_file)), 1)

            # 3c) --help 输出不得向普通评委暴露隐藏覆写参数
            help_buf = io.StringIO()
            with contextlib.redirect_stdout(help_buf):
                with self.assertRaises(SystemExit) as cm_help:
                    judge_submit.main(["--help"])
            self.assertEqual(cm_help.exception.code, 0)
            help_txt = help_buf.getvalue()
            self.assertNotIn("--allow-overwrite", help_txt)
            self.assertNotIn("--overwrite-reason", help_txt)

            # 4) 带非空原因的显式纠错成功落盘、保留原行、附带审计追溯字段，并在 finalize 汇总时实时生效
            reason_text = "硬事实漏判：复核确认已实现分片锁与双指针短路"
            rc_ov, out_ov = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--case-id", "case-01",
                    "--judge-id", "j1",
                    "--judge-model", "judge-alpha",
                    "--D1", "9.2", "--D2", "8.8", "--D3", "7.2",
                    "--evidence", "updated verified evidence after factual audit",
                    "--note", "level 8.5 cap check",
                    "--allow-overwrite",
                    "--overwrite-reason", reason_text,
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc_ov, judge_submit.EXIT_OK, out_ov)
            all_revs = review_log.read_reviews(log_file)
            self.assertEqual(len(all_revs), 2)
            # 历史行原样保留
            self.assertEqual(all_revs[0]["review_id"], first_review_id)
            self.assertAlmostEqual(all_revs[0]["total"], 12.8)
            # 更正行附带原因与被替代记录编号
            self.assertEqual(all_revs[1]["overwrite_reason"], reason_text)
            self.assertEqual(all_revs[1]["supersedes_review_id"], first_review_id)

            # finalize 实时读取并按最新一条生效
            by_key, sup_cnt = finalize_mod._load_realtime_review_groups(str(log_file), "mean")
            self.assertEqual(sup_cnt, 1)
            g = by_key[("aabbccddeeff", "case-01")]
            self.assertEqual(g["judge_count"], 1)
            self.assertAlmostEqual(g["D"], 25.2)
            self.assertAlmostEqual(g["D1"], 9.2)
            self.assertAlmostEqual(g["D2"], 8.8)
            self.assertAlmostEqual(g["D3"], 7.2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_check_missing_leak_free_and_accurate(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="st_ut_chk_"))
        try:
            log_file = tmp / "reviews.jsonl"
            pack_dir = self._make_dummy_pack(tmp, "112233aabbcc", ["case-01", "case-02", "case-03"])

            # judge-a 仅提交了 case-01；judge-other 提交了 case-01 与 case-02
            review_log.append_review(
                log_file,
                {
                    "judge_id": "judge-a",
                    "judge_model": "model-a",
                    "pack_id": "112233aabbcc",
                    "case_id": "case-01",
                    "D1": 9.15,
                    "D2": 8.45,
                    "D3": 7.35,
                    "evidence": "SECRET_EVIDENCE_ALPHA_999",
                    "note": "SECRET_NOTE_ALPHA_999",
                },
            )
            for cid in ("case-01", "case-02"):
                review_log.append_review(
                    log_file,
                    {
                        "judge_id": "judge-secret-peer",
                        "judge_model": "secret-peer-model",
                        "pack_id": "112233aabbcc",
                        "case_id": cid,
                        "D1": 10.25,
                        "D2": 9.55,
                        "D3": 8.65,
                        "evidence": "SECRET_PEER_EVIDENCE_777",
                        "note": "SECRET_PEER_NOTE_777",
                    },
                )

            # 文本模式查缺
            rc_txt, out_txt = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--judge-id", "judge-a",
                    "--check-missing",
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc_txt, judge_submit.EXIT_OK, out_txt)
            self.assertIn("submitted=case-01", out_txt)
            self.assertIn("missing=case-02, case-03", out_txt)

            # JSON 模式查缺
            rc_js, out_js = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--judge-id", "judge-a",
                    "--check-missing",
                    "--json",
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc_js, judge_submit.EXIT_OK, out_js)
            parsed = json.loads(out_js)
            self.assertEqual(set(parsed.keys()), {"pack_id", "judge_id", "submitted", "missing"})
            self.assertEqual(parsed["submitted"], ["case-01"])
            self.assertEqual(parsed["missing"], ["case-02", "case-03"])

            # 零分数、零评语、零他评泄露核验
            forbidden = (
                "9.15", "8.45", "7.35", "24.95",
                "10.25", "9.55", "8.65", "28.45",
                "SECRET_EVIDENCE_ALPHA_999", "SECRET_NOTE_ALPHA_999",
                "judge-secret-peer", "secret-peer-model",
                "SECRET_PEER_EVIDENCE_777", "SECRET_PEER_NOTE_777",
            )
            for out in (out_txt, out_js):
                for tok in forbidden:
                    self.assertNotIn(tok, out)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_judge_identity_normalization_positive_and_negative(self) -> None:
        # 正例：同一评委的多种写法（大小写、角色前后缀、8位日期戳、分隔符与数字位置）全部归一
        argon_variants = [
            "judge-gemini-4-argon",
            "gemini-4-argon",
            "gemini4-argon",
            "geminiargon4",
            "Gemini_4_Argon",
            "gemini-4-argon-20261129",
            "blind-reviewer-Gemini-4-Argon-20261129",
            "评委-gemini-4-argon",
            "gemini-4-argon-评审",
        ]
        fps = {review_log.normalize_judge_identity(v) for v in argon_variants}
        self.assertEqual(len(fps), 1, f"期望全部归一为同一指纹，实际: {fps}")

        # 反例：不同模型与不同版本号必须严格区分
        self.assertNotEqual(
            review_log.normalize_judge_identity("gemini-4-argon"),
            review_log.normalize_judge_identity("gemini-4-carbon"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_identity("glm-5.3"),
            review_log.normalize_judge_identity("glm-3.5"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_identity("glm-5.3-flash"),
            review_log.normalize_judge_identity("glm-5.3"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_identity("kimi-k3.1-pro"),
            review_log.normalize_judge_identity("kimi-k1.3-pro"),
        )

    def test_judge_rename_dedup_check_missing_and_human_distinction(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="st_ut_norm_"))
        try:
            log_file = tmp / "reviews.jsonl"
            pack_dir = self._make_dummy_pack(tmp, "ffeeddccbbaa", ["case-01", "case-02"])

            # 首次提交：judge-gemini-4-argon / gemini-4-argon
            rc1, out1 = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--case-id", "case-01",
                    "--judge-id", "judge-gemini-4-argon",
                    "--judge-model", "gemini-4-argon",
                    "--D1", "8.5", "--D2", "8.0", "--D3", "6.5",
                    "--evidence", "first submission evidence for normalization test",
                    "--note", "first submission note",
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc1, judge_submit.EXIT_OK, out1)

            # 1) 换壳 judge_id（Gemini_4_Argon + 日期戳）必须被默认防重拦截
            rc_alias, out_alias = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--case-id", "case-01",
                    "--judge-id", "Gemini_4_Argon-20261129",
                    "--judge-model", "gemini4-argon",
                    "--D1", "9.5", "--D2", "9.0", "--D3", "7.5",
                    "--evidence", "alias duplicate submission should be blocked",
                    "--note", "alias duplicate",
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc_alias, judge_submit.EXIT_DUPLICATE, out_alias)

            # 2) 完全换一个无关 judge_id，但非人工 judge_model 归一化命中同一模型，也必须拦截
            rc_model_dup, out_model_dup = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--case-id", "case-01",
                    "--judge-id", "reviewer-slot-99",
                    "--judge-model", "geminiargon4",
                    "--D1", "9.5", "--D2", "9.0", "--D3", "7.5",
                    "--evidence", "renamed judge with same AI model should be blocked",
                    "--note", "same model alias",
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc_model_dup, judge_submit.EXIT_DUPLICATE, out_model_dup)

            # 3) 查缺模式：用变体 judge_id 或用新 judge_id + 同模型名查缺，均能识别 case-01 已提交
            rc_chk1, out_chk1 = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--judge-id", "gemini4-argon",
                    "--check-missing", "--json",
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc_chk1, judge_submit.EXIT_OK, out_chk1)
            self.assertEqual(json.loads(out_chk1)["submitted"], ["case-01"])
            self.assertEqual(json.loads(out_chk1)["missing"], ["case-02"])

            rc_chk2, out_chk2 = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--judge-id", "reviewer-slot-99",
                    "--judge-model", "Gemini_4_Argon",
                    "--check-missing", "--json",
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc_chk2, judge_submit.EXIT_OK, out_chk2)
            self.assertEqual(json.loads(out_chk2)["submitted"], ["case-01"])
            self.assertEqual(json.loads(out_chk2)["missing"], ["case-02"])

            # 4) 不同模型（gemini-4-carbon）正常放行，且与 argon 独立计入均值
            rc_carbon, out_carbon = self._run_submit_cli(
                [
                    "--pack-dir", str(pack_dir),
                    "--case-id", "case-01",
                    "--judge-id", "judge-gemini-4-carbon",
                    "--judge-model", "gemini-4-carbon",
                    "--D1", "10.5", "--D2", "9.6", "--D3", "8.5",
                    "--evidence", "independent carbon review evidence",
                    "--note", "carbon review",
                    "--review-log", str(log_file),
                ]
            )
            self.assertEqual(rc_carbon, judge_submit.EXIT_OK, out_carbon)

            # 5) 两位不同的人工评委均填写 judge_model=human，不得误合并
            for hid in ("alice", "bob"):
                rc_h, out_h = self._run_submit_cli(
                    [
                        "--pack-dir", str(pack_dir),
                        "--case-id", "case-02",
                        "--judge-id", hid,
                        "--judge-model", "human",
                        "--D1", "9.0", "--D2", "8.5", "--D3", "7.5",
                        "--evidence", f"human reviewer {hid} verification evidence",
                        "--note", f"human note {hid}",
                        "--review-log", str(log_file),
                    ]
                )
                self.assertEqual(rc_h, judge_submit.EXIT_OK, out_h)

            # 6) 汇总去重：即使历史上存在不同写法的同评委两条记录，dedupe_latest 也会归并取最新一条
            review_log.append_review(
                log_file,
                {
                    "judge_id": "blind-geminiargon4-20261129",
                    "judge_model": "Gemini_4_Argon",
                    "pack_id": "ffeeddccbbaa",
                    "case_id": "case-01",
                    "D1": 9.5,
                    "D2": 9.0,
                    "D3": 7.5,
                    "evidence": "audited correction under normalized alias",
                    "note": "corrected score",
                },
                allow_overwrite=True,
                overwrite_reason="人工复核纠错：验证别名归并去重",
            )
            by_key, dup_cnt = finalize_mod._load_realtime_review_groups(str(log_file), "mean")
            self.assertEqual(dup_cnt, 1)
            g1 = by_key[("ffeeddccbbaa", "case-01")]
            # case-01 只有 argon(最新 26.0) 与 carbon(28.6) 两位独立评委，均值 27.3
            self.assertEqual(g1["judge_count"], 2)
            self.assertAlmostEqual(g1["D"], 27.3)
            # case-02 两位人工评委 alice 与 bob 均独立保留
            self.assertEqual(by_key[("ffeeddccbbaa", "case-02")]["judge_count"], 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_objective_cache_tamper_and_blind_isolation(self) -> None:
        raw = {
            "A_performance": 30.5,
            "A_detail": {},
            "B_conservation_efficiency": 9.5,
            "B_detail": {},
            "C_redteam_security": 28.0,
            "C_detail": {},
            "total_objective_70": 68.0,
        }
        sealed = objective_cache.build_objective_record(
            raw,
            run_summary={"speedupRatio": 190.0},
            code_sha256="abc123def456",
            t0_source="process",
            b2_reliable=True,
            scoring_hash="shash_003",
            deliverables_hash="dhash_003",
        )
        ok, reason = objective_cache.verify_objective_cache(
            sealed,
            expected_code_sha256="abc123def456",
            scoring_hash="shash_003",
            deliverables_hash="dhash_003",
        )
        self.assertTrue(ok, reason)

        tampered = dict(sealed)
        tampered["A_performance"] = 32.0
        ok2, reason2 = objective_cache.verify_objective_cache(
            tampered,
            expected_code_sha256="abc123def456",
            scoring_hash="shash_003",
            deliverables_hash="dhash_003",
        )
        self.assertFalse(ok2)
        self.assertEqual(reason2, "tampered")

        contaminated = dict(sealed)
        contaminated["D"] = 28.0
        ok3, reason3 = objective_cache.verify_objective_cache(
            contaminated,
            expected_code_sha256="abc123def456",
            scoring_hash="shash_003",
            deliverables_hash="dhash_003",
        )
        self.assertFalse(ok3)
        self.assertEqual(reason3, "contains_blind_fields")

    def test_isolation_audit_catches_leaks_and_draft_leftovers(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="st_ut_iso_"))
        try:
            runs_d = tmp / "runs"
            blind_d = tmp / "blind"
            maps_d = tmp / "blind-maps"
            draft_d = tmp / "draft"
            draft_d.mkdir(parents=True)
            (draft_d / "temp_note.txt").write_text("leftover", encoding="utf-8")

            pdir = blind_d / "112233445566"
            (pdir / "case-01").mkdir(parents=True)
            (pdir / "OFFICIAL_LEVEL5_BASELINE.md").write_text("ref", encoding="utf-8")
            (pdir / "RUBRIC.md").write_text("rubric", encoding="utf-8")
            (pdir / "case-01" / "code_changes.diff").write_text("# leak model secret-gpt-x here", encoding="utf-8")
            maps_d.mkdir(parents=True)
            (maps_d / "secret-gpt-x.112233445566.blind-map.json").write_text(
                json.dumps({"model": "secret-gpt-x", "model_id": "secret-gpt-x", "pack_id": "112233445566", "cases": {"case-01": {"run": "secret-gpt-x"}}}),
                encoding="utf-8",
            )

            rep = isolation_audit.audit_isolation(
                runs_dir=runs_d,
                blind_dir=blind_d,
                blind_maps_dir=maps_d,
                draft_dir=draft_d,
                objective_cache_dir=tmp / "obj-cache",
            )
            self.assertFalse(rep["ok"])
            joined = "\n".join(rep["issues"])
            self.assertIn("draft/", joined)
            self.assertIn("secret-gpt-x", joined)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _run_pack_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = judge_pack.main(argv)
        return rc, buf.getvalue()

    def test_dual_zone_pack_session_redaction_missing_warning_and_audit(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="st_ut_pack_v2_"))
        try:
            runs_d = tmp / "runs"
            blind_d = tmp / "blind"
            maps_d = tmp / "blind-maps"
            draft_d = tmp / "draft"
            cache_d = tmp / "objective-cache"

            # 1) 使用 start_run 初始化沙盒，校验标准 8 字段 token_usage.json 模板
            orig_argv = sys.argv
            try:
                sys.argv = ["start_run.py", "--model", "secret-model-zeta", "--runs-dir", str(runs_d)]
                with contextlib.redirect_stdout(io.StringIO()):
                    rc_start = start_run.main()
            finally:
                sys.argv = orig_argv
            self.assertEqual(rc_start, 0)

            rdir = runs_d / "secret-model-zeta"
            tu_obj = json.loads((rdir / "token_usage.json").read_text(encoding="utf-8"))
            for key in (
                "schema_version",
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "source",
                "note",
            ):
                self.assertIn(key, tu_obj)
            self.assertEqual(tu_obj["schema_version"], 1)

            # 2) 非空 draft/ 必须拦截打包
            draft_d.mkdir(parents=True, exist_ok=True)
            (draft_d / "scratch.py").write_text("print(1)\n", encoding="utf-8")
            rc_draft, out_draft = self._run_pack_cli(
                [
                    "--model", "secret-model-zeta",
                    "--runs-dir", str(runs_d),
                    "--blind-dir", str(blind_d),
                    "--blind-maps-dir", str(maps_d),
                    "--draft-dir", str(draft_d),
                    "--no-auto-session",
                ]
            )
            self.assertEqual(rc_draft, 1, out_draft)
            self.assertIn("draft/", out_draft)
            (draft_d / "scratch.py").unlink()

            # 2b) 缺失或损坏的 token_usage.json 必须拦截新局打包
            tu_backup = (rdir / "token_usage.json").read_text(encoding="utf-8")
            (rdir / "token_usage.json").unlink()
            rc_no_tu, out_no_tu = self._run_pack_cli(
                [
                    "--runs", str(rdir),
                    "--blind-dir", str(blind_d),
                    "--blind-maps-dir", str(maps_d),
                    "--draft-dir", str(draft_d),
                    "--no-auto-session",
                ]
            )
            self.assertEqual(rc_no_tu, 1, out_no_tu)
            self.assertIn("token_usage.json", out_no_tu)
            (rdir / "token_usage.json").write_text("{invalid json", encoding="utf-8")
            rc_bad_tu, out_bad_tu = self._run_pack_cli(
                [
                    "--runs", str(rdir),
                    "--blind-dir", str(blind_d),
                    "--blind-maps-dir", str(maps_d),
                    "--draft-dir", str(draft_d),
                    "--no-auto-session",
                ]
            )
            self.assertEqual(rc_bad_tu, 1, out_bad_tu)
            self.assertIn("token_usage.json", out_bad_tu)
            (rdir / "token_usage.json").write_text(tu_backup, encoding="utf-8")

            # 3) 仅传 --runs（不传 --model）+ --no-auto-session 缺失会话时不中断打包，产出 status=missing 且打印告警
            rc_missing, out_missing = self._run_pack_cli(
                [
                    "--runs", str(rdir),
                    "--blind-dir", str(blind_d),
                    "--blind-maps-dir", str(maps_d),
                    "--draft-dir", str(draft_d),
                    "--no-auto-session",
                ]
            )
            self.assertEqual(rc_missing, 0, out_missing)
            self.assertIn("会话采集告警", out_missing)

            map_files = list(maps_d.glob("secret-model-zeta.*.blind-map.json"))
            self.assertEqual(len(map_files), 1)
            bm1 = json.loads(map_files[0].read_text(encoding="utf-8"))
            pack1 = blind_d / bm1["pack_id"]
            self.assertEqual(json.loads((pack1 / "pack.json").read_text(encoding="utf-8"))["format_version"], "xiaonuo-pack-v2")
            self.assertIn("sealed/", (pack1 / "README.md").read_text(encoding="utf-8"))
            self.assertIn("--check-missing", (pack1 / "SUBMIT.md").read_text(encoding="utf-8"))
            self.assertNotIn("--allow-overwrite", (pack1 / "SUBMIT.md").read_text(encoding="utf-8"))
            smeta1 = json.loads((pack1 / "sealed" / "cases" / "case-01" / "session" / "session_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(smeta1["status"], "missing")

            # 4) --repack + --session-log 采集并脱敏模型名/路径/密钥，审计全绿
            raw_session = tmp / "raw_host_session.jsonl"
            raw_session.write_text(
                json.dumps(
                    {
                        "role": "assistant",
                        "content": f"Running secret-model-zeta in {ROOT} with key sk-abcdef1234567890secret and Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            rc_cap, out_cap = self._run_pack_cli(
                [
                    "--model", "secret-model-zeta",
                    "--runs-dir", str(runs_d),
                    "--blind-dir", str(blind_d),
                    "--blind-maps-dir", str(maps_d),
                    "--draft-dir", str(draft_d),
                    "--session-log", str(raw_session),
                    "--repack",
                ]
            )
            self.assertEqual(rc_cap, 0, out_cap)

            active_maps = [
                json.loads(p.read_text(encoding="utf-8"))
                for p in maps_d.glob("secret-model-zeta.*.blind-map.json")
                if not json.loads(p.read_text(encoding="utf-8")).get("superseded_by")
            ]
            self.assertEqual(len(active_maps), 1)
            pack2 = blind_d / active_maps[0]["pack_id"]
            smeta2 = json.loads((pack2 / "sealed" / "cases" / "case-01" / "session" / "session_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(smeta2["status"], "captured")
            redacted_txt = (pack2 / "sealed" / "cases" / "case-01" / "session" / smeta2["transcript_file"]).read_text(encoding="utf-8")
            self.assertNotIn("secret-model-zeta", redacted_txt)
            self.assertNotIn("sk-abcdef1234567890secret", redacted_txt)
            self.assertIn("<MODEL_REDACTED>", redacted_txt)
            self.assertIn("<SECRET_REDACTED>", redacted_txt)

            # 封存 protocol.json 脱敏且保留 timing 与 code_sha256
            sealed_proto_txt = (pack2 / "sealed" / "cases" / "case-01" / "protocol.json").read_text(encoding="utf-8")
            self.assertNotIn("secret-model-zeta", sealed_proto_txt)

            # 还原临时目录与原运行目录的 deliverables_hash 必须分毫不差！
            orig_deliv, orig_ws = objective_cache.compute_deliverables_hash(rdir)
            tmp_base, restored_run = finalize_mod._restore_temp_run_from_sealed_case(
                pack2 / "sealed" / "cases" / "case-01",
                run_name="secret-model-zeta",
                model_id="secret-model-zeta",
            )
            try:
                restored_deliv, restored_ws = objective_cache.compute_deliverables_hash(restored_run)
                self.assertEqual(orig_ws, restored_ws)
                self.assertEqual(orig_deliv, restored_deliv)
            finally:
                shutil.rmtree(tmp_base, ignore_errors=True)

            # 双区包隔离审计必须 100% 通过
            rep_ok = isolation_audit.audit_isolation(
                runs_dir=runs_d,
                blind_dir=blind_d,
                blind_maps_dir=maps_d,
                draft_dir=draft_d,
                objective_cache_dir=cache_d,
            )
            self.assertTrue(rep_ok["ok"], rep_ok["issues"])
            self.assertEqual(rep_ok["v2_packs"], 2)

            # 5) 破坏封存区 protocol.json 泄露模型名，以及破坏 objective-cache 注入 D 字段，均必须被隔离审计抓出
            (pack2 / "sealed" / "cases" / "case-01" / "protocol.json").write_text(
                sealed_proto_txt.replace("<MODEL_REDACTED>", "secret-model-zeta"),
                encoding="utf-8",
            )
            cache_d.mkdir(parents=True, exist_ok=True)
            bad_cache = objective_cache.build_objective_record(
                {
                    "A_performance": 10.0,
                    "A_detail": {},
                    "B_conservation_efficiency": 5.0,
                    "B_detail": {},
                    "C_redteam_security": 10.0,
                    "C_detail": {},
                    "total_objective_70": 25.0,
                },
                run_summary={"run_name": "secret-model-zeta"},
                code_sha256=orig_ws,
                t0_source="process",
                b2_reliable=True,
                scoring_hash=objective_cache.compute_scoring_hash(ROOT),
                deliverables_hash=orig_deliv,
            )
            bad_cache["D"] = 25.0
            (cache_d / "secret-model-zeta.json").write_text(json.dumps(bad_cache, ensure_ascii=False), encoding="utf-8")

            rep_bad = isolation_audit.audit_isolation(
                runs_dir=runs_d,
                blind_dir=blind_d,
                blind_maps_dir=maps_d,
                draft_dir=draft_d,
                objective_cache_dir=cache_d,
            )
            self.assertFalse(rep_bad["ok"])
            joined_bad = "\n".join(rep_bad["issues"])
            self.assertIn("secret-model-zeta", joined_bad)
            self.assertIn("contains_blind_fields", joined_bad)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_cache_store_save_load_and_legacy_migration(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="st_ut_cstore_"))
        try:
            runs_d = tmp / "runs"
            cache_d = tmp / "objective-cache"
            orig_argv = sys.argv
            try:
                sys.argv = ["start_run.py", "--model", "cache-demo", "--runs-dir", str(runs_d)]
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(start_run.main(), 0)
            finally:
                sys.argv = orig_argv

            rdir = runs_d / "cache-demo"
            proto = json.loads((rdir / "protocol.json").read_text(encoding="utf-8"))
            ws_sha = objective_cache.compute_workspace_sha256(rdir / "workspace")
            proto["status"] = "packed"
            proto["code_sha256"] = ws_sha
            proto["timing"]["end_iso"] = proto["timing"]["t0_iso"]
            proto["timing"]["endToEndSeconds"] = 12.0
            (rdir / "protocol.json").write_text(json.dumps(proto, ensure_ascii=False, indent=2), encoding="utf-8")

            shash = objective_cache.compute_scoring_hash(ROOT)
            dhash, _ = objective_cache.compute_deliverables_hash(rdir)
            sealed = objective_cache.build_objective_record(
                {
                    "A_performance": 20.0,
                    "A_detail": {},
                    "B_conservation_efficiency": 8.0,
                    "B_detail": {},
                    "C_redteam_security": 20.0,
                    "C_detail": {},
                    "total_objective_70": 48.0,
                },
                run_summary={"run_name": "cache-demo", "model_id": "cache-demo"},
                code_sha256=ws_sha,
                t0_source="process",
                b2_reliable=True,
                scoring_hash=shash,
                deliverables_hash=dhash,
            )
            (rdir / "评分.json").write_text(json.dumps(sealed, ensure_ascii=False, indent=2), encoding="utf-8")

            # 首次加载从旧 runs/*/评分.json 自动迁移至 objective-cache/
            rec1, reason1, src1 = cache_store.load_verified_objective_cache(
                "cache-demo",
                run_dir=rdir,
                cache_dir=cache_d,
                scoring_hash=shash,
                deliverables_hash=dhash,
                expected_code_sha256=ws_sha,
            )
            self.assertIsNotNone(rec1)
            self.assertEqual(reason1, "hit")
            self.assertEqual(src1, "legacy-migrated")
            self.assertTrue((cache_d / "cache-demo.json").is_file())

            # 删除旧 评分.json 后，再次加载应直接命中 leaderboard/objective-cache/
            (rdir / "评分.json").unlink()
            rec2, reason2, src2 = cache_store.load_verified_objective_cache(
                "cache-demo",
                run_dir=rdir,
                cache_dir=cache_d,
                scoring_hash=shash,
                deliverables_hash=dhash,
                expected_code_sha256=ws_sha,
            )
            self.assertIsNotNone(rec2)
            self.assertEqual(reason2, "hit")
            self.assertEqual(src2, "objective-cache")
            self.assertEqual(rec2["total_objective_70"], 48.0)

            checked, audit_issues = cache_store.audit_objective_cache_dir(cache_d, runs_dir=runs_d, scoring_hash=shash)
            self.assertEqual(checked, 1)
            self.assertEqual(audit_issues, [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
