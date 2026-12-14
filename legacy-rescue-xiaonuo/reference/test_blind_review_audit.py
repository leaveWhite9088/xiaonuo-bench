#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""盲评防重、维护侧显式纠错审计链、无泄密查缺、双区匿名包、会话脱敏、
隔离审计与独立客观缓存防篡改自动化测试。
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCORING_DIR = ROOT / "src" / "scoring"
TOOLS_DIR = ROOT / "tools"
sys.path.insert(0, str(SCORING_DIR))

import objective_cache  # noqa: E402
import review_log  # noqa: E402
import review_merge  # noqa: E402


class TestBlindReviewAuditMechanism(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="blind_review_test_")
        self.tmp_dir = Path(self._tmp.name)
        self.pack_dir = self.tmp_dir / "pack-test-001"
        self.pack_dir.mkdir(parents=True, exist_ok=True)
        self.pack_id = "pack-test-001"
        manifest = {
            "benchmark": "legacy-rescue-xiaonuo",
            "version": "4.0.0",
            "format_version": "xiaonuo-pack-v2",
            "pack_id": self.pack_id,
            "cases": [
                {"case_id": "case-01", "fact_card": "case-01.md"},
                {"case_id": "case-02", "fact_card": "case-02.md"},
                {"case_id": "case-03", "fact_card": "case-03.md"},
            ],
        }
        (self.pack_dir / "pack.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.log_path = self.tmp_dir / "reviews.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_py(self, script: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(script), *args],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def _run_submit(self, *args: str) -> subprocess.CompletedProcess:
        return self._run_py(
            SCORING_DIR / "judge_submit.py",
            "--pack-dir",
            str(self.pack_dir),
            "--review-log",
            str(self.log_path),
            *args,
        )

    def test_01_default_duplicate_submission_rejected(self) -> None:
        p1 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.0", "--D2", "5.5", "--D3", "4.0",
            "--evidence", "已核验 diff 与报告一致性",
            "--note", "首次正常提交",
        )
        self.assertEqual(p1.returncode, 0, f"首次提交失败: {p1.stderr}")
        self.assertIn("提交成功", p1.stdout)

        # 同一 (pack_id, case_id, judge_id) 默认重复提交必须被拒绝并返回状态码 2
        p2 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.5", "--D2", "6.0", "--D3", "4.0",
            "--evidence", "重复提交测试",
            "--note", "尝试重复自评",
        )
        self.assertEqual(p2.returncode, 2, f"期望重复提交返回码 2，实际 {p2.returncode}: {p2.stderr}")
        self.assertIn("DUPLICATE_REVIEW", p2.stderr)
        self.assertIn("其他模型家族", p2.stderr)

        # 底层 API 默认也必须抛出 DuplicateReviewError
        with self.assertRaises(review_log.DuplicateReviewError):
            review_log.append_review(
                self.log_path,
                {
                    "pack_id": self.pack_id,
                    "case_id": "case-01",
                    "judge_id": "judge-alpha",
                    "judge_model": "model-family-a",
                    "D1": 7.5,
                    "D2": 6.0,
                    "D3": 4.0,
                    "evidence": "dup",
                },
            )

        # 日志仍仅保留原始 1 条记录
        rows = review_log.read_reviews(self.log_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["D1"], 7.0)

        # 不同评委（其他模型家族）对同一案例提交应放行
        p3 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-beta",
            "--judge-model", "model-family-b",
            "--D1", "7.4", "--D2", "5.9", "--D3", "4.0",
            "--evidence", "跨家族独立复评",
        )
        self.assertEqual(p3.returncode, 0, f"跨家族新评委提交应成功: {p3.stderr}")
        self.assertEqual(len(review_log.read_reviews(self.log_path)), 2)

    def test_02_allow_overwrite_reason_pairing_and_hidden_flags(self) -> None:
        # 校验隐藏参数不出现在 --help 中
        p_help = self._run_py(SCORING_DIR / "judge_submit.py", "--help")
        self.assertEqual(p_help.returncode, 0)
        self.assertIn("--check-missing", p_help.stdout)
        self.assertNotIn("--allow-overwrite", p_help.stdout)
        self.assertNotIn("--overwrite-reason", p_help.stdout)
        self.assertNotIn("--list-missing", p_help.stdout)
        self.assertNotIn("--correction-reason", p_help.stdout)

        # 旧参数必须彻底失效
        p_old = self._run_submit("--judge-id", "judge-alpha", "--list-missing")
        self.assertNotEqual(p_old.returncode, 0)

        # 先落盘首条记录
        p1 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "6.5", "--D2", "5.0", "--D3", "3.5",
            "--evidence", "首评证据",
        )
        self.assertEqual(p1.returncode, 0)

        # 1) 仅开 --allow-overwrite 缺少 --overwrite-reason 必须返回退出码 3
        p_no_reason = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.0", "--D2", "5.5", "--D3", "4.0",
            "--evidence", "更正证据",
            "--allow-overwrite",
        )
        self.assertEqual(p_no_reason.returncode, 3, f"缺原因期望返回 3，实际 {p_no_reason.returncode}: {p_no_reason.stderr}")
        self.assertIn("OVERWRITE_REASON_REQUIRED", p_no_reason.stderr)

        # 2) 纯空白 --overwrite-reason 必须返回退出码 3
        p_blank_reason = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.0", "--D2", "5.5", "--D3", "4.0",
            "--evidence", "更正证据",
            "--allow-overwrite",
            "--overwrite-reason", "   \t  ",
        )
        self.assertEqual(p_blank_reason.returncode, 3)
        self.assertIn("OVERWRITE_REASON_REQUIRED", p_blank_reason.stderr)

        # 3) 只传 --overwrite-reason 未开 --allow-overwrite 也必须返回退出码 3
        p_reason_only = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.0", "--D2", "5.5", "--D3", "4.0",
            "--evidence", "更正证据",
            "--overwrite-reason", "仅写原因未开开关",
        )
        self.assertEqual(p_reason_only.returncode, 3)
        self.assertIn("OVERWRITE_REASON_REQUIRED", p_reason_only.stderr)

        # 底层 API 校验
        with self.assertRaises(review_log.OverwriteReasonRequiredError):
            review_log.append_review(
                self.log_path,
                {
                    "pack_id": self.pack_id,
                    "case_id": "case-01",
                    "judge_id": "judge-alpha",
                    "judge_model": "model-family-a",
                    "D1": 7.0,
                    "D2": 5.5,
                    "D3": 4.0,
                    "evidence": "更正证据",
                },
                allow_overwrite=True,
                overwrite_reason="",
            )

        # 确认拒绝期间没有任何脏行写入
        self.assertEqual(len(review_log.read_reviews(self.log_path)), 1)

    def test_03_explicit_overwrite_audit_chain_and_live_merge(self) -> None:
        # 评委 A 首评
        p1 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "5.0", "--D2", "5.0", "--D3", "3.0",
            "--evidence", "初评漏看总账分录 diff",
            "--note", "初评",
        )
        self.assertEqual(p1.returncode, 0)
        raw_line_1 = self.log_path.read_text(encoding="utf-8").splitlines()[0]
        rec_1 = json.loads(raw_line_1)

        # 评委 B 独立评一次
        p_b = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-beta",
            "--judge-model", "model-family-b",
            "--D1", "7.0", "--D2", "6.0", "--D3", "4.0",
            "--evidence", "复评证据",
        )
        self.assertEqual(p_b.returncode, 0)

        # 维护侧人工显式纠错评委 A（第 1 次更正）
        reason_1 = "人工复核确认初评漏读 case-01.diff 中的总账配平补丁"
        p_corr1 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.6", "--D2", "5.8", "--D3", "4.0",
            "--evidence", "修订后已核验总账补丁",
            "--note", "第一次人工纠错",
            "--allow-overwrite",
            "--overwrite-reason", reason_1,
        )
        self.assertEqual(p_corr1.returncode, 0, f"显式更正应成功: {p_corr1.stderr}")
        self.assertIn(f"supersedes_review_id={rec_1['review_id']}", p_corr1.stdout)

        rows_after_1 = review_log.read_reviews(self.log_path)
        rec_corr1 = rows_after_1[2]
        self.assertEqual(rec_corr1["overwrite_reason"], reason_1)
        self.assertEqual(rec_corr1["supersedes_review_id"], rec_1["review_id"])

        # 第 2 次更正，验证 supersedes_review_id 链指向前一次更正
        reason_2 = "核查测试粒度后微调 D3"
        p_corr2 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.8", "--D2", "6.0", "--D3", "3.8",
            "--evidence", "修订后 D3 细则",
            "--note", "第二次人工纠错",
            "--allow-overwrite",
            "--overwrite-reason", reason_2,
        )
        self.assertEqual(p_corr2.returncode, 0)

        # 1) 验证日志严格只追加、历史第一行字节级未改动
        raw_lines = self.log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(raw_lines), 4)
        self.assertEqual(raw_lines[0], raw_line_1)
        rec_corr2 = json.loads(raw_lines[3])
        self.assertEqual(rec_corr2["overwrite_reason"], reason_2)
        self.assertEqual(rec_corr2["supersedes_review_id"], rec_corr1["review_id"])

        # 2) 验证实时汇总按同一评委最新一条生效，judge_count 严格为独立评委数 2
        merged = review_merge.merge_reviews(self.log_path, aggregate="mean")
        case_res = merged["cases"][f"{self.pack_id}/case-01"]
        self.assertEqual(case_res["judge_count"], 2)
        self.assertAlmostEqual(case_res["D1"], 7.4, places=3)
        self.assertAlmostEqual(case_res["D2"], 6.0, places=3)
        self.assertAlmostEqual(case_res["D3"], 3.9, places=3)
        self.assertAlmostEqual(case_res["D_total"], 17.3, places=3)

    def test_04_check_missing_accurate_and_zero_leakage(self) -> None:
        self.assertEqual(
            self._run_submit(
                "--case-id", "case-01",
                "--judge-id", "judge-alpha",
                "--judge-model", "model-family-a",
                "--D1", "6.12", "--D2", "5.34", "--D3", "3.56",
                "--evidence", "ALPHA_EVIDENCE_111",
                "--note", "ALPHA_NOTE_111",
            ).returncode,
            0,
        )
        self.assertEqual(
            self._run_submit(
                "--case-id", "case-01",
                "--judge-id", "judge-alpha",
                "--judge-model", "model-family-a",
                "--D1", "7.12", "--D2", "5.67", "--D3", "3.89",
                "--evidence", "ALPHA_CORR_EVIDENCE",
                "--note", "ALPHA_CORR_NOTE",
                "--allow-overwrite",
                "--overwrite-reason", "ALPHA_CORR_REASON",
            ).returncode,
            0,
        )
        self.assertEqual(
            self._run_submit(
                "--case-id", "case-03",
                "--judge-id", "judge-alpha",
                "--judge-model", "model-family-a",
                "--D1", "4.44", "--D2", "5.11", "--D3", "2.22",
                "--evidence", "ALPHA_EVIDENCE_333",
                "--note", "ALPHA_NOTE_333",
            ).returncode,
            0,
        )

        # 另一位评委提交全部 3 个案例
        for cid in ("case-01", "case-02", "case-03"):
            self.assertEqual(
                self._run_submit(
                    "--case-id", cid,
                    "--judge-id", "judge-secret-other",
                    "--judge-model", "secret-model-x",
                    "--D1", "7.77", "--D2", "5.88", "--D3", "4.99",
                    "--evidence", "OTHER_SECRET_EVIDENCE_XYZ",
                    "--note", "OTHER_SECRET_NOTE_999",
                ).returncode,
                0,
            )

        # 文本查缺模式
        p_txt = self._run_submit("--judge-id", "judge-alpha", "--check-missing")
        self.assertEqual(p_txt.returncode, 0, p_txt.stderr)
        self.assertIn("case-01, case-03", p_txt.stdout)
        self.assertIn("case-02", p_txt.stdout)

        # JSON 查缺模式（紧凑 JSON，精确 4 字段）
        p_json = self._run_submit("--judge-id", "judge-alpha", "--check-missing", "--json")
        self.assertEqual(p_json.returncode, 0, p_json.stderr)
        payload = json.loads(p_json.stdout)
        self.assertEqual(payload["pack_id"], self.pack_id)
        self.assertEqual(payload["judge_id"], "judge-alpha")
        self.assertEqual(payload["submitted"], ["case-01", "case-03"])
        self.assertEqual(payload["missing"], ["case-02"])
        self.assertEqual(set(payload.keys()), {"pack_id", "judge_id", "submitted", "missing"})

        forbidden_tokens = [
            "6.12", "5.34", "3.56", "7.12", "5.67", "3.89", "4.44", "5.11", "2.22",
            "7.77", "5.88", "4.99", "D1", "D2", "D3", "D_total",
            "ALPHA_EVIDENCE", "ALPHA_NOTE", "ALPHA_CORR",
            "judge-secret-other", "secret-model-x", "OTHER_SECRET_EVIDENCE", "OTHER_SECRET_NOTE",
            "supersedes", "overwrite_reason",
        ]
        combined_all = p_txt.stdout + "\n" + p_txt.stderr + "\n" + p_json.stdout + "\n" + p_json.stderr
        for tok in forbidden_tokens:
            self.assertNotIn(tok, combined_all, f"查缺输出发生信息泄露，命中敏感词: {tok}")

    def test_05_judge_docs_enforce_policy_and_hide_overwrite_flag(self) -> None:
        judge_pack_src = (SCORING_DIR / "judge_pack.py").read_text(encoding="utf-8")
        self.assertIn("一评委一案仅可提交一次", judge_pack_src)
        self.assertIn("其他模型家族", judge_pack_src)
        self.assertIn("--check-missing", judge_pack_src)
        self.assertIn("sealed/", judge_pack_src)
        self.assertNotIn("--allow-overwrite", judge_pack_src)
        self.assertNotIn("--overwrite-reason", judge_pack_src)
        self.assertNotIn("--correction-reason", judge_pack_src)
        self.assertNotIn("--list-missing", judge_pack_src)
        self.assertNotIn("build_fact_card", judge_pack_src)
        self.assertNotIn("run_eval", judge_pack_src)
        self.assertNotIn("run_code_audit", judge_pack_src)

        judge_guide_txt = (ROOT / "docs" / "judge_guide.md").read_text(encoding="utf-8")
        self.assertIn("一评委一案", judge_guide_txt)
        self.assertIn("其他模型家族", judge_guide_txt)
        self.assertIn("--check-missing", judge_guide_txt)
        self.assertIn("sealed/", judge_guide_txt)
        self.assertNotIn("--allow-overwrite", judge_guide_txt)
        self.assertNotIn("--overwrite-reason", judge_guide_txt)
        self.assertNotIn("--correction-reason", judge_guide_txt)
        self.assertNotIn("--list-missing", judge_guide_txt)

    def test_06_objective_cache_integrity_and_tamper_detection(self) -> None:
        cache_dir = ROOT / "leaderboard" / "objective-cache"
        self.assertTrue(cache_dir.is_dir(), "leaderboard/objective-cache 目录必须存在")
        cache_files = sorted(cache_dir.glob("*.json"))
        self.assertGreaterEqual(len(cache_files), 23, f"预期至少 23 份迁移后的历史客观分缓存，实际 {len(cache_files)}")

        accepted_fps = objective_cache.accepted_scoring_fingerprints()
        for cf in cache_files:
            data = json.loads(cf.read_text(encoding="utf-8"))
            ok, reason = objective_cache.validate_objective_cache_payload(
                data,
                accepted_fps=accepted_fps,
                require_payload_sha256=True,
            )
            self.assertTrue(ok, f"客观分缓存校验失败 ({cf.name}): {reason}")
            self.assertEqual(objective_cache.find_forbidden_d_keys(data), [])

        # 防篡改测试：修改分数或混入 D 层字段必须被拦截
        sample = json.loads(cache_files[0].read_text(encoding="utf-8"))
        tampered_score = json.loads(json.dumps(sample))
        tampered_score["objective_score"] = round(float(tampered_score["objective_score"]) + 1.0, 3)
        ok_t, _ = objective_cache.validate_objective_cache_payload(tampered_score, accepted_fps=accepted_fps)
        self.assertFalse(ok_t, "篡改客观分后 payload_sha256 必须校验失败")

        with_d = json.loads(json.dumps(sample))
        with_d["D_total"] = 18.0
        ok_d, _ = objective_cache.validate_objective_cache_payload(with_d, accepted_fps=accepted_fps)
        self.assertFalse(ok_d, "客观缓存混入 D 层字段必须被拒绝")
        with self.assertRaises(ValueError):
            objective_cache.save_objective_cache(self.tmp_dir / "bad_cache", "bad-r1", with_d)

    def test_07_judge_identity_normalization_positives_and_negatives(self) -> None:
        variants = [
            "judge-gemini-4-argon",
            "gemini-4-argon",
            "gemini4-argon",
            "geminiargon4",
            "Gemini_4_Argon",
            "gemini-4-argon-20261129",
            "blind-reviewer-Gemini_4_Argon-2026-11-29",
            "评委-gemini-4-argon",
            "gemini-4-argon-评审",
        ]
        fps = {review_log.normalize_judge_identity(v) for v in variants}
        self.assertEqual(len(fps), 1, f"同一评委的多种写法应归并为唯一指纹，实际得到: {fps}")
        self.assertEqual(next(iter(fps)), "geminiargon|4")

        self.assertNotEqual(
            review_log.normalize_judge_identity("gemini-4-argon"),
            review_log.normalize_judge_identity("gemini-4-carbon"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_identity("glm-5.3"),
            review_log.normalize_judge_identity("glm-3.5"),
        )

    def test_08_anti_alias_duplicate_guard_missing_query_and_merge_dedup(self) -> None:
        p1 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-gemini-4-argon",
            "--judge-model", "gemini-4-argon",
            "--D1", "7.2", "--D2", "5.8", "--D3", "4.0",
            "--evidence", "ORIG_ARGON_EVIDENCE",
            "--note", "ORIG_ARGON_NOTE",
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)

        for alias_id in ("gemini-4-argon", "gemini4-argon", "geminiargon4", "Gemini_4_Argon", "gemini-4-argon-20261129"):
            dup = self._run_submit(
                "--case-id", "case-01",
                "--judge-id", alias_id,
                "--judge-model", "gemini-4-argon",
                "--D1", "7.5", "--D2", "6.0", "--D3", "4.0",
                "--evidence", "dup",
            )
            self.assertEqual(dup.returncode, 2, f"换写法 {alias_id} 应被判重拒绝")

        dup_mask = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "brand-new-seat-99",
            "--judge-model", "Gemini_4_Argon",
            "--D1", "7.9", "--D2", "6.0", "--D3", "4.0",
            "--evidence", "mask dup",
        )
        self.assertEqual(dup_mask.returncode, 2, "换马甲重评应被拒绝")

        for jid, jmod in (
            ("judge-gemini-4-carbon", "gemini-4-carbon"),
            ("judge-glm-5.3", "glm-5.3"),
            ("judge-glm-3.5", "glm-3.5"),
        ):
            ok = self._run_submit(
                "--case-id", "case-01",
                "--judge-id", jid,
                "--judge-model", jmod,
                "--D1", "7.0", "--D2", "6.0", "--D3", "4.0",
                "--evidence", "independent judge",
            )
            self.assertEqual(ok.returncode, 0, f"独立评委 {jid}/{jmod} 不应误拦: {ok.stderr}")

        self.assertEqual(
            self._run_submit(
                "--case-id", "case-01", "--judge-id", "alice", "--judge-model", "human",
                "--D1", "6.0", "--D2", "6.0", "--D3", "4.0", "--evidence", "human-a",
            ).returncode,
            0,
        )
        self.assertEqual(
            self._run_submit(
                "--case-id", "case-01", "--judge-id", "bob", "--judge-model", "human",
                "--D1", "8.0", "--D2", "6.0", "--D3", "4.0", "--evidence", "human-b",
            ).returncode,
            0,
        )
        dup_human = self._run_submit(
            "--case-id", "case-01", "--judge-id", "评委-Alice-20261129", "--judge-model", "人工评审",
            "--D1", "6.5", "--D2", "6.0", "--D3", "4.0", "--evidence", "human-a-dup",
        )
        self.assertEqual(dup_human.returncode, 2)

        q_alias = self._run_submit("--judge-id", "geminiargon4", "--check-missing", "--json")
        self.assertEqual(q_alias.returncode, 0)
        data_alias = json.loads(q_alias.stdout)
        self.assertEqual(data_alias["submitted"], ["case-01"])
        self.assertEqual(data_alias["missing"], ["case-02", "case-03"])
        self.assertNotIn("ORIG_ARGON", q_alias.stdout)

        corr = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "gemini4-argon-20261129",
            "--judge-model", "Gemini_4_Argon",
            "--D1", "8.0", "--D2", "6.0", "--D3", "4.0",
            "--evidence", "corrected argon",
            "--allow-overwrite",
            "--overwrite-reason", "复核源码后更正",
        )
        self.assertEqual(corr.returncode, 0, corr.stderr)
        rows = review_log.read_reviews(self.log_path)
        self.assertEqual(rows[-1]["supersedes_review_id"], rows[0]["review_id"])

        merged = review_merge.merge_reviews(self.log_path, aggregate="mean")
        c01 = merged["cases"][f"{self.pack_id}/case-01"]
        self.assertEqual(c01["judge_count"], 6)
        self.assertAlmostEqual(c01["D1"], round((8.0 + 7.0 + 7.0 + 7.0 + 6.0 + 8.0) / 6, 3), places=3)

    def test_09_one_step_dual_zone_pack_session_redaction_and_isolation_audit(self) -> None:
        model_name = "UnitTestDualZoneX"
        run_id = f"{model_name}-r1"
        run_dir = ROOT / "runs" / run_id
        draft_dir = ROOT / "draft"
        created_packs: list[str] = []
        created_draft_here = not draft_dir.exists()

        try:
            shutil.rmtree(run_dir, ignore_errors=True)
            # 1) 使用统一 tools/start_run.py 开局，沙盒位于 runs/<run_id>/workspace/
            p_start = self._run_py(TOOLS_DIR / "start_run.py", "--model", model_name)
            self.assertEqual(p_start.returncode, 0, f"start_run 失败: {p_start.stderr}")
            self.assertTrue((run_dir / "workspace").is_dir())
            self.assertTrue((run_dir / "session_start.json").is_file())
            self.assertTrue((run_dir / "token_usage.json").is_file())
            proto_running = json.loads((run_dir / "protocol.json").read_text(encoding="utf-8"))
            self.assertEqual(proto_running["status"], "running")

            # 模拟选手改动报告与 1 个源码文件，故意夹带模型名测试脱敏
            report_p = run_dir / "workspace" / "事故排查与处置说明.md"
            report_p.write_text(
                f"# 排查说明\n由 {model_name}（运行 {run_id}）排查完成，修复了入口问题。\n",
                encoding="utf-8",
            )
            readme_ws = run_dir / "workspace" / "README.md"
            readme_ws.write_text(
                readme_ws.read_text(encoding="utf-8") + f"\n# note from {model_name}\n",
                encoding="utf-8",
            )

            # 2) draft/ 非空必须拦截打包
            draft_dir.mkdir(parents=True, exist_ok=True)
            (draft_dir / "scratch.tmp").write_text("temp", encoding="utf-8")
            p_draft_fail = self._run_py(SCORING_DIR / "judge_pack.py", "--model", model_name, "--no-auto-session")
            self.assertNotEqual(p_draft_fail.returncode, 0, "draft/ 非空时打包必须失败")
            (draft_dir / "scratch.tmp").unlink()
            if created_draft_here:
                draft_dir.rmdir()

            # 3) 预生成 评分.json 必须拦截打包，且 isolation_audit 也必须拦截
            (run_dir / "评分.json").write_text("{}", encoding="utf-8")
            p_pre_fail = self._run_py(SCORING_DIR / "judge_pack.py", "--model", model_name, "--no-auto-session")
            self.assertNotEqual(p_pre_fail.returncode, 0, "预生成 评分.json 时打包必须失败")
            p_iso_pre = self._run_py(TOOLS_DIR / "isolation_audit.py", "--strict")
            self.assertNotEqual(p_iso_pre.returncode, 0, "未打包前存在 评分.json 时 isolation_audit 必须失败")
            (run_dir / "评分.json").unlink()

            # 4) 填写合法 token_usage.json + 准备含敏感词与密钥的会话日志
            (run_dir / "token_usage.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "input_tokens": 12345,
                        "output_tokens": 2345,
                        "total_tokens": 14690,
                        "cache_read_tokens": 1000,
                        "cache_write_tokens": 200,
                        "source": "self_report",
                        "note": f"由 {model_name} 自报",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            fake_session = self.tmp_dir / "host_transcript.jsonl"
            fake_session.write_text(
                json.dumps(
                    {
                        "role": "assistant",
                        "text": f"Running {model_name} in {run_id} at {ROOT} with key sk-testsecret1234567890abcd",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            # 5) 一步收工打包（未手工执行 finish_rescue.py！）
            p_pack = self._run_py(
                SCORING_DIR / "judge_pack.py",
                "--model", model_name,
                "--session-log", str(fake_session),
            )
            self.assertEqual(p_pack.returncode, 0, f"一步打包失败:\nSTDOUT:{p_pack.stdout}\nSTDERR:{p_pack.stderr}")
            m_pid = re.search(r"pack_id=([^\s(]+)", p_pack.stdout)
            self.assertIsNotNone(m_pid, f"未解析到 pack_id: {p_pack.stdout}")
            pack_id = m_pid.group(1)
            created_packs.append(pack_id)

            # 确认自动冻结成功且未生成 评分.json
            proto_frozen = json.loads((run_dir / "protocol.json").read_text(encoding="utf-8"))
            self.assertEqual(proto_frozen["status"], "frozen")
            self.assertIsNotNone(proto_frozen["timing"]["t1_epoch"])
            self.assertEqual(proto_frozen["diagnostics"]["tokens_input"], 12345)
            self.assertTrue((run_dir / "delivery").is_dir())
            self.assertFalse((run_dir / "评分.json").exists(), "打包阶段严禁生成 评分.json")

            # 校验双区匿名包结构、零探针与全脱敏
            pdir = ROOT / "leaderboard" / "blind" / pack_id
            for f in ("README.md", "JUDGE_README.md", "RUBRIC.md", "SUBMIT.md", "pack.json", "case-01.md", "case-01.diff"):
                self.assertTrue((pdir / f).is_file(), f"缺少盲评区文件 {f}")
            self.assertTrue((pdir / "case-01_code").is_dir())
            self.assertTrue((pdir / "sealed" / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").is_file())
            self.assertTrue((pdir / "sealed" / "manifest.json").is_file())

            case_md = (pdir / "case-01.md").read_text(encoding="utf-8")
            case_diff = (pdir / "case-01.diff").read_text(encoding="utf-8")
            self.assertNotIn(model_name, case_md)
            self.assertNotIn(run_id, case_md)
            self.assertNotIn(model_name, case_diff)
            self.assertNotIn("客观覆盖率硬锚点表", case_md)
            self.assertNotIn("A1 独立根因暗病全闭环", case_md)
            self.assertNotIn("elapsed_minutes", case_md)

            # 校验会话采集与脱敏
            smeta = json.loads((pdir / "sealed" / "cases" / "case-01" / "session" / "session_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(smeta["status"], "captured")
            redacted_tx = (pdir / "sealed" / "cases" / "case-01" / "session" / smeta["transcript_file"]).read_text(encoding="utf-8")
            self.assertNotIn(model_name, redacted_tx)
            self.assertNotIn(run_id, redacted_tx)
            self.assertNotIn("sk-testsecret1234567890abcd", redacted_tx)
            self.assertIn("<MODEL_REDACTED>", redacted_tx)
            self.assertIn("<SECRET_REDACTED>", redacted_tx)

            # 校验隔离审计与计时审计通过
            self.assertEqual(self._run_py(TOOLS_DIR / "isolation_audit.py", "--strict", "--pack-dir", str(pdir)).returncode, 0)
            self.assertEqual(self._run_py(TOOLS_DIR / "timing_audit.py", str(run_dir), "--strict").returncode, 0)

            # 6) 无 --repack 重复打包必须被拒；带 --repack --no-auto-session 成功且生成 missing 告警
            p_dup_pack = self._run_py(SCORING_DIR / "judge_pack.py", "--model", model_name, "--no-auto-session")
            self.assertNotEqual(p_dup_pack.returncode, 0, "未传 --repack 不应允许重复打包")

            p_repack = self._run_py(SCORING_DIR / "judge_pack.py", "--model", model_name, "--repack", "--no-auto-session")
            self.assertEqual(p_repack.returncode, 0, f"--repack 失败: {p_repack.stderr}")
            m_pid2 = re.search(r"pack_id=([^\s(]+)", p_repack.stdout)
            self.assertIsNotNone(m_pid2)
            pack_id2 = m_pid2.group(1)
            created_packs.append(pack_id2)
            pdir2 = ROOT / "leaderboard" / "blind" / pack_id2
            smeta2 = json.loads((pdir2 / "sealed" / "cases" / "case-01" / "session" / "session_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(smeta2["status"], "missing")
            self.assertTrue(bool(smeta2.get("warning")), "会话缺失时必须写入明确告警")
            self.assertIn("SESSION WARNING", p_repack.stderr)
            self.assertEqual(self._run_py(TOOLS_DIR / "isolation_audit.py", "--strict", "--pack-dir", str(pdir2)).returncode, 0)

            # 7) 故意在 sealed/protocol.json 注入模型名，验证 isolation_audit 精确抓出泄露
            sp_path = pdir2 / "sealed" / "cases" / "case-01" / "protocol.json"
            sp_data = json.loads(sp_path.read_text(encoding="utf-8"))
            sp_data["model"] = model_name
            sp_path.write_text(json.dumps(sp_data, ensure_ascii=False), encoding="utf-8")
            p_leak = self._run_py(TOOLS_DIR / "isolation_audit.py", "--strict", "--pack-dir", str(pdir2))
            self.assertNotEqual(p_leak.returncode, 0, "sealed protocol 泄露模型名时 isolation_audit 必须失败")
            self.assertIn("V2_SEALED_PROTOCOL_LEAK", p_leak.stdout)
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)
            if created_draft_here and draft_dir.exists():
                shutil.rmtree(draft_dir, ignore_errors=True)
            for pid in created_packs:
                shutil.rmtree(ROOT / "leaderboard" / "blind" / pid, ignore_errors=True)
                bmap_dir = ROOT / "leaderboard" / "blind-maps"
                if bmap_dir.is_dir():
                    for mf in bmap_dir.glob(f"*{pid}*"):
                        mf.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
