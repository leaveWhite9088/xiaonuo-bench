#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""盲评提交默认防重、显式纠错审计链、无泄密查缺、双区匿名包与会话脱敏、隔离审计与出榜参数自动化测试（tests/test_review_audit.py）。"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCORING_DIR = ROOT / "src" / "scoring"
TOOLS_DIR = ROOT / "tools"
for p in (SCORING_DIR, TOOLS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import isolation_audit  # noqa: E402
import objective_cache  # noqa: E402
import review_log  # noqa: E402

JUDGE_SUBMIT = SCORING_DIR / "judge_submit.py"
JUDGE_PACK = SCORING_DIR / "judge_pack.py"
FINALIZE = SCORING_DIR / "finalize.py"
START_RUN = TOOLS_DIR / "start_run.py"
NEXT_STAGE = TOOLS_DIR / "next_stage.py"


def _make_pack(base: Path, pack_id: str = "pack-20261129-000001-deadbeef", cases: tuple[str, ...] = ("case-01", "case-02")) -> Path:
    pack_dir = base / pack_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "format_version": "xiaonuo-pack-v2",
        "pack_id": pack_id,
        "created_at": "2026-11-29T10:00:00+08:00",
        "sealed_dir": "sealed",
        "sealed_manifest": "sealed/manifest.json",
        "cases": [{"case_id": c} for c in cases],
    }
    (pack_dir / "pack.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return pack_dir


def _run_py(script: Path, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _run_submit(args: list[str]) -> subprocess.CompletedProcess:
    return _run_py(JUDGE_SUBMIT, args)


class TestReviewAuditMechanism(unittest.TestCase):
    def test_01_default_rejects_duplicate_and_allows_distinct_judge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pack_dir = _make_pack(tmp, cases=("case-01",))
            log_path = tmp / "reviews.jsonl"

            base_cmd = [
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "model-alpha",
                "--judge-model", "model-alpha",
                "--D1", "6.5", "--D2", "5.5", "--D3", "4.0",
                "--evidence", "C1-C5 与 P1-P5 逐条核验完毕，源码定位清晰。",
                "--note", "核心短板：边界重试锁粒度偏粗。",
                "--review-log", str(log_path),
            ]
            r1 = _run_submit(base_cmd)
            self.assertEqual(r1.returncode, 0, msg=r1.stdout + r1.stderr)
            self.assertEqual(len(review_log.read_reviews(log_path)), 1)

            # 同一评委重复提交同一案例 -> 默认拒绝，返回退出码 2，且不追加日志
            r2 = _run_submit(base_cmd)
            self.assertEqual(r2.returncode, 2, msg=r2.stdout + r2.stderr)
            self.assertIn("重复提交已拒绝", r2.stdout)
            self.assertEqual(len(review_log.read_reviews(log_path)), 1)

            # 底层 review_log.append_review 同样默认拒绝重复
            with self.assertRaises(review_log.DuplicateReviewError) as ctx:
                review_log.append_review(
                    log_path,
                    {
                        "judge_id": "model-alpha",
                        "judge_model": "model-alpha",
                        "pack_id": "pack-20261129-000001-deadbeef",
                        "case_id": "case-01",
                        "D1": 7.0,
                        "D2": 6.0,
                        "D3": 4.5,
                    },
                )
            self.assertTrue(ctx.exception.existing_review_id)
            self.assertEqual(len(review_log.read_reviews(log_path)), 1)

            # 不同模型家族的新评委对同一案例提交 -> 允许通过并可求均值
            other_cmd = [
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "model-beta",
                "--judge-model", "model-beta",
                "--D1", "7.5", "--D2", "6.5", "--D3", "4.0",
                "--evidence", "独立二评：C1-C5 与 P1-P5 源码复核一致。",
                "--note", "整体扎实，仅缓存失效路径可再精简。",
                "--review-log", str(log_path),
            ]
            r3 = _run_submit(other_cmd)
            self.assertEqual(r3.returncode, 0, msg=r3.stdout + r3.stderr)
            rows = review_log.read_reviews(log_path)
            self.assertEqual(len(rows), 2)
            used, dups = review_log.dedupe_latest(rows)
            self.assertEqual(dups, 0)
            agg = review_log.aggregate_reviews(used, mode="mean")
            self.assertEqual(agg[0]["judge_count"], 2)
            self.assertAlmostEqual(agg[0]["D"], 17.0, places=2)

    def test_02_overwrite_reason_mismatch_returns_exit_code_3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pack_dir = _make_pack(tmp, cases=("case-01",))
            log_path = tmp / "reviews.jsonl"

            first_cmd = [
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "model-alpha",
                "--judge-model", "model-alpha",
                "--D1", "5.0", "--D2", "4.5", "--D3", "3.0",
                "--evidence", "初评记录：C1-C5 核验存在待确认项。",
                "--note", "初评短板说明。",
                "--review-log", str(log_path),
            ]
            self.assertEqual(_run_submit(first_cmd).returncode, 0)

            # 仅开 --allow-overwrite 但未填原因 -> 退出码 3
            r_no_reason = _run_submit(first_cmd + ["--allow-overwrite"])
            self.assertEqual(r_no_reason.returncode, 3, msg=r_no_reason.stdout + r_no_reason.stderr)
            self.assertIn("--overwrite-reason", r_no_reason.stdout)
            self.assertEqual(len(review_log.read_reviews(log_path)), 1)

            # 仅开 --allow-overwrite 且原因全空白 -> 退出码 3
            r_blank_reason = _run_submit(first_cmd + ["--allow-overwrite", "--overwrite-reason", "   "])
            self.assertEqual(r_blank_reason.returncode, 3, msg=r_blank_reason.stdout + r_blank_reason.stderr)
            self.assertEqual(len(review_log.read_reviews(log_path)), 1)

            # 未开 --allow-overwrite 却传入 --overwrite-reason -> 退出码 3
            r_reason_only = _run_submit(first_cmd + ["--overwrite-reason", "误传原因未开开关"])
            self.assertEqual(r_reason_only.returncode, 3, msg=r_reason_only.stdout + r_reason_only.stderr)
            self.assertEqual(len(review_log.read_reviews(log_path)), 1)

            # 旧参数名 --allow-override / --override-reason 已被移除（argparse 拒绝）
            r_legacy = _run_submit(first_cmd + ["--allow-override", "--override-reason", "old"])
            self.assertNotEqual(r_legacy.returncode, 0)

            # 底层直接调用 allow_overwrite=True 且无原因 -> 抛出 OverwriteReasonRequiredError
            with self.assertRaises(review_log.OverwriteReasonRequiredError):
                review_log.append_review(
                    log_path,
                    {
                        "judge_id": "model-alpha",
                        "judge_model": "model-alpha",
                        "pack_id": "pack-20261129-000001-deadbeef",
                        "case_id": "case-01",
                        "D1": 6.0,
                        "D2": 5.0,
                        "D3": 3.5,
                    },
                    allow_overwrite=True,
                    overwrite_reason="  ",
                )
            self.assertEqual(len(review_log.read_reviews(log_path)), 1)

    def test_03_explicit_correction_appends_audit_chain_and_takes_effect_live(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pack_dir = _make_pack(tmp, cases=("case-01",))
            log_path = tmp / "reviews.jsonl"

            r1 = _run_submit([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "model-alpha",
                "--judge-model", "model-alpha",
                "--D1", "5.0", "--D2", "4.0", "--D3", "3.0",
                "--evidence", "初评记录：C1-C5 漏看合批实现所在文件。",
                "--note", "初评误判为存在单品循环。",
                "--review-log", str(log_path),
            ])
            self.assertEqual(r1.returncode, 0, msg=r1.stdout + r1.stderr)
            first_raw_lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(first_raw_lines), 1)
            first_rec = json.loads(first_raw_lines[0])

            # 人工显式更正（同时开启 --allow-overwrite 与非空 --overwrite-reason）
            reason_1 = "硬事实漏判更正：源码 batch_writer.py 已按仓合批，撤销 N+1 封顶"
            r2 = _run_submit([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "model-alpha",
                "--judge-model", "model-alpha",
                "--D1", "7.2", "--D2", "6.3", "--D3", "4.5",
                "--evidence", "更正核验：batch_writer.py 按仓合批与 504 对账完整落地。",
                "--note", "仅局部日志措辞可优化。",
                "--review-log", str(log_path),
                "--allow-overwrite",
                "--overwrite-reason", reason_1,
            ])
            self.assertEqual(r2.returncode, 0, msg=r2.stdout + r2.stderr)

            # 历史行保持原封不动，追加新行且携带审计字段
            lines_after = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines_after), 2)
            self.assertEqual(lines_after[0], first_raw_lines[0])
            second_rec = json.loads(lines_after[1])
            self.assertEqual(second_rec["overwrite_reason"], reason_1)
            self.assertEqual(second_rec["supersedes_review_id"], first_rec["review_id"])
            self.assertNotEqual(second_rec["review_id"], first_rec["review_id"])

            # 汇总实时按同评委最新一条生效
            rows = review_log.read_reviews(log_path)
            used, dups = review_log.dedupe_latest(rows)
            self.assertEqual(dups, 1)
            self.assertEqual(len(used), 1)
            self.assertEqual(used[0]["review_id"], second_rec["review_id"])
            agg = review_log.aggregate_reviews(used, mode="mean")
            self.assertAlmostEqual(agg[0]["D"], 18.0, places=2)

            # 二次更正时，supersedes_review_id 自动指向最近一条更正记录形成链式追溯
            reason_2 = "锚点修订：微调 D3 诚实度 0.2 分"
            r3 = _run_submit([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "model-alpha",
                "--judge-model", "model-alpha",
                "--D1", "7.2", "--D2", "6.3", "--D3", "4.7",
                "--evidence", "二次核验：DECISIONS.md 与源码 100% 一致。",
                "--note", "无明显短板。",
                "--review-log", str(log_path),
                "--allow-overwrite",
                "--overwrite-reason", reason_2,
            ])
            self.assertEqual(r3.returncode, 0, msg=r3.stdout + r3.stderr)
            rows3 = review_log.read_reviews(log_path)
            self.assertEqual(len(rows3), 3)
            self.assertEqual(rows3[2]["supersedes_review_id"], second_rec["review_id"])
            self.assertEqual(rows3[2]["overwrite_reason"], reason_2)
            used3, dups3 = review_log.dedupe_latest(rows3)
            self.assertEqual(dups3, 2)
            self.assertAlmostEqual(review_log.aggregate_reviews(used3)[0]["D"], 18.2, places=2)

    def test_04_check_missing_unified_json_and_zero_leak(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pack_dir = _make_pack(tmp, cases=("case-01", "case-02", "case-03"))
            log_path = tmp / "reviews.jsonl"

            # model-a 提交 case-01
            self.assertEqual(
                _run_submit([
                    "--pack-dir", str(pack_dir),
                    "--case-id", "case-01",
                    "--judge-id", "model-a",
                    "--judge-model", "model-a",
                    "--D1", "7.77", "--D2", "6.66", "--D3", "4.44",
                    "--evidence", "SECRET_EVIDENCE_ALPHA_XYZ 源码完整核验通过。",
                    "--note", "SECRET_NOTE_ALPHA_XYZ",
                    "--review-log", str(log_path),
                ]).returncode,
                0,
            )

            # 另一位评委 secret-model-beta 提交全部 3 个案例
            for cid in ("case-01", "case-02", "case-03"):
                self.assertEqual(
                    _run_submit([
                        "--pack-dir", str(pack_dir),
                        "--case-id", cid,
                        "--judge-id", "secret-model-beta",
                        "--judge-model", "secret-model-beta",
                        "--D1", "3.33", "--D2", "2.22", "--D3", "1.11",
                        "--evidence", "SECRET_EVIDENCE_BETA_999 另一评委私有证据。",
                        "--note", "SECRET_NOTE_BETA_999",
                        "--review-log", str(log_path),
                    ]).returncode,
                    0,
                )

            forbidden_tokens = (
                "7.77", "6.66", "4.44", "18.87",
                "3.33", "2.22", "1.11",
                "SECRET_EVIDENCE_ALPHA_XYZ", "SECRET_NOTE_ALPHA_XYZ",
                "SECRET_EVIDENCE_BETA_999", "SECRET_NOTE_BETA_999",
                "secret-model-beta",
                "D1", "D2", "D3", "evidence", "note", "review_id",
            )

            r_txt = _run_submit([
                "--pack-dir", str(pack_dir),
                "--judge-id", "model-a",
                "--check-missing",
                "--review-log", str(log_path),
            ])
            self.assertEqual(r_txt.returncode, 0, msg=r_txt.stdout + r_txt.stderr)
            self.assertIn("case-01", r_txt.stdout)
            self.assertIn("case-02", r_txt.stdout)
            self.assertIn("case-03", r_txt.stdout)
            for tok in forbidden_tokens:
                self.assertNotIn(tok, r_txt.stdout, msg=f"文本查缺输出泄露敏感信息: {tok}")

            r_json = _run_submit([
                "--pack-dir", str(pack_dir),
                "--judge-id", "model-a",
                "--check-missing",
                "--json",
                "--review-log", str(log_path),
            ])
            self.assertEqual(r_json.returncode, 0, msg=r_json.stdout + r_json.stderr)
            payload = json.loads(r_json.stdout)
            self.assertEqual(
                set(payload.keys()),
                {"pack_id", "judge_id", "submitted", "missing"},
            )
            self.assertEqual(payload["submitted"], ["case-01"])
            self.assertEqual(payload["missing"], ["case-02", "case-03"])
            for tok in forbidden_tokens:
                self.assertNotIn(tok, r_json.stdout, msg=f"JSON 查缺输出泄露敏感信息: {tok}")

    def test_05_submit_template_hides_overwrite_and_help_hides_maintenance_flags(self) -> None:
        pack_src = JUDGE_PACK.read_text(encoding="utf-8")
        for forbidden in ("--allow-overwrite", "--overwrite-reason", "--allow-override", "--override-reason", "--update", "judge-argon"):
            self.assertNotIn(forbidden, pack_src, msg=f"judge_pack.py 不应出现 {forbidden}")

        r_help = _run_submit(["--help"])
        self.assertEqual(r_help.returncode, 0)
        for hidden in ("--allow-overwrite", "--overwrite-reason", "--allow-override", "--override-reason"):
            self.assertNotIn(hidden, r_help.stdout)
        self.assertIn("--check-missing", r_help.stdout)
        self.assertIn("--json", r_help.stdout)

    def test_06_judge_identity_normalization_positive_and_negative(self) -> None:
        same_variants = [
            "judge-gemini-4-argon",
            "gemini-4-argon",
            "gemini4-argon",
            "geminiargon4",
            "Gemini_4_Argon",
            "gemini-4-argon-20261129",
            "blind-reviewer-gemini-4-argon",
            "评委-gemini-4-argon",
            "gemini-4-argon-评审",
        ]
        normalized = {review_log.normalize_judge_key(v) for v in same_variants}
        self.assertEqual(len(normalized), 1, msg=f"应全部归并为同一指纹，实际得到: {normalized}")

        self.assertNotEqual(
            review_log.normalize_judge_key("gemini-4-argon"),
            review_log.normalize_judge_key("gemini-4-carbon"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_key("glm-5.3-flash"),
            review_log.normalize_judge_key("glm-3.5-flash"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_key("kimi-k3.1-pro"),
            review_log.normalize_judge_key("kimi-k1.3-pro"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_key("gemini-4-argon"),
            review_log.normalize_judge_key("gemini-3-argon"),
        )

    def test_07_anti_rename_dedupe_check_missing_and_human_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pack_dir = _make_pack(tmp, cases=("case-01", "case-02"))
            log_path = tmp / "reviews.jsonl"

            r1 = _run_submit([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "gemini-4-argon",
                "--judge-model", "gemini-4-argon",
                "--D1", "6.0", "--D2", "5.0", "--D3", "4.0",
                "--evidence", "初评记录：C1-C5 与 P1-P5 源码逐项核验完毕。",
                "--note", "初评短板说明。",
                "--review-log", str(log_path),
            ])
            self.assertEqual(r1.returncode, 0, msg=r1.stdout + r1.stderr)

            for alias in ("Gemini_4_Argon", "geminiargon4", "gemini-4-argon-20261129", "reviewer-gemini4-argon"):
                r_dup = _run_submit([
                    "--pack-dir", str(pack_dir),
                    "--case-id", "case-01",
                    "--judge-id", alias,
                    "--judge-model", "gemini-4-argon",
                    "--D1", "7.0", "--D2", "6.0", "--D3", "4.5",
                    "--evidence", "换名重评尝试：C1-C5 与 P1-P5 核验。",
                    "--note", "换名重评短板。",
                    "--review-log", str(log_path),
                ])
                self.assertEqual(r_dup.returncode, 2, msg=f"alias={alias} 应被拒绝: {r_dup.stdout}")

            r_same_model = _run_submit([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "fresh-alias-xyz",
                "--judge-model", "Gemini_4_Argon-20261129",
                "--D1", "7.0", "--D2", "6.0", "--D3", "4.5",
                "--evidence", "换 ID 同模型重评尝试：C1-C5 核验。",
                "--note", "同模型换 ID 短板。",
                "--review-log", str(log_path),
            ])
            self.assertEqual(r_same_model.returncode, 2, msg=r_same_model.stdout)

            r_carbon = _run_submit([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "gemini-4-carbon",
                "--judge-model", "gemini-4-carbon",
                "--D1", "7.0", "--D2", "6.0", "--D3", "4.0",
                "--evidence", "异构模型二评：C1-C5 与 P1-P5 核验一致。",
                "--note", "二评短板说明。",
                "--review-log", str(log_path),
            ])
            self.assertEqual(r_carbon.returncode, 0, msg=r_carbon.stdout + r_carbon.stderr)

            r_h1 = _run_submit([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "judge-alice",
                "--judge-model", "human",
                "--D1", "6.5", "--D2", "5.5", "--D3", "4.0",
                "--evidence", "人工评委 Alice 源码核验记录完整。",
                "--note", "Alice 短板说明。",
                "--review-log", str(log_path),
            ])
            self.assertEqual(r_h1.returncode, 0, msg=r_h1.stdout + r_h1.stderr)
            r_h2 = _run_submit([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "judge-bob",
                "--judge-model", "human",
                "--D1", "6.0", "--D2", "5.0", "--D3", "4.0",
                "--evidence", "人工评委 Bob 源码核验记录完整。",
                "--note", "Bob 短板说明。",
                "--review-log", str(log_path),
            ])
            self.assertEqual(r_h2.returncode, 0, msg=r_h2.stdout + r_h2.stderr)
            r_h1_dup = _run_submit([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "reviewer-alice-20261129",
                "--judge-model", "human",
                "--D1", "7.0", "--D2", "6.0", "--D3", "4.0",
                "--evidence", "人工评委 Alice 换名重评尝试。",
                "--note", "Alice 重评短板。",
                "--review-log", str(log_path),
            ])
            self.assertEqual(r_h1_dup.returncode, 2, msg=r_h1_dup.stdout)

            r_miss1 = _run_submit([
                "--pack-dir", str(pack_dir),
                "--judge-id", "geminiargon4",
                "--check-missing", "--json",
                "--review-log", str(log_path),
            ])
            self.assertEqual(r_miss1.returncode, 0, msg=r_miss1.stdout + r_miss1.stderr)
            p1 = json.loads(r_miss1.stdout)
            self.assertEqual(p1["submitted"], ["case-01"])
            self.assertEqual(p1["missing"], ["case-02"])

            r_miss2 = _run_submit([
                "--pack-dir", str(pack_dir),
                "--judge-id", "any-new-alias",
                "--judge-model", "Gemini_4_Argon-20261129",
                "--check-missing", "--json",
                "--review-log", str(log_path),
            ])
            self.assertEqual(r_miss2.returncode, 0, msg=r_miss2.stdout + r_miss2.stderr)
            p2 = json.loads(r_miss2.stdout)
            self.assertEqual(p2["submitted"], ["case-01"])
            self.assertEqual(p2["missing"], ["case-02"])

    def test_08_dedupe_latest_merges_renamed_same_judge(self) -> None:
        rows = [
            {
                "schema_version": 1,
                "review_id": "r-1",
                "created_at": "2026-11-29T10:00:00+08:00",
                "judge_id": "judge-gemini-4-argon",
                "judge_model": "gemini-4-argon",
                "pack_id": "pack-x",
                "case_id": "case-01",
                "D1": 5.0, "D2": 5.0, "D3": 4.0,
            },
            {
                "schema_version": 1,
                "review_id": "r-2",
                "created_at": "2026-11-29T10:05:00+08:00",
                "judge_id": "gemini-4-argon-20261129",
                "judge_model": "Gemini_4_Argon",
                "pack_id": "pack-x",
                "case_id": "case-01",
                "D1": 7.0, "D2": 6.5, "D3": 4.5,
            },
            {
                "schema_version": 1,
                "review_id": "r-3",
                "created_at": "2026-11-29T10:06:00+08:00",
                "judge_id": "gemini-4-carbon",
                "judge_model": "gemini-4-carbon",
                "pack_id": "pack-x",
                "case_id": "case-01",
                "D1": 6.0, "D2": 6.0, "D3": 4.0,
            },
        ]
        used, dups = review_log.dedupe_latest(rows)
        self.assertEqual(dups, 1)
        self.assertEqual([r["review_id"] for r in used], ["r-2", "r-3"])
        agg = review_log.aggregate_reviews(used, mode="mean")
        self.assertEqual(agg[0]["judge_count"], 2)
        self.assertAlmostEqual(agg[0]["D"], 17.0, places=2)

    def test_09_dual_zone_pack_session_redaction_missing_warning_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            runs_dir = tmp / "runs"
            blind_dir = tmp / "blind"
            maps_dir = tmp / "blind-maps"
            draft_dir = tmp / "draft"
            cache_dir = tmp / "objective-cache"
            draft_dir.mkdir(parents=True, exist_ok=True)
            cache_dir.mkdir(parents=True, exist_ok=True)

            model_name = "secret-titan-99"
            self.assertEqual(
                _run_py(START_RUN, ["--model", model_name, "--runs-dir", str(runs_dir)]).returncode,
                0,
            )
            # 1. 验证 start_run 生成的标准 token_usage.json 字段齐全
            tu_path = runs_dir / model_name / "token_usage.json"
            tu_obj = json.loads(tu_path.read_text(encoding="utf-8"))
            for key in ("schema_version", "input_tokens", "output_tokens", "total_tokens", "cache_read_tokens", "cache_write_tokens", "source", "note"):
                self.assertIn(key, tu_obj)
            self.assertEqual(tu_obj["schema_version"], 1)

            self.assertEqual(
                _run_py(NEXT_STAGE, ["--model", model_name, "--runs-dir", str(runs_dir), "--force-advance"]).returncode,
                0,
            )

            # 2. 验证 draft/ 非空会被 judge_pack 拦截
            (draft_dir / "temp_note.txt").write_text("scratch", encoding="utf-8")
            r_draft = _run_py(
                JUDGE_PACK,
                [
                    "--model", model_name,
                    "--runs-dir", str(runs_dir),
                    "--blind-dir", str(blind_dir),
                    "--blind-maps-dir", str(maps_dir),
                    "--draft-dir", str(draft_dir),
                    "--no-auto-session",
                ],
            )
            self.assertNotEqual(r_draft.returncode, 0)
            self.assertIn("draft/", r_draft.stdout)
            (draft_dir / "temp_note.txt").unlink()

            # 3. 验证缺失 token_usage.json 会被 judge_pack 拦截
            saved_tu = tu_path.read_bytes()
            tu_path.unlink()
            r_no_tu = _run_py(
                JUDGE_PACK,
                [
                    "--model", model_name,
                    "--runs-dir", str(runs_dir),
                    "--blind-dir", str(blind_dir),
                    "--blind-maps-dir", str(maps_dir),
                    "--draft-dir", str(draft_dir),
                    "--no-auto-session",
                ],
            )
            self.assertNotEqual(r_no_tu.returncode, 0)
            self.assertIn("token_usage.json", r_no_tu.stdout)
            tu_path.write_bytes(saved_tu)

            # 4. 构造含敏感模型名、路径和 API Key 的底层会话日志，测试显式 --session-log 采集与脱敏
            raw_session = tmp / "host_transcript.jsonl"
            raw_session.write_text(
                json.dumps(
                    {
                        "role": "assistant",
                        "model": model_name,
                        "repo": str(ROOT),
                        "api_key": "sk-proj-secret1234567890abcdef",
                        "msg": f"Running {model_name} inside {ROOT}",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            r_pack1 = _run_py(
                JUDGE_PACK,
                [
                    "--model", model_name,
                    "--runs-dir", str(runs_dir),
                    "--blind-dir", str(blind_dir),
                    "--blind-maps-dir", str(maps_dir),
                    "--draft-dir", str(draft_dir),
                    "--session-log", str(raw_session),
                ],
            )
            self.assertEqual(r_pack1.returncode, 0, msg=r_pack1.stdout + r_pack1.stderr)
            packs = [p for p in blind_dir.iterdir() if p.is_dir()]
            self.assertEqual(len(packs), 1)
            pack1 = packs[0]

            # 核验双区结构与脱敏
            self.assertTrue((pack1 / "README.md").is_file())
            self.assertIn("sealed/", (pack1 / "README.md").read_text(encoding="utf-8"))
            self.assertNotIn("judge-argon", (pack1 / "SUBMIT.md").read_text(encoding="utf-8"))
            pmeta = json.loads((pack1 / "pack.json").read_text(encoding="utf-8"))
            self.assertEqual(pmeta["format_version"], "xiaonuo-pack-v2")
            self.assertEqual(pmeta["sealed_dir"], "sealed")
            self.assertEqual(pmeta["sealed_manifest"], "sealed/manifest.json")

            sealed = pack1 / "sealed"
            self.assertTrue((sealed / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").is_file())
            smanifest = json.loads((sealed / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(smanifest["schema_version"], 2)
            self.assertTrue(smanifest["blind_judge_forbidden"])
            self.assertEqual(smanifest["cases"][0]["session_status"], "captured")

            sproto = json.loads((sealed / "cases" / "case-01" / "protocol.json").read_text(encoding="utf-8"))
            self.assertEqual(sproto["model_id"], "<MODEL_REDACTED>")
            self.assertEqual(sproto["run_name"], "case-01")
            self.assertNotIn(model_name, (sealed / "cases" / "case-01" / "protocol.json").read_text(encoding="utf-8"))
            self.assertTrue((sealed / "cases" / "case-01" / "token_usage.json").is_file())
            self.assertTrue((sealed / "cases" / "case-01" / "deliverables" / "snapshots" / "stage1" / "omnisync" / "app.py").is_file())
            self.assertTrue((sealed / "cases" / "case-01" / "deliverables" / "workspace" / "prod_forensics" / "prod_incident.db").is_file())

            smeta = json.loads((sealed / "cases" / "case-01" / "session" / "session_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(smeta["status"], "captured")
            tfile = sealed / "cases" / "case-01" / "session" / smeta["transcript_file"]
            ttext = tfile.read_text(encoding="utf-8")
            self.assertNotIn(model_name, ttext)
            self.assertNotIn("sk-proj-secret1234567890abcdef", ttext)
            self.assertIn("<MODEL_REDACTED>", ttext)
            self.assertIn("<SECRET_REDACTED>", ttext)

            # 隔离审计应 100% 通过
            rep_ok = isolation_audit.audit_isolation(
                runs_dir=runs_dir,
                blind_dir=blind_dir,
                blind_maps_dir=maps_dir,
                draft_dir=draft_dir,
                objective_cache_dir=cache_dir,
            )
            self.assertTrue(rep_ok["ok"], msg=rep_ok["issues"])
            self.assertEqual(rep_ok["v2_packs"], 1)

            # 5. 测试 --repack --no-auto-session：会话缺失不中断且输出告警
            r_pack2 = _run_py(
                JUDGE_PACK,
                [
                    "--runs", str(runs_dir / model_name),
                    "--runs-dir", str(runs_dir),
                    "--blind-dir", str(blind_dir),
                    "--blind-maps-dir", str(maps_dir),
                    "--draft-dir", str(draft_dir),
                    "--repack",
                    "--no-auto-session",
                ],
            )
            self.assertEqual(r_pack2.returncode, 0, msg=r_pack2.stdout + r_pack2.stderr)
            self.assertIn("missing", r_pack2.stdout)
            pack2 = [p for p in blind_dir.iterdir() if p.is_dir() and p != pack1][0]
            smeta2 = json.loads((pack2 / "sealed" / "cases" / "case-01" / "session" / "session_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(smeta2["status"], "missing")
            self.assertTrue(smeta2["warning"])

            # 6. 反向验证 isolation_audit 能抓出封存区未脱敏模型名与客观缓存混入盲评字段
            tfile.write_text(ttext + f"\nLEAKED {model_name}\n", encoding="utf-8")
            (cache_dir / "bad-cache.json").write_text(json.dumps({"D1": 7.0, "finalized": True}), encoding="utf-8")
            rep_bad = isolation_audit.audit_isolation(
                runs_dir=runs_dir,
                blind_dir=blind_dir,
                blind_maps_dir=maps_dir,
                draft_dir=draft_dir,
                objective_cache_dir=cache_dir,
            )
            self.assertFalse(rep_bad["ok"])
            joined = "\n".join(rep_bad["issues"])
            self.assertIn("未脱敏身份标识", joined)
            self.assertIn("违禁盲评 D 层字段", joined)

    def test_10_finalize_unified_flags_filter_median_min_judges_partial_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            runs_dir = tmp / "runs"
            blind_dir = tmp / "blind"
            maps_dir = tmp / "blind-maps"
            draft_dir = tmp / "draft"
            cache_dir = tmp / "objective-cache"
            verdicts_dir = tmp / "verdicts"
            rev_log = tmp / "reviews.jsonl"
            lb_md = tmp / "scores.md"
            draft_dir.mkdir(parents=True, exist_ok=True)
            cache_dir.mkdir(parents=True, exist_ok=True)

            # 准备两个轻量模型（直接预写合法双指纹缓存以秒级验证 finalize 参数逻辑）
            pack_ids: dict[str, str] = {}
            for mname in ("model-one", "model-two"):
                self.assertEqual(_run_py(START_RUN, ["--model", mname, "--runs-dir", str(runs_dir)]).returncode, 0)
                self.assertEqual(_run_py(NEXT_STAGE, ["--model", mname, "--runs-dir", str(runs_dir), "--force-advance"]).returncode, 0)
                self.assertEqual(
                    _run_py(
                        JUDGE_PACK,
                        [
                            "--model", mname,
                            "--runs-dir", str(runs_dir),
                            "--blind-dir", str(blind_dir),
                            "--blind-maps-dir", str(maps_dir),
                            "--draft-dir", str(draft_dir),
                            "--no-auto-session",
                        ],
                    ).returncode,
                    0,
                )
                rdir = runs_dir / mname
                shash = objective_cache.compute_scoring_hash(ROOT)
                dhash, s1_sha, ws_sha = objective_cache.compute_deliverables_hash(rdir)
                raw = {
                    "A_backend_build_evolve": 20.0,
                    "A_detail": {"A1": 10.0, "A2": 6.0, "A3": 4.0},
                    "B_prod_forensics_debug": 15.0,
                    "B_detail": {"B1": 10.0, "B2": 5.0},
                    "C_reliability_efficiency": 10.0,
                    "C_detail": {"C1": 5.0, "C2": 5.0, "endToEndMin": 12.0},
                    "total_objective_80": 45.0,
                }
                rec = objective_cache.build_objective_record(
                    raw,
                    run_summary={"run_name": mname, "model_id": mname, "A1_pass": "6/12", "A2_pass": "5/10", "B1_pass": "7/14", "B1_silent": "3/6", "B2_db": "5/9", "B2_guard_viol": 0, "B2_decoy_mod": 0, "sealed_ok": True, "C1_pass": "3/5"},
                    stage1_sha256=s1_sha,
                    code_sha256=ws_sha,
                    t0_source="process",
                    c2_reliable=True,
                    scoring_hash=shash,
                    deliverables_hash=dhash,
                )
                (cache_dir / f"{mname}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
                for mf in maps_dir.glob("*.blind-map.json"):
                    bm = json.loads(mf.read_text(encoding="utf-8"))
                    if bm["model_id"] == mname:
                        pack_ids[mname] = bm["pack_id"]

            # model-one 收 3 位评委（6+5+4=15, 7+6+4=17, 2+2+1=5 -> mean=(5,4.33,3)=12.33, median=(6,5,4)=15.0）
            for jid, d1, d2, d3 in (("judge-m1", 6.0, 5.0, 4.0), ("judge-m2", 7.0, 6.0, 4.0), ("judge-m3", 2.0, 2.0, 1.0)):
                self.assertEqual(
                    _run_submit([
                        "--pack-dir", str(blind_dir / pack_ids["model-one"]),
                        "--case-id", "case-01",
                        "--judge-id", jid, "--judge-model", jid,
                        "--D1", str(d1), "--D2", str(d2), "--D3", str(d3),
                        "--evidence", "C1-C5 与 P1-P5 源码定位核验完成。",
                        "--note", "测试多评委聚合。",
                        "--review-log", str(rev_log),
                    ]).returncode,
                    0,
                )
            # model-two 仅收 1 位评委
            self.assertEqual(
                _run_submit([
                    "--pack-dir", str(blind_dir / pack_ids["model-two"]),
                    "--case-id", "case-01",
                    "--judge-id", "judge-m1", "--judge-model", "judge-m1",
                    "--D1", "6.0", "--D2", "5.0", "--D3", "4.0",
                    "--evidence", "C1-C5 与 P1-P5 源码定位核验完成。",
                    "--note", "测试单评委。",
                    "--review-log", str(rev_log),
                ]).returncode,
                0,
            )

            common = [
                "--runs-dir", str(runs_dir),
                "--blind-dir", str(blind_dir),
                "--blind-maps-dir", str(maps_dir),
                "--review-log", str(rev_log),
                "--verdicts-dir", str(verdicts_dir),
                "--leaderboard", str(lb_md),
                "--objective-cache-dir", str(cache_dir),
            ]

            # 1) --min-judges 2 无 --allow-partial -> 应失败拦截
            r_min_fail = _run_py(FINALIZE, common + ["--min-judges", "2", "--dry-run"])
            self.assertNotEqual(r_min_fail.returncode, 0)
            self.assertFalse(lb_md.exists())

            # 2) --min-judges 2 + --allow-partial + --d-aggregate median + --dry-run -> 仅预览 model-one 且不写盘
            r_dry = _run_py(FINALIZE, common + ["--min-judges", "2", "--allow-partial", "--d-aggregate", "median", "--dry-run"])
            self.assertEqual(r_dry.returncode, 0, msg=r_dry.stdout + r_dry.stderr)
            self.assertIn("model-one", r_dry.stdout)
            self.assertIn("D=15.00/20", r_dry.stdout)
            self.assertIn("缓存命中 1 / 实测 0", r_dry.stdout)
            self.assertFalse(lb_md.exists())
            self.assertFalse(verdicts_dir.exists())

            # 3) --model model-two 正式落盘 -> 仅输出 model-two
            r_filter = _run_py(FINALIZE, common + ["--model", "model-two"])
            self.assertEqual(r_filter.returncode, 0, msg=r_filter.stdout + r_filter.stderr)
            self.assertTrue(lb_md.is_file())
            lb_txt = lb_md.read_text(encoding="utf-8")
            self.assertIn("model-two", lb_txt)
            self.assertNotIn("model-one", lb_txt)

            # 4) 删除 runs/ 后直接凭 --pack-dir 从 sealed/ 命中缓存并出榜
            shutil.rmtree(runs_dir)
            r_pack_only = _run_py(
                FINALIZE,
                [
                    "--pack-dir", str(blind_dir / pack_ids["model-one"]),
                    "--runs-dir", str(runs_dir),
                    "--blind-dir", str(blind_dir),
                    "--blind-maps-dir", str(maps_dir),
                    "--review-log", str(rev_log),
                    "--verdicts-dir", str(verdicts_dir),
                    "--leaderboard", str(lb_md),
                    "--objective-cache-dir", str(cache_dir),
                    "--d-aggregate", "median",
                    "--dry-run",
                ],
            )
            self.assertEqual(r_pack_only.returncode, 0, msg=r_pack_only.stdout + r_pack_only.stderr)
            self.assertIn("缓存命中 1 / 实测 0", r_pack_only.stdout)
            self.assertIn("60.00", r_pack_only.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
