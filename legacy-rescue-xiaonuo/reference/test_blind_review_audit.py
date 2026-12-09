#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""盲评提交防重、维护侧显式纠错审计链、无泄密查缺与缓存指纹兼容性自动化测试。"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCORING_DIR = ROOT / "src" / "scoring"
sys.path.insert(0, str(SCORING_DIR))

import review_log  # noqa: E402
import review_merge  # noqa: E402
import score_delivery  # noqa: E402


class TestBlindReviewAuditMechanism(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="blind_review_test_")
        self.tmp_dir = Path(self._tmp.name)
        self.pack_dir = self.tmp_dir / "pack-test-001"
        self.pack_dir.mkdir(parents=True, exist_ok=True)
        self.pack_id = "pack-test-001"
        manifest = {
            "benchmark": "legacy-rescue-xiaonuo",
            "version": "4.1.1",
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

    def _run_submit(self, *args: str) -> subprocess.CompletedProcess:
        cmd = [
            sys.executable,
            str(SCORING_DIR / "judge_submit.py"),
            "--pack-dir",
            str(self.pack_dir),
            "--review-log",
            str(self.log_path),
            *args,
        ]
        return subprocess.run(
            cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )

    def test_01_default_duplicate_submission_rejected(self) -> None:
        p1 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.0", "--D2", "5.5", "--D3", "4.0",
            "--evidence", "A1=58/60, A2=48/48, B=24/24",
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
            "--evidence", "A1=58/60 重复提交",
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

    def test_02_allow_overwrite_without_reason_rejected(self) -> None:
        # 先落盘首条记录
        p1 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "6.5", "--D2", "5.0", "--D3", "3.5",
            "--evidence", "首评锚点",
        )
        self.assertEqual(p1.returncode, 0)

        # 仅开 --allow-overwrite 不写 --correction-reason 必须被拒绝
        p_no_reason = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.0", "--D2", "5.5", "--D3", "4.0",
            "--evidence", "更正锚点",
            "--allow-overwrite",
        )
        self.assertNotEqual(p_no_reason.returncode, 0)
        self.assertIn("CORRECTION_REASON_REQUIRED", p_no_reason.stderr)

        # 传纯空白原因也必须被拒绝
        p_blank_reason = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.0", "--D2", "5.5", "--D3", "4.0",
            "--evidence", "更正锚点",
            "--allow-overwrite",
            "--correction-reason", "   \t  ",
        )
        self.assertNotEqual(p_blank_reason.returncode, 0)
        self.assertIn("CORRECTION_REASON_REQUIRED", p_blank_reason.stderr)

        # 底层 API 校验
        with self.assertRaises(review_log.CorrectionReasonRequiredError):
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
                    "evidence": "更正锚点",
                },
                allow_overwrite=True,
                correction_reason="",
            )

        # 确认拒绝期间没有任何脏行写入
        self.assertEqual(len(review_log.read_reviews(self.log_path)), 1)

    def test_03_explicit_correction_audit_chain_and_live_merge(self) -> None:
        # 评委 A 首评
        p1 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "5.0", "--D2", "5.0", "--D3", "3.0",
            "--evidence", "初评漏看A2平账",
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
            "--evidence", "复评锚点",
        )
        self.assertEqual(p_b.returncode, 0)

        # 维护侧人工显式纠错评委 A（第 1 次更正）
        reason_1 = "人工复核发现初评误读硬锚点表，A1 实际为 58/60"
        p_corr1 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.6", "--D2", "5.8", "--D3", "4.0",
            "--evidence", "修订后 A1=58/60, A2=48/48",
            "--note", "第一次人工纠错",
            "--allow-overwrite",
            "--correction-reason", reason_1,
        )
        self.assertEqual(p_corr1.returncode, 0, f"显式更正应成功: {p_corr1.stderr}")
        self.assertIn(f"supersedes={rec_1['review_id']}", p_corr1.stdout)

        # 维护侧再次显式纠错评委 A（第 2 次更正，验证 supersedes 链指向前一次更正）
        rows_after_1 = review_log.read_reviews(self.log_path)
        rec_corr1 = rows_after_1[2]
        self.assertEqual(rec_corr1["correction_reason"], reason_1)
        self.assertEqual(rec_corr1["supersedes"], rec_1["review_id"])

        reason_2 = "核查死代码文件数为 2，按封顶细则微调 D3"
        p_corr2 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-alpha",
            "--judge-model", "model-family-a",
            "--D1", "7.8", "--D2", "6.0", "--D3", "3.8",
            "--evidence", "修订后 D3 细则",
            "--note", "第二次人工纠错",
            "--allow-overwrite",
            "--correction-reason", reason_2,
        )
        self.assertEqual(p_corr2.returncode, 0)

        # 1) 验证日志严格只追加、历史第一行字节级未改动
        raw_lines = self.log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(raw_lines), 4)
        self.assertEqual(raw_lines[0], raw_line_1)
        rec_corr2 = json.loads(raw_lines[3])
        self.assertEqual(rec_corr2["correction_reason"], reason_2)
        self.assertEqual(rec_corr2["supersedes"], rec_corr1["review_id"])

        # 2) 验证实时汇总按同一评委最新一条生效，judge_count 严格为独立评委数 2
        merged = review_merge.merge_reviews(self.log_path, aggregate="mean")
        case_res = merged["cases"][f"{self.pack_id}/case-01"]
        self.assertEqual(case_res["judge_count"], 2)
        # 评委 A 最新 (7.8, 6.0, 3.8) 与评委 B (7.0, 6.0, 4.0) 的均值 = (7.4, 6.0, 3.9), 总分 17.3
        self.assertAlmostEqual(case_res["D1"], 7.4, places=3)
        self.assertAlmostEqual(case_res["D2"], 6.0, places=3)
        self.assertAlmostEqual(case_res["D3"], 3.9, places=3)
        self.assertAlmostEqual(case_res["D_total"], 17.3, places=3)

    def test_04_list_missing_accurate_and_zero_leakage(self) -> None:
        # 评委 A 提交 case-01（并做一次显式更正）与 case-03，故意留空 case-02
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
                "--correction-reason", "ALPHA_CORR_REASON",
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

        # 另一位评委提交全部 3 个案例，携带明显标记以便验证零泄露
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
        p_txt = self._run_submit("--judge-id", "judge-alpha", "--list-missing")
        self.assertEqual(p_txt.returncode, 0, p_txt.stderr)
        combined_txt = p_txt.stdout + "\n" + p_txt.stderr
        self.assertIn("case-01, case-03", p_txt.stdout)
        self.assertIn("case-02", p_txt.stdout)

        # JSON 查缺模式
        p_json = self._run_submit("--judge-id", "judge-alpha", "--list-missing", "--json")
        self.assertEqual(p_json.returncode, 0, p_json.stderr)
        payload = json.loads(p_json.stdout)
        self.assertEqual(payload["pack_id"], self.pack_id)
        self.assertEqual(payload["judge_id"], "judge-alpha")
        self.assertEqual(payload["total_cases"], 3)
        self.assertEqual(payload["submitted_cases"], ["case-01", "case-03"])
        self.assertEqual(payload["missing_cases"], ["case-02"])
        self.assertEqual(
            set(payload.keys()),
            {"pack_id", "judge_id", "total_cases", "submitted_cases", "missing_cases"},
        )

        # 严格校验两种输出均零分数、零评语、零证据、零他评信息泄露
        forbidden_tokens = [
            "6.12", "5.34", "3.56", "7.12", "5.67", "3.89", "4.44", "5.11", "2.22",
            "7.77", "5.88", "4.99", "D1", "D2", "D3", "D_total",
            "ALPHA_EVIDENCE", "ALPHA_NOTE", "ALPHA_CORR",
            "judge-secret-other", "secret-model-x", "OTHER_SECRET_EVIDENCE", "OTHER_SECRET_NOTE",
            "supersedes", "correction_reason",
        ]
        combined_all = combined_txt + "\n" + p_json.stdout + "\n" + p_json.stderr
        for tok in forbidden_tokens:
            self.assertNotIn(tok, combined_all, f"查缺输出发生信息泄露，命中敏感词: {tok}")

    def test_05_judge_docs_enforce_policy_and_hide_overwrite_flag(self) -> None:
        judge_pack_src = (SCORING_DIR / "judge_pack.py").read_text(encoding="utf-8")
        self.assertIn("一评委一案仅可提交一次", judge_pack_src)
        self.assertIn("其他模型家族", judge_pack_src)
        self.assertIn("--list-missing", judge_pack_src)
        self.assertNotIn("--allow-overwrite", judge_pack_src)
        self.assertNotIn("--correction-reason", judge_pack_src)

        judge_guide_txt = (ROOT / "docs" / "judge_guide.md").read_text(encoding="utf-8")
        self.assertIn("一评委一案", judge_guide_txt)
        self.assertIn("其他模型家族", judge_guide_txt)
        self.assertIn("--list-missing", judge_guide_txt)
        self.assertNotIn("--allow-overwrite", judge_guide_txt)
        self.assertNotIn("--correction-reason", judge_guide_txt)

    def test_06_objective_cache_fingerprint_unchanged(self) -> None:
        runs_dir = ROOT / "runs"
        if not runs_dir.exists():
            return
        current_fp = score_delivery.compute_scoring_fingerprint()
        checked = 0
        for score_file in sorted(runs_dir.glob("*/评分.json")):
            data = json.loads(score_file.read_text(encoding="utf-8"))
            cached_fp = (data.get("cache_meta") or {}).get("fingerprint")
            if cached_fp:
                self.assertEqual(
                    cached_fp,
                    current_fp,
                    f"{score_file} 的客观分缓存指纹失配，改动不应破坏既有客观分缓存！",
                )
                checked += 1
        self.assertGreater(checked, 0, "预期至少校验 1 份已有 评分.json 缓存指纹")

    def test_07_judge_identity_normalization_positives_and_negatives(self) -> None:
        # 正例：大小写、角色前后缀、8 位日期戳、分隔符与数字位置变化必须全部归并为同一指纹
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

        # 反例：不同模型必须保持区分
        self.assertNotEqual(
            review_log.normalize_judge_identity("gemini-4-argon"),
            review_log.normalize_judge_identity("gemini-4-carbon"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_identity("gemini-4-neon"),
            review_log.normalize_judge_identity("gemini-4-hydrogen"),
        )

        # 反例：不同版本号（尤其是 5.3 vs 3.5 等颠倒数字）必须保持区分
        self.assertNotEqual(
            review_log.normalize_judge_identity("glm-5.3"),
            review_log.normalize_judge_identity("glm-3.5"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_identity("gpt-5.3-mini"),
            review_log.normalize_judge_identity("gpt-3.5-mini"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_identity("kimi-k3.1-pro"),
            review_log.normalize_judge_identity("kimi-k1.3-pro"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_identity("gemini-4-argon"),
            review_log.normalize_judge_identity("gemini-3-argon"),
        )

    def test_08_anti_alias_duplicate_guard_missing_query_and_merge_dedup(self) -> None:
        # 1) 首次由 judge-gemini-4-argon 提交 case-01
        p1 = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "judge-gemini-4-argon",
            "--judge-model", "gemini-4-argon",
            "--D1", "7.2", "--D2", "5.8", "--D3", "4.0",
            "--evidence", "ORIG_ARGON_EVIDENCE",
            "--note", "ORIG_ARGON_NOTE",
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)

        # 2) 同一评委换写法提交必须全部被防重拦截（状态码 2）
        for alias_id in ("gemini-4-argon", "gemini4-argon", "geminiargon4", "Gemini_4_Argon", "gemini-4-argon-20261129"):
            dup = self._run_submit(
                "--case-id", "case-01",
                "--judge-id", alias_id,
                "--judge-model", "gemini-4-argon",
                "--D1", "7.5", "--D2", "6.0", "--D3", "4.0",
                "--evidence", "dup",
            )
            self.assertEqual(dup.returncode, 2, f"换写法 {alias_id} 应被判重拒绝，实际 {dup.returncode}: {dup.stderr}")

        # 3) 换完全不同的 judge_id 但使用同一非人工模型名（防换马甲重评）也必须被拒绝
        dup_mask = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "brand-new-seat-99",
            "--judge-model", "Gemini_4_Argon",
            "--D1", "7.9", "--D2", "6.0", "--D3", "4.0",
            "--evidence", "mask dup",
        )
        self.assertEqual(dup_mask.returncode, 2, f"换马甲重评应被拒绝，实际 {dup_mask.returncode}: {dup_mask.stderr}")

        # 4) 不同模型与不同版本正常放行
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

        # 5) 人工评委：不同人共享 judge_model=human 不误杀；同一人换写法/日期戳被拦截
        self.assertEqual(
            self._run_submit(
                "--case-id", "case-01",
                "--judge-id", "alice",
                "--judge-model", "human",
                "--D1", "6.0", "--D2", "6.0", "--D3", "4.0",
                "--evidence", "human-a",
            ).returncode,
            0,
        )
        self.assertEqual(
            self._run_submit(
                "--case-id", "case-01",
                "--judge-id", "bob",
                "--judge-model", "human",
                "--D1", "8.0", "--D2", "6.0", "--D3", "4.0",
                "--evidence", "human-b",
            ).returncode,
            0,
        )
        dup_human = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "评委-Alice-20261129",
            "--judge-model", "人工评审",
            "--D1", "6.5", "--D2", "6.0", "--D3", "4.0",
            "--evidence", "human-a-dup",
        )
        self.assertEqual(dup_human.returncode, 2, "同一人工评委加前后缀与日期戳应被判重")

        # 6) 查缺模式：换写法与换 judge_id+同非人工模型名均准确识别已评 case-01，且零泄密
        q_alias = self._run_submit("--judge-id", "geminiargon4", "--list-missing", "--json")
        self.assertEqual(q_alias.returncode, 0, q_alias.stderr)
        data_alias = json.loads(q_alias.stdout)
        self.assertEqual(data_alias["submitted_cases"], ["case-01"])
        self.assertEqual(data_alias["missing_cases"], ["case-02", "case-03"])
        self.assertNotIn("ORIG_ARGON", q_alias.stdout)
        self.assertNotIn("7.2", q_alias.stdout)

        q_mask = self._run_submit(
            "--judge-id", "brand-new-seat-99",
            "--judge-model", "Gemini_4_Argon",
            "--list-missing",
            "--json",
        )
        self.assertEqual(q_mask.returncode, 0, q_mask.stderr)
        data_mask = json.loads(q_mask.stdout)
        self.assertEqual(data_mask["submitted_cases"], ["case-01"])
        self.assertEqual(data_mask["missing_cases"], ["case-02", "case-03"])
        self.assertNotIn("judge-gemini-4-argon", q_mask.stdout)
        self.assertNotIn("ORIG_ARGON", q_mask.stdout)

        # 7) 汇总去重：同一评委以不同别名追加更正记录后，汇总时按最新一条生效且不虚增 judge_count
        corr = self._run_submit(
            "--case-id", "case-01",
            "--judge-id", "gemini4-argon-20261129",
            "--judge-model", "Gemini_4_Argon",
            "--D1", "8.0", "--D2", "6.0", "--D3", "4.0",
            "--evidence", "corrected argon",
            "--allow-overwrite",
            "--correction-reason", "复核硬锚点后更正",
        )
        self.assertEqual(corr.returncode, 0, corr.stderr)
        # 确认 superseding 正确关联到原 judge-gemini-4-argon 记录
        rows = review_log.read_reviews(self.log_path)
        self.assertEqual(rows[-1]["supersedes"], rows[0]["review_id"])

        merged = review_merge.merge_reviews(self.log_path, aggregate="mean")
        c01 = merged["cases"][f"{self.pack_id}/case-01"]
        # 独立评委共 6 位：argon(最新8.0), carbon(7.0), glm-5.3(7.0), glm-3.5(7.0), alice(6.0), bob(8.0)
        self.assertEqual(c01["judge_count"], 6)
        self.assertAlmostEqual(c01["D1"], round((8.0 + 7.0 + 7.0 + 7.0 + 6.0 + 8.0) / 6, 3), places=3)
        self.assertAlmostEqual(c01["D2"], 6.0, places=3)
        self.assertAlmostEqual(c01["D3"], 4.0, places=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
