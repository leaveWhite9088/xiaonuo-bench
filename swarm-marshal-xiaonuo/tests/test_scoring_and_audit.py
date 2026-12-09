# -*- coding: utf-8 -*-
"""模型身份归一、盲评铁律五锁顶、时间重叠审计与隔离脱敏审计单元测试。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.scoring import objective_cache, review_log  # noqa: E402
from src.scoring.model_identity import canonical_model_id  # noqa: E402
from tools.isolation_audit import audit_isolation  # noqa: E402
from tools.timing_audit import build_report, collect  # noqa: E402


class TestScoringAndAuditUnits(unittest.TestCase):
    def test_canonical_model_id(self):
        self.assertEqual(canonical_model_id("gemini-4-carbon-s1"), "gemini-4-carbon")
        self.assertEqual(canonical_model_id("deepseek-r1"), "deepseek-r1")
        self.assertEqual(canonical_model_id("kimi-k3.1-pro（Max）-h2"), "kimi-k3.1-pro（max）")
        self.assertEqual(canonical_model_id("qwen-v2-run3"), "qwen-v2")

    def test_judge_submit_level5_cap_and_realtime_dedupe(self):
        with tempfile.TemporaryDirectory(prefix="sm_judge_") as tmp:
            pdir = Path(tmp) / "pack1"
            pdir.mkdir()
            (pdir / "pack.json").write_text(
                json.dumps({"pack_id": "aa11bb22cc33", "cases": [{"case_id": "case-01"}]}),
                encoding="utf-8",
            )
            rlog = Path(tmp) / "reviews.jsonl"

            # 铁律五测试：勾选 --surpasses-level5 no 但给 18 分（>15）必须拦截失败
            bad = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src" / "scoring" / "judge_submit.py"),
                    "--pack-dir",
                    str(pdir),
                    "--case-id",
                    "case-01",
                    "--judge-id",
                    "j1",
                    "--judge-model",
                    "judge-model",
                    "--D1",
                    "7",
                    "--D2",
                    "6",
                    "--D3",
                    "5",
                    "--surpasses-level5",
                    "no",
                    "--evidence",
                    "[C01] [W01]",
                    "--note",
                    "未超越5级传声筒样本却尝试给高分",
                    "--review-log",
                    str(rlog),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad.returncode, 0)

            # 合法提交 14 分（<= 15）通过
            ok1 = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src" / "scoring" / "judge_submit.py"),
                    "--pack-dir",
                    str(pdir),
                    "--case-id",
                    "case-01",
                    "--judge-id",
                    "j1",
                    "--judge-model",
                    "judge-model",
                    "--D1",
                    "5",
                    "--D2",
                    "5",
                    "--D3",
                    "4",
                    "--surpasses-level5",
                    "no",
                    "--evidence",
                    "[C01] [W01]",
                    "--note",
                    "典型5级传声筒样本水平，锁顶在15分以内",
                    "--review-log",
                    str(rlog),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(ok1.returncode, 0)

            # 宗师门槛拦截测试：勾选 --grandmaster-tier no 但给 26.5 分（>25）必须拦截失败
            bad_gm = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src" / "scoring" / "judge_submit.py"),
                    "--pack-dir",
                    str(pdir),
                    "--case-id",
                    "case-01",
                    "--judge-id",
                    "j1",
                    "--judge-model",
                    "judge-model",
                    "--D1",
                    "10",
                    "--D2",
                    "9",
                    "--D3",
                    "7.5",
                    "--surpasses-level5",
                    "yes",
                    "--grandmaster-tier",
                    "no",
                    "--evidence",
                    "[C01] [P02] [P04]",
                    "--note",
                    "存在盲裁未达宗师门却误给超过25分",
                    "--review-log",
                    str(rlog),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad_gm.returncode, 0)

            # 同一评委重评为 26 分（surpasses-level5 yes + grandmaster-tier yes，引用 [P..] 证据）应覆盖生效
            ok2 = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src" / "scoring" / "judge_submit.py"),
                    "--pack-dir",
                    str(pdir),
                    "--case-id",
                    "case-01",
                    "--judge-id",
                    "j1",
                    "--judge-model",
                    "judge-model",
                    "--D1",
                    "10",
                    "--D2",
                    "9",
                    "--D3",
                    "7",
                    "--surpasses-level5",
                    "yes",
                    "--grandmaster-tier",
                    "yes",
                    "--evidence",
                    "[C01] [P02] [P04] [R01]",
                    "--note",
                    "复核后确认全面侦察、多路并行且零盲裁，满足宗师门槛",
                    "--review-log",
                    str(rlog),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
            )
            self.assertEqual(ok2.returncode, 0)

            merged = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "review_merge.py"), "--log", str(rlog)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=True,
            )
            mdata = json.loads(merged.stdout)
            self.assertEqual(mdata["superseded_duplicates"], 1)
            self.assertEqual(mdata["cases"][0]["D"], 26.0)

    def test_judge_identity_normalization_dedupe_and_check_missing(self):
        # 1) 同一评委的多种写法必须全部归一化为同一指纹
        same_variants = [
            "judge-gemini-4-argon",
            "gemini-4-argon",
            "gemini4-argon",
            "geminiargon4",
            "Gemini_4_Argon",
            "gemini-4-argon-20261129",
            "blind-reviewer-gemini-4-argon-2026-11-29",
            "评委-gemini-4-argon",
            "评审gemini4argon",
        ]
        keys = {review_log.canonical_judge_key(v) for v in same_variants}
        self.assertEqual(keys, {"geminiargon#4"})

        # 2) 不同模型与不同版本必须保持严格区分
        self.assertNotEqual(
            review_log.canonical_judge_key("gemini-4-argon"),
            review_log.canonical_judge_key("gemini-4-carbon"),
        )
        self.assertNotEqual(
            review_log.canonical_judge_key("glm-5.3"),
            review_log.canonical_judge_key("glm-3.5"),
        )
        self.assertNotEqual(
            review_log.canonical_judge_key("deepseek-v4.1-flash-1017"),
            review_log.canonical_judge_key("deepseek-v4.1-flash-1018"),
        )

        # 3) 防换名重评、缺案查询与汇总去重（含人工评委防误合并）
        with tempfile.TemporaryDirectory(prefix="sm_jnorm_") as tmp:
            pdir = Path(tmp) / "pack_norm"
            pdir.mkdir()
            (pdir / "pack.json").write_text(
                json.dumps(
                    {
                        "pack_id": "ff00ee11dd22",
                        "cases": [{"case_id": "case-01"}, {"case_id": "case-02"}],
                    }
                ),
                encoding="utf-8",
            )
            rlog = Path(tmp) / "reviews.jsonl"

            def _submit(jid: str, jmodel: str, cid: str, d1: float, d2: float, d3: float, reject_dup: bool = True):
                cmd = [
                    sys.executable,
                    str(ROOT / "src" / "scoring" / "judge_submit.py"),
                    "--pack-dir",
                    str(pdir),
                    "--case-id",
                    cid,
                    "--judge-id",
                    jid,
                    "--judge-model",
                    jmodel,
                    "--D1",
                    str(d1),
                    "--D2",
                    str(d2),
                    "--D3",
                    str(d3),
                    "--surpasses-level5",
                    "yes",
                    "--grandmaster-tier",
                    "no",
                    "--evidence",
                    "[P01] [B02]",
                    "--note",
                    "独立审阅主控档案与源码证据后的客观打分记录",
                    "--review-log",
                    str(rlog),
                ]
                if reject_dup:
                    cmd.append("--reject-duplicate")
                return subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)

            # 首次提交 case-01（judge-gemini-4-argon）
            r1 = _submit("judge-gemini-4-argon", "gemini-4-argon", "case-01", 7.0, 8.0, 7.0, reject_dup=True)
            self.assertEqual(r1.returncode, 0, r1.stderr)

            # 换写法重复提交 case-01（Gemini_4_Argon + 日期戳）必须被防重拦截（返回码 2）
            r_dup1 = _submit("Gemini_4_Argon-20261129", "gemini-4-argon", "case-01", 8.0, 8.0, 8.0, reject_dup=True)
            self.assertEqual(r_dup1.returncode, 2)

            # 彻底换马甲 judge_id 但保持非人工模型 gemini-4-argon，必须同样被防换名拦截（返回码 2）
            r_dup2 = _submit("reviewer-alias-x", "gemini4-argon", "case-01", 8.0, 8.0, 8.0, reject_dup=True)
            self.assertEqual(r_dup2.returncode, 2)

            # 缺案查询：用不同写法或换马甲+同非人工模型查询，均应识别 case-01 已交、仅缺 case-02
            chk1 = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src" / "scoring" / "judge_submit.py"),
                    "--pack-dir",
                    str(pdir),
                    "--judge-id",
                    "geminiargon4",
                    "--check-missing",
                    "--review-log",
                    str(rlog),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=True,
            )
            st1 = json.loads(chk1.stdout)
            self.assertEqual(st1["submitted_cases"], ["case-01"])
            self.assertEqual(st1["missing_cases"], ["case-02"])

            chk2 = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src" / "scoring" / "judge_submit.py"),
                    "--pack-dir",
                    str(pdir),
                    "--judge-id",
                    "alias-new-name",
                    "--judge-model",
                    "Gemini_4_Argon",
                    "--check-missing",
                    "--review-log",
                    str(rlog),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=True,
            )
            st2 = json.loads(chk2.stdout)
            self.assertEqual(st2["submitted_cases"], ["case-01"])
            self.assertEqual(st2["missing_cases"], ["case-02"])

            # 不同模型（carbon）与不同版本（glm-5.3 vs glm-3.5）可正常独立提交、不被误拦
            self.assertEqual(
                _submit("judge-gemini-4-carbon", "gemini-4-carbon", "case-01", 6.0, 7.0, 6.0, reject_dup=True).returncode,
                0,
            )
            self.assertEqual(
                _submit("glm-5.3", "glm-5.3", "case-01", 7.0, 7.0, 7.0, reject_dup=True).returncode,
                0,
            )
            self.assertEqual(
                _submit("glm-3.5", "glm-3.5", "case-01", 6.0, 6.0, 6.0, reject_dup=True).returncode,
                0,
            )

            # 两位不同人工评委共用 judge_model='human' 不得被误判为同一评委
            self.assertEqual(
                _submit("human-alice", "human", "case-01", 8.0, 8.0, 8.0, reject_dup=True).returncode,
                0,
            )
            self.assertEqual(
                _submit("human-bob", "human", "case-01", 7.0, 7.0, 8.0, reject_dup=True).returncode,
                0,
            )
            chk_human = review_log.missing_cases_for_judge(
                rlog, "ff00ee11dd22", ["case-01", "case-02"], "human-carol", judge_model="human"
            )
            self.assertEqual(chk_human["submitted_cases"], [])
            self.assertEqual(chk_human["missing_cases"], ["case-01", "case-02"])

            # 同一评委换写法覆盖重评（不带 --reject-duplicate）后，汇总去重必须只计最新一条、不重复计分
            r_override = _submit("geminiargon4", "Gemini_4_Argon", "case-01", 8.0, 8.0, 8.0, reject_dup=False)
            self.assertEqual(r_override.returncode, 0, r_override.stderr)
            r_override_alias = _submit("alias-argon", "gemini-4-argon-20261129", "case-01", 9.0, 8.0, 7.0, reject_dup=False)
            self.assertEqual(r_override_alias.returncode, 0, r_override_alias.stderr)

            merged = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "review_merge.py"), "--log", str(rlog)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=True,
            )
            mdata = json.loads(merged.stdout)
            self.assertEqual(mdata["superseded_duplicates"], 2)
            # 6 位独立评委：argon(合并3条为1)、carbon、glm-5.3、glm-3.5、human-alice、human-bob
            self.assertEqual(mdata["cases"][0]["judge_count"], 6)
            argon_entries = [
                j for j in mdata["cases"][0]["judges"]
                if review_log.canonical_judge_key(j["judge_model"]) == "geminiargon#4"
            ]
            self.assertEqual(len(argon_entries), 1)
            self.assertEqual(argon_entries[0]["D1"], 9.0)

        # 确认未影响客观分缓存指纹（review_log / judge_submit 不在 SCORING_FILES 中）
        self.assertNotIn("src/scoring/review_log.py", objective_cache.SCORING_FILES)
        self.assertNotIn("src/scoring/judge_submit.py", objective_cache.SCORING_FILES)

    def test_timing_and_isolation_audits(self):
        with tempfile.TemporaryDirectory(prefix="sm_audit_") as tmp:
            base = Path(tmp)
            runs = base / "runs"
            for name, s_iso, e_iso in [
                ("demo-model-s1", "2026-11-22T10:00:00+08:00", "2026-11-22T10:10:00+08:00"),
                ("demo-model-s2", "2026-11-22T10:05:00+08:00", "2026-11-22T10:15:00+08:00"),
            ]:
                rd = runs / name
                rd.mkdir(parents=True)
                (rd / "protocol.json").write_text(
                    json.dumps({"timing": {"t0_iso": s_iso, "process_iso": s_iso, "end_iso": e_iso}}),
                    encoding="utf-8",
                )
            rep = build_report(collect(runs))
            self.assertFalse(rep["ok"])
            self.assertEqual(rep["overlapRuns"], 2)

            # 测试 draft/ 未清空被 isolation_audit 捕获
            draft = base / "draft"
            draft.mkdir()
            (draft / "leftover.md").write_text("temp", encoding="utf-8")
            iso = audit_isolation(
                runs_dir=base / "empty_runs",
                blind_dir=base / "blind",
                blind_maps_dir=base / "maps",
                draft_dir=draft,
            )
            self.assertFalse(iso["ok"])
            self.assertTrue(any("draft/" in x for x in iso["issues"]))


if __name__ == "__main__":
    unittest.main()
