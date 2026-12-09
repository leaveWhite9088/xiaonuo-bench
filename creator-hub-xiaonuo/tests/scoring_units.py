#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""计分插值、WCAG 木桶对比度、空闲 rAF 惩罚、A 得分率封顶、评审防重与隔离脱敏单元测试（tests/scoring_units.py）。"""
from __future__ import annotations

from pathlib import Path
import json
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "scoring"))
sys.path.insert(0, str(ROOT / "tools"))

import finalize  # noqa: E402
import isolation_audit  # noqa: E402
import metrics  # noqa: E402
from model_identity import canonical_model_id, matches_batch_run, sanitize_run_name  # noqa: E402
import review_log  # noqa: E402


class TestScoringAndInfra(unittest.TestCase):
    def test_wcag_and_barrel_contrast(self):
        self.assertEqual(metrics.wcag_contrast_ratio([0, 0, 0], [255, 255, 255]), 21.0)
        self.assertEqual(metrics.wcag_contrast_ratio([120, 120, 120], [120, 120, 120]), 1.0)
        low_dark_cr = metrics.wcag_contrast_ratio([92, 92, 92], [24, 24, 24])
        self.assertLess(low_dark_cr, 3.0)
        high_dark_cr = metrics.wcag_contrast_ratio([241, 245, 249], [14, 18, 24])
        self.assertGreater(high_dark_cr, 13.0)

        # 验证木桶对比度：若 8 个角色满分 1.0，但 1 个角色（如激活态按钮白字浅黄底）为 0.0，得分被短板显著拉低
        skewed = [1.0] * 8 + [0.0]
        barrel = metrics.barrel_score_ratio(skewed, min_weight=0.55)
        self.assertLess(barrel, 0.45)
        self.assertAlmostEqual(metrics.barrel_score_ratio([1.0] * 9, min_weight=0.55), 1.0, places=4)

    def test_b_capped_by_a_halflife_and_idle_raf_penalty(self):
        cfg = metrics.load_config()
        half_a_report = {
            "page_loadable": True,
            "not_implemented": False,
            "wave1": {
                "a1_checks": [{"id": "a1", "score_ratio": 0.5, "weight": 1.0}],
                "a2_checks": [{"id": "a2", "score_ratio": 0.5, "weight": 1.0}],
                "a3_checks": [{"id": "a3", "score_ratio": 0.5, "weight": 1.0}],
                "a4_checks": [{"id": "a4", "score_ratio": 0.5, "weight": 1.0}],
            },
            "wave2": {
                "c1_checks": [{"id": "c1", "score_ratio": 1.0, "weight": 1.0}],
                "c3_checks": [{"id": "c3", "score_ratio": 1.0, "weight": 1.0}],
            },
            "wave3": {
                "c2_checks": [{"id": "c2", "score_ratio": 1.0, "weight": 1.0}],
                "performance": {
                    "first_paint_ms": 80.0,
                    "search_p95_ms": 10.0,
                    "scroll_frame_p95_ms": 16.0,
                    "has_idle_raf_loop": False,
                },
            },
        }
        full_a_report = json.loads(json.dumps(half_a_report))
        for k in ("a1_checks", "a2_checks", "a3_checks", "a4_checks"):
            full_a_report["wave1"][k][0]["score_ratio"] = 1.0

        sc = metrics.compute_scores(half_a_report, timing={"endToEndSeconds": 300.0}, cfg=cfg)
        self.assertEqual(sc["A_outcome"], 15.0)
        self.assertAlmostEqual(sc["B_detail"]["cap_factor"], 0.5, places=3)
        self.assertEqual(sc["B_detail"]["B1_perf5"], 2.5)
        self.assertEqual(sc["B_detail"]["B2_time10"], 5.0)
        self.assertEqual(sc["B_efficiency"], 7.5)

        # 验证 v4.0 满分 A 时，超过 18 分钟免费窗一个半衰期（18 + 24 = 42 分钟 = 2520 秒），B2 衰减至 5.0 分
        sc_half = metrics.compute_scores(full_a_report, timing={"endToEndSeconds": 2520.0}, cfg=cfg)
        self.assertEqual(sc_half["A_outcome"], 30.0)
        self.assertEqual(sc_half["B_detail"]["B2_time10"], 5.0)
        self.assertEqual(sc_half["B_detail"]["B1_perf5"], 5.0)

        # 验证空闲无限 requestAnimationFrame 空转循环惩罚（乘 0.60 => 5.0 * 0.60 = 3.0）
        raf_bad = json.loads(json.dumps(full_a_report))
        raf_bad["wave3"]["performance"]["has_idle_raf_loop"] = True
        sc_raf = metrics.compute_scores(raf_bad, timing={"endToEndSeconds": 300.0}, cfg=cfg)
        self.assertEqual(sc_raf["B_detail"]["B1_perf5"], 3.0)

    def test_sequential_chain_gates(self):
        chain = [
            {"id": "A3.1", "score_ratio": 1.0, "weight": 2.4},
            {"id": "A3.2", "score_ratio": 0.4, "weight": 3.0},
            {"id": "A3.3", "score_ratio": 1.0, "weight": 3.1},
            {"id": "A3.4", "score_ratio": 0.8, "weight": 2.5},
        ]
        gated, brk = metrics.apply_chain_gates(chain, pass_threshold=0.55, broken_mult=0.20, enabled=True)
        self.assertEqual(brk, "A3.2")
        self.assertAlmostEqual(gated[0]["score_ratio"], 1.0, places=4)
        self.assertAlmostEqual(gated[1]["score_ratio"], 0.4, places=4)
        self.assertAlmostEqual(gated[2]["score_ratio"], 0.2, places=4)
        self.assertEqual(gated[2]["gated_by"], "A3.2")
        self.assertAlmostEqual(gated[3]["score_ratio"], 0.16, places=4)
        # 验证幂等性：重复应用不会二次连乘 0.20
        gated_again, brk2 = metrics.apply_chain_gates(gated, pass_threshold=0.55, broken_mult=0.20, enabled=True)
        self.assertEqual(brk2, "A3.2")
        self.assertAlmostEqual(gated_again[2]["score_ratio"], 0.2, places=4)

    def test_unimplemented_zero(self):
        sc = metrics.compute_scores({"page_loadable": True, "not_implemented": True})
        self.assertTrue(sc["not_implemented"])
        self.assertEqual(sc["total_objective_70"], 0.0)

    def test_model_identity(self):
        self.assertEqual(canonical_model_id("DeepSeek-R1-s1"), "deepseek-r1")
        self.assertEqual(canonical_model_id("deepseek-r1"), "deepseek-r1")
        self.assertEqual(canonical_model_id("kimi-k3"), "kimi-k3")
        self.assertEqual(canonical_model_id("kimi-k3-s1"), "kimi-k3")
        self.assertEqual(canonical_model_id("gemini-4-carbon（Max）-run2"), "gemini-4-carbon（max）")
        self.assertTrue(matches_batch_run("demo-s1", "demo-s1"))
        with self.assertRaises(ValueError):
            sanitize_run_name("../escape")

    def test_review_log_and_isolation_leak_detection(self):
        tmp = Path(tempfile.mkdtemp(prefix="ch_unit_"))
        try:
            log_p = tmp / "reviews.jsonl"
            r1 = review_log.append_review(
                log_p,
                {
                    "judge_id": "j1",
                    "judge_model": "opus",
                    "pack_id": "p123",
                    "case_id": "case-01",
                    "D1": 9.0,
                    "D2": 8.0,
                    "D3": 7.5,
                    "evidence": "[S01] code/app.js:10",
                    "note": "minor mobile toc issue",
                },
            )
            self.assertEqual(r1["total"], 24.5)
            with self.assertRaises(review_log.DuplicateReviewError):
                review_log.append_review(
                    log_p,
                    {
                        "judge_id": "j1",
                        "judge_model": "opus",
                        "pack_id": "p123",
                        "case_id": "case-01",
                        "D1": 10.0,
                        "D2": 9.0,
                        "D3": 8.0,
                    },
                )
            review_log.append_review(
                log_p,
                {
                    "judge_id": "j2",
                    "judge_model": "gemini",
                    "pack_id": "p123",
                    "case_id": "case-01",
                    "D1": 7.0,
                    "D2": 6.0,
                    "D3": 6.5,
                },
            )
            agg = review_log.aggregate_reviews(review_log.read_reviews(log_p), mode="mean")
            self.assertEqual(len(agg), 1)
            self.assertEqual(agg[0]["D1"], 8.0)
            self.assertEqual(agg[0]["D2"], 7.0)
            self.assertEqual(agg[0]["D3"], 7.0)
            self.assertEqual(agg[0]["D"], 22.0)

            blind_dir = tmp / "blind"
            bmaps_dir = tmp / "blind-maps"
            pdir = blind_dir / "pack99"
            (pdir / "case-01").mkdir(parents=True)
            bmaps_dir.mkdir(parents=True)
            (bmaps_dir / "secretmodel.pack99.blind-map.json").write_text(
                json.dumps({"model": "SecretModelX", "model_id": "secretmodelx", "pack_id": "pack99", "cases": {"case-01": {"run": "SecretModelX-s1"}}}),
                encoding="utf-8",
            )
            (pdir / "case-01" / "code").mkdir(parents=True, exist_ok=True)
            (pdir / "case-01" / "code" / "app.js").write_text("// 由 SecretModelX 生成，total_objective_70=68", encoding="utf-8")
            (pdir / "case-01" / "code" / "mock_backend.js").write_text("// tampered mock backend", encoding="utf-8")
            rep = isolation_audit.audit_isolation(
                runs_dir=tmp / "runs",
                blind_dir=blind_dir,
                blind_maps_dir=bmaps_dir,
                draft_dir=tmp / "draft",
            )
            self.assertFalse(rep["ok"])
            joined = "\n".join(rep["issues"])
            self.assertIn("缺少完整《交互状态连环画》", joined)
            self.assertIn("泄露模型或运行身份标识", joined)
            self.assertIn("total_objective_70", joined)
            self.assertIn("mock_backend.js 缺失或与官方只读原件不一致", joined)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_objective_cache_fingerprint_and_live_blind_overwrite(self):
        tmp = Path(tempfile.mkdtemp(prefix="ch_cache_"))
        try:
            rdir = tmp / "demo-s1"
            rdir.mkdir(parents=True)
            for fn in ("result.json", "audit_report.md", "wave_trace.jsonl"):
                (rdir / fn).write_text("ok", encoding="utf-8")
            (rdir / "评分.json").write_text(
                json.dumps(
                    {
                        "env_commit": "env_hash_v1",
                        "code_sha256": "code_hash_v1",
                        "A_outcome": 20.0,
                        "B_efficiency": 8.0,
                        "C_quality": 19.0,
                        "total_objective_70": 47.0,
                    }
                ),
                encoding="utf-8",
            )
            # 1. 双指纹完全匹配时可直接复用客观分缓存
            ok, sc, _ = finalize.can_reuse_objective_cache(rdir, "env_hash_v1", "code_hash_v1")
            self.assertTrue(ok)
            self.assertEqual(sc["total_objective_70"], 47.0)

            # 2. 评分脚本/配置指纹变动或交付物快照哈希变动时必须拒绝缓存
            ok_env, _, _ = finalize.can_reuse_objective_cache(rdir, "env_hash_v2", "code_hash_v1")
            self.assertFalse(ok_env)
            ok_code, _, _ = finalize.can_reuse_objective_cache(rdir, "env_hash_v1", "code_hash_v2")
            self.assertFalse(ok_code)

            # 3. 盲评显式纠错必须带非空更正原因，落盘保留追溯链并在聚合时实时取最新打分
            log_p = tmp / "reviews.jsonl"
            first = review_log.append_review(
                log_p,
                {"judge_id": "j1", "judge_model": "m", "pack_id": "p1", "case_id": "case-01", "D1": 7.0, "D2": 7.0, "D3": 7.0},
                reject_duplicate=True,
            )
            with self.assertRaises(review_log.ReviewLogError):
                review_log.append_review(
                    log_p,
                    {"judge_id": "j1", "judge_model": "m", "pack_id": "p1", "case_id": "case-01", "D1": 9.0, "D2": 9.5, "D3": 9.0},
                    allow_overwrite=True,
                )
            second = review_log.append_review(
                log_p,
                {"judge_id": "j1", "judge_model": "m", "pack_id": "p1", "case_id": "case-01", "D1": 9.0, "D2": 9.5, "D3": 9.0},
                allow_overwrite=True,
                overwrite_reason="复核连环画截图后修正硬事实漏判",
            )
            self.assertEqual(second["supersedes_review_id"], first["review_id"])
            self.assertEqual(second["overwrite_reason"], "复核连环画截图后修正硬事实漏判")
            all_rows = review_log.read_reviews(log_p)
            self.assertEqual(len(all_rows), 2)
            self.assertEqual(all_rows[0]["review_id"], first["review_id"])
            used, dups = review_log.dedupe_latest(all_rows)
            self.assertEqual(dups, 1)
            agg = review_log.aggregate_reviews(used, mode="mean")
            self.assertEqual(agg[0]["D"], 27.5)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_judge_submit_cli_anti_duplicate_correction_and_missing_query(self):
        tmp = Path(tempfile.mkdtemp(prefix="ch_submit_cli_"))
        try:
            pack_dir = tmp / "blind" / "pack7788"
            pack_dir.mkdir(parents=True)
            manifest = {
                "schema_version": 2,
                "benchmark_version": "xiaonuo-v4.0",
                "pack_id": "pack7788",
                "blind": True,
                "rubric": "RUBRIC.md",
                "cases": [
                    {"case_id": "case-01"},
                    {"case_id": "case-02"},
                    {"case_id": "case-03"},
                ],
            }
            (pack_dir / "pack.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            log_p = tmp / "reviews.jsonl"
            submit_py = str(ROOT / "src" / "scoring" / "judge_submit.py")

            def run_submit(*extra_args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, submit_py, "--pack-dir", str(pack_dir), "--review-log", str(log_p), *extra_args],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )

            # 0) 其他评委先提交 case-01 / case-02（包含特征分数与评语，用于后续查缺防泄密校验）
            r_other1 = run_submit(
                "--case-id", "case-01", "--judge-id", "judge-other-secret", "--judge-model", "other-family-x",
                "--D1", "8.7", "--D2", "8.4", "--D3", "7.9",
                "--evidence", "[S01][S03] OTHER_SECRET_EVIDENCE_TOKEN",
                "--note", "OTHER_SECRET_NOTE_TOKEN",
            )
            self.assertEqual(r_other1.returncode, 0, r_other1.stdout + r_other1.stderr)
            r_other2 = run_submit(
                "--case-id", "case-02", "--judge-id", "judge-other-secret", "--judge-model", "other-family-x",
                "--D1", "6.3", "--D2", "6.2", "--D3", "6.1",
                "--evidence", "[S02][S05] OTHER_SECRET_EVIDENCE_2",
                "--note", "OTHER_SECRET_NOTE_2",
            )
            self.assertEqual(r_other2.returncode, 0, r_other2.stdout + r_other2.stderr)

            # 1) 目标评委首次提交 case-01 成功
            r1 = run_submit(
                "--case-id", "case-01", "--judge-id", "judge-alpha", "--judge-model", "model-a",
                "--D1", "7.5", "--D2", "7.2", "--D3", "7.1",
                "--evidence", "[S01][S07] ALPHA_EVIDENCE_FIRST",
                "--note", "ALPHA_NOTE_FIRST",
            )
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            rows_after_first = review_log.read_reviews(log_p)
            first_alpha = [x for x in rows_after_first if x["judge_id"] == "judge-alpha"][0]

            # 2) 默认重复提交被退出码 2 拒绝，且不追加新行
            r_dup = run_submit(
                "--case-id", "case-01", "--judge-id", "judge-alpha", "--judge-model", "model-a",
                "--D1", "9.0", "--D2", "9.0", "--D3", "9.0",
                "--evidence", "[S01][S07] ALPHA_EVIDENCE_DUP",
                "--note", "ALPHA_NOTE_DUP",
            )
            self.assertEqual(r_dup.returncode, 2)
            self.assertIn("重复拒绝", r_dup.stdout)
            self.assertEqual(len(review_log.read_reviews(log_p)), 3)

            # 3) 仅开启 --allow-overwrite 但缺少或空白 --overwrite-reason 必须被拒绝
            r_no_reason = run_submit(
                "--case-id", "case-01", "--judge-id", "judge-alpha", "--judge-model", "model-a",
                "--D1", "9.0", "--D2", "9.0", "--D3", "9.0",
                "--evidence", "[S01][S07] ALPHA_EVIDENCE_NOREASON",
                "--note", "ALPHA_NOTE_NOREASON",
                "--allow-overwrite",
            )
            self.assertEqual(r_no_reason.returncode, 1)
            r_blank_reason = run_submit(
                "--case-id", "case-01", "--judge-id", "judge-alpha", "--judge-model", "model-a",
                "--D1", "9.0", "--D2", "9.0", "--D3", "9.0",
                "--evidence", "[S01][S07] ALPHA_EVIDENCE_BLANK",
                "--note", "ALPHA_NOTE_BLANK",
                "--allow-overwrite", "--overwrite-reason", "   ",
            )
            self.assertEqual(r_blank_reason.returncode, 1)
            self.assertEqual(len(review_log.read_reviews(log_p)), 3)

            # 4) 带非空更正原因显式纠错成功落盘、保留历史行与追溯字段，并在汇总时实时生效
            r_fix = run_submit(
                "--case-id", "case-01", "--judge-id", "judge-alpha", "--judge-model", "model-a",
                "--D1", "9.3", "--D2", "9.1", "--D3", "8.9",
                "--evidence", "[S01][S03][S10] ALPHA_EVIDENCE_FIXED",
                "--note", "ALPHA_NOTE_FIXED",
                "--allow-overwrite", "--overwrite-reason", "人工复核确认 S03 图表清晰渲染，修正漏判",
            )
            self.assertEqual(r_fix.returncode, 0, r_fix.stdout + r_fix.stderr)
            all_rows = review_log.read_reviews(log_p)
            self.assertEqual(len(all_rows), 4)
            alpha_rows = [x for x in all_rows if x["judge_id"] == "judge-alpha"]
            self.assertEqual(len(alpha_rows), 2)
            self.assertEqual(alpha_rows[0]["review_id"], first_alpha["review_id"])
            self.assertEqual(alpha_rows[0]["D1"], 7.5)
            self.assertEqual(alpha_rows[1]["supersedes_review_id"], first_alpha["review_id"])
            self.assertEqual(alpha_rows[1]["overwrite_reason"], "人工复核确认 S03 图表清晰渲染，修正漏判")

            used, dups = review_log.dedupe_latest(all_rows)
            self.assertEqual(dups, 1)
            agg = review_log.aggregate_reviews(used, mode="mean")
            case1_agg = [g for g in agg if g["case_id"] == "case-01"][0]
            # mean(8.7, 9.3)=9.0, mean(8.4, 9.1)=8.75, mean(7.9, 8.9)=8.4 => total 26.15
            self.assertEqual(case1_agg["D1"], 9.0)
            self.assertEqual(case1_agg["D2"], 8.75)
            self.assertEqual(case1_agg["D3"], 8.4)
            self.assertEqual(case1_agg["D"], 26.15)

            # 5) 查缺模式返回准确清单且零分数、零评语、零其他评委泄露（文本与 JSON 均验证）
            r_miss_txt = run_submit("--missing", "--judge-id", "judge-alpha")
            self.assertEqual(r_miss_txt.returncode, 0, r_miss_txt.stdout + r_miss_txt.stderr)
            self.assertIn("case-01", r_miss_txt.stdout)
            self.assertIn("case-02", r_miss_txt.stdout)
            self.assertIn("case-03", r_miss_txt.stdout)
            for forbidden in (
                "judge-other-secret", "other-family-x", "OTHER_SECRET", "ALPHA_EVIDENCE",
                "ALPHA_NOTE", "8.7", "9.3", "26.15", "25.0", "overwrite_reason",
            ):
                self.assertNotIn(forbidden, r_miss_txt.stdout)

            r_miss_json = run_submit("--missing", "--judge-id", "judge-alpha", "--json")
            self.assertEqual(r_miss_json.returncode, 0, r_miss_json.stdout + r_miss_json.stderr)
            payload = json.loads(r_miss_json.stdout)
            self.assertEqual(
                set(payload.keys()),
                {"pack_id", "judge_id", "total_cases", "submitted_cases", "missing_cases"},
            )
            self.assertEqual(payload["pack_id"], "pack7788")
            self.assertEqual(payload["judge_id"], "judge-alpha")
            self.assertEqual(payload["total_cases"], 3)
            self.assertEqual(payload["submitted_cases"], ["case-01"])
            self.assertEqual(payload["missing_cases"], ["case-02", "case-03"])
            for forbidden in ("judge-other-secret", "OTHER_SECRET", "ALPHA_NOTE", "9.3", "8.7"):
                self.assertNotIn(forbidden, r_miss_json.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_judge_identity_normalization_and_anti_rename_dedupe(self):
        # 1) 正例：各类角色前后缀、大小写、分隔符、数字位置与 8 位日期戳均归一化为同一评委指纹
        argon_variants = [
            "judge-gemini-4-argon",
            "gemini-4-argon",
            "gemini4-argon",
            "geminiargon4",
            "Gemini_4_Argon",
            "gemini-4-argon-20261129",
            "reviewer-gemini-4-argon",
            "blind_judge_gemini-4-argon",
            "评委-gemini-4-argon",
            "gemini-4-argon-评审",
        ]
        norm_set = {review_log.normalize_judge_key(v) for v in argon_variants}
        self.assertEqual(len(norm_set), 1, f"期望全部归一化为同一指纹，实际：{norm_set}")

        # 2) 反例：不同模型与不同版本号必须严格区分
        self.assertNotEqual(
            review_log.normalize_judge_key("gemini-4-argon"),
            review_log.normalize_judge_key("gemini-4-carbon"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_key("glm-5.3"),
            review_log.normalize_judge_key("glm-3.5"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_key("deepseek-v4.1"),
            review_log.normalize_judge_key("deepseek-v1.4"),
        )

        tmp = Path(tempfile.mkdtemp(prefix="ch_norm_judge_"))
        try:
            log_p = tmp / "reviews.jsonl"
            # 首次提交：judge-slot-a + gemini-4-argon
            r1 = review_log.append_review(
                log_p,
                {
                    "judge_id": "judge-slot-a",
                    "judge_model": "gemini-4-argon",
                    "pack_id": "pack01",
                    "case_id": "case-01",
                    "D1": 8.0,
                    "D2": 8.0,
                    "D3": 8.0,
                },
            )
            # 换名重评（不同 judge_id，但非人工模型名归一化命中）必须被拒绝
            with self.assertRaises(review_log.DuplicateReviewError):
                review_log.append_review(
                    log_p,
                    {
                        "judge_id": "reviewer-slot-b",
                        "judge_model": "Gemini_4_Argon-20261129",
                        "pack_id": "pack01",
                        "case_id": "case-01",
                        "D1": 9.0,
                        "D2": 9.0,
                        "D3": 9.0,
                    },
                )
            # 换壳写法（judge_id 命中归一化模型名）必须被拒绝
            with self.assertRaises(review_log.DuplicateReviewError):
                review_log.append_review(
                    log_p,
                    {
                        "judge_id": "geminiargon4",
                        "judge_model": "human",
                        "pack_id": "pack01",
                        "case_id": "case-01",
                        "D1": 7.0,
                        "D2": 7.0,
                        "D3": 7.0,
                    },
                )
            # 不同模型（carbon）与不同版本（glm-5.3 vs glm-3.5）允许正常提交
            review_log.append_review(
                log_p,
                {
                    "judge_id": "judge-gemini-4-carbon",
                    "judge_model": "gemini-4-carbon",
                    "pack_id": "pack01",
                    "case_id": "case-01",
                    "D1": 8.5,
                    "D2": 8.5,
                    "D3": 8.5,
                },
            )
            review_log.append_review(
                log_p,
                {
                    "judge_id": "glm-5.3",
                    "judge_model": "glm-5.3",
                    "pack_id": "pack01",
                    "case_id": "case-01",
                    "D1": 7.5,
                    "D2": 7.5,
                    "D3": 7.5,
                },
            )
            review_log.append_review(
                log_p,
                {
                    "judge_id": "glm-3.5",
                    "judge_model": "glm-3.5",
                    "pack_id": "pack01",
                    "case_id": "case-01",
                    "D1": 7.0,
                    "D2": 7.0,
                    "D3": 7.0,
                },
            )

            # 人工评委仅按归一化评委标识防重，不按 human 模型名误合并
            review_log.append_review(
                log_p,
                {
                    "judge_id": "alice",
                    "judge_model": "human",
                    "pack_id": "pack01",
                    "case_id": "case-01",
                    "D1": 9.0,
                    "D2": 8.5,
                    "D3": 8.5,
                },
            )
            review_log.append_review(
                log_p,
                {
                    "judge_id": "bob",
                    "judge_model": "human",
                    "pack_id": "pack01",
                    "case_id": "case-01",
                    "D1": 8.2,
                    "D2": 8.3,
                    "D3": 8.4,
                },
            )
            with self.assertRaises(review_log.DuplicateReviewError):
                review_log.append_review(
                    log_p,
                    {
                        "judge_id": "评委-Alice-20261129",
                        "judge_model": "human",
                        "pack_id": "pack01",
                        "case_id": "case-01",
                        "D1": 9.5,
                        "D2": 9.5,
                        "D3": 9.5,
                    },
                )

            # 查缺模式同步比对归一化评委标识与非人工模型名
            prog_by_id = review_log.query_judge_progress(log_p, "pack01", ["case-01", "case-02"], "geminiargon4")
            self.assertEqual(prog_by_id["submitted_cases"], ["case-01"])
            self.assertEqual(prog_by_id["missing_cases"], ["case-02"])

            prog_by_model = review_log.query_judge_progress(
                log_p, "pack01", ["case-01", "case-02"], "fresh-alias", judge_model="Gemini_4_Argon-20261129"
            )
            self.assertEqual(prog_by_model["submitted_cases"], ["case-01"])
            self.assertEqual(prog_by_model["missing_cases"], ["case-02"])

            prog_human_other = review_log.query_judge_progress(
                log_p, "pack01", ["case-01", "case-02"], "charlie", judge_model="human"
            )
            self.assertEqual(prog_human_other["submitted_cases"], [])
            self.assertEqual(prog_human_other["missing_cases"], ["case-01", "case-02"])

            # 汇总去重：即使历史日志中同一模型换名出现多条，也自动归并保留最新一条不重复计分
            r2 = review_log.append_review(
                log_p,
                {
                    "judge_id": "reviewer-slot-b",
                    "judge_model": "gemini4-argon",
                    "pack_id": "pack01",
                    "case_id": "case-01",
                    "D1": 9.4,
                    "D2": 9.2,
                    "D3": 9.1,
                },
                allow_overwrite=True,
                overwrite_reason="维护侧复核纠错",
            )
            self.assertEqual(r2["supersedes_review_id"], r1["review_id"])
            used, dups = review_log.dedupe_latest(review_log.read_reviews(log_p))
            self.assertEqual(dups, 1)
            self.assertEqual(len(used), 6)
            argon_kept = [x for x in used if "argon" in x["judge_model"].lower()]
            self.assertEqual(len(argon_kept), 1)
            self.assertEqual(argon_kept[0]["review_id"], r2["review_id"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
