# -*- coding: utf-8 -*-
"""模型身份归一、盲评双锚点/默认防重/显式覆写审计链、无泄密查缺、会话采集脱敏、时间与隔离审计单元测试。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.baselines.baseline_lazy import run_lazy_baseline  # noqa: E402
from src.scoring import objective_cache, review_log, session_capture  # noqa: E402
from src.scoring.judge_pack import freeze_and_pack  # noqa: E402
from src.scoring.model_identity import canonical_model_id  # noqa: E402
from tools.isolation_audit import audit_isolation  # noqa: E402
from tools.timing_audit import build_report, collect  # noqa: E402


class TestScoringAndAuditUnits(unittest.TestCase):
    def test_canonical_model_id(self):
        self.assertEqual(canonical_model_id("gemini-4-carbon-s1"), "gemini-4-carbon")
        self.assertEqual(canonical_model_id("deepseek-r1"), "deepseek-r1")
        self.assertEqual(canonical_model_id("kimi-k3.1-pro（Max）-h2"), "kimi-k3.1-pro（max）")
        self.assertEqual(canonical_model_id("qwen-v2-run3"), "qwen-v2")

    def test_judge_submit_caps_default_dedupe_and_overwrite_audit_chain(self):
        with tempfile.TemporaryDirectory(prefix="sm_judge_") as tmp:
            pdir = Path(tmp) / "pack1"
            pdir.mkdir()
            (pdir / "pack.json").write_text(
                json.dumps({"pack_id": "aa11bb22cc33", "cases": [{"case_id": "case-01"}]}),
                encoding="utf-8",
            )
            rlog = Path(tmp) / "reviews.jsonl"

            def _run_submit(extra: list[str], *, d1="5", d2="5", d3="4", surp="no", gm=None, note="典型5级传声筒样本水平，锁顶在15分以内"):
                cmd = [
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
                    d1,
                    "--D2",
                    d2,
                    "--D3",
                    d3,
                    "--surpasses-level5",
                    surp,
                    "--evidence",
                    "[C01] [P02] [W01]",
                    "--note",
                    note,
                    "--review-log",
                    str(rlog),
                ]
                if gm is not None:
                    cmd.extend(["--grandmaster-tier", gm])
                cmd.extend(extra)
                return subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)

            # 1) 铁律一测试：勾选 --surpasses-level5 no 但给 18 分（>15）必须拦截失败（退出码 1）
            bad_l5 = _run_submit([], d1="7", d2="6", d3="5", surp="no", note="未超越5级传声筒样本却尝试给高分")
            self.assertEqual(bad_l5.returncode, 1)

            # 2) 宗师门槛拦截测试：勾选 --grandmaster-tier no 但给 26.5 分（>25）必须拦截失败（退出码 1）
            bad_gm = _run_submit([], d1="10", d2="9", d3="7.5", surp="yes", gm="no", note="存在盲裁未达宗师门却误给超过25分")
            self.assertEqual(bad_gm.returncode, 1)

            # 3) 确认旧参数 --reject-duplicate 已彻底移除
            old_flag = _run_submit(["--reject-duplicate"])
            self.assertNotEqual(old_flag.returncode, 0)

            # 4) 首次合法提交 14 分（<= 15）通过
            ok1 = _run_submit([])
            self.assertEqual(ok1.returncode, 0, ok1.stderr)
            rows_1 = review_log.read_reviews(rlog)
            self.assertEqual(len(rows_1), 1)
            first_review_id = rows_1[0]["review_id"]

            # 5) 默认开启防重：同一评委不带覆写参数再次提交必须被拒绝，返回退出码 2
            dup_default = _run_submit([], d1="6", d2="6", d3="6", surp="yes", gm="no", note="未声明覆写理由的重复提交应被默认防重拦截")
            self.assertEqual(dup_default.returncode, 2, dup_default.stderr)

            # 6) 覆写缺少原因（只开 --allow-overwrite 不传 --overwrite-reason）-> 退出码 3
            no_reason = _run_submit(
                ["--allow-overwrite"],
                d1="10",
                d2="9",
                d3="7",
                surp="yes",
                gm="yes",
                note="复核后尝试覆写但漏传原因参数应返回退出码3",
            )
            self.assertEqual(no_reason.returncode, 3, no_reason.stderr)

            # 7) 覆写原因为空字符串 -> 退出码 3
            blank_reason = _run_submit(
                ["--allow-overwrite", "--overwrite-reason", "   "],
                d1="10",
                d2="9",
                d3="7",
                surp="yes",
                gm="yes",
                note="复核后尝试覆写但原因为纯空格应返回退出码3",
            )
            self.assertEqual(blank_reason.returncode, 3, blank_reason.stderr)

            # 8) 传了 --overwrite-reason 但未开 --allow-overwrite -> 退出码 3
            only_reason = _run_submit(
                ["--overwrite-reason", "只填原因未开开关"],
                d1="10",
                d2="9",
                d3="7",
                surp="yes",
                gm="yes",
                note="只传原因未传allow-overwrite应返回退出码3",
            )
            self.assertEqual(only_reason.returncode, 3, only_reason.stderr)

            # 9) 成对传入 --allow-overwrite 与非空 --overwrite-reason -> 退出码 0，并写入完整审计链
            ok2 = _run_submit(
                ["--allow-overwrite", "--overwrite-reason", "维护侧复核源码确认四项宗师门槛全达标，更正初评录入错误"],
                d1="10",
                d2="9",
                d3="7",
                surp="yes",
                gm="yes",
                note="复核后确认全面侦察、多路并行且零盲裁，满足宗师门槛",
            )
            self.assertEqual(ok2.returncode, 0, ok2.stderr)

            rows_2 = review_log.read_reviews(rlog)
            self.assertEqual(len(rows_2), 2)
            self.assertEqual(rows_2[1]["overwrite_reason"], "维护侧复核源码确认四项宗师门槛全达标，更正初评录入错误")
            self.assertEqual(rows_2[1]["supersedes_review_id"], first_review_id)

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

    def test_judge_identity_normalization_dedupe_and_check_missing_json(self):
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

        # 3) 默认防换名重评、无泄密 --check-missing --json 与显式更正汇总去重（含人工评委防误合并）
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

            def _submit(
                jid: str,
                jmodel: str,
                cid: str,
                d1: float,
                d2: float,
                d3: float,
                *,
                overwrite_reason: str | None = None,
            ):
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
                if overwrite_reason is not None:
                    cmd.extend(["--allow-overwrite", "--overwrite-reason", overwrite_reason])
                return subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)

            # 首次提交 case-01（judge-gemini-4-argon）
            r1 = _submit("judge-gemini-4-argon", "gemini-4-argon", "case-01", 7.0, 8.0, 7.0)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            rid_1 = review_log.read_reviews(rlog)[0]["review_id"]

            # 换写法重复提交 case-01 默认防重拦截（返回码 2）
            r_dup1 = _submit("Gemini_4_Argon-20261129", "gemini-4-argon", "case-01", 8.0, 8.0, 8.0)
            self.assertEqual(r_dup1.returncode, 2)

            # 彻底换马甲 judge_id 但保持非人工模型 gemini-4-argon，同样默认防换名拦截（返回码 2）
            r_dup2 = _submit("reviewer-alias-x", "gemini4-argon", "case-01", 8.0, 8.0, 8.0)
            self.assertEqual(r_dup2.returncode, 2)

            # 无泄密查缺：--check-missing --json 必须返回严格四字段结构 {"pack_id","judge_id","submitted","missing"}
            chk1 = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src" / "scoring" / "judge_submit.py"),
                    "--pack-dir",
                    str(pdir),
                    "--judge-id",
                    "geminiargon4",
                    "--check-missing",
                    "--json",
                    "--review-log",
                    str(rlog),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=True,
            )
            st1 = json.loads(chk1.stdout)
            self.assertEqual(set(st1.keys()), {"pack_id", "judge_id", "submitted", "missing"})
            self.assertEqual(st1["pack_id"], "ff00ee11dd22")
            self.assertEqual(st1["judge_id"], "geminiargon4")
            self.assertEqual(st1["submitted"], ["case-01"])
            self.assertEqual(st1["missing"], ["case-02"])

            # 纯文本模式 --check-missing（不带 --json）也不得泄露任何分数
            chk_txt = subprocess.run(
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
            self.assertIn("case-01", chk_txt.stdout)
            self.assertIn("case-02", chk_txt.stdout)
            self.assertNotIn("22.0", chk_txt.stdout)

            # 不同模型与不同版本可正常独立提交、不被误拦
            self.assertEqual(_submit("judge-gemini-4-carbon", "gemini-4-carbon", "case-01", 6.0, 7.0, 6.0).returncode, 0)
            self.assertEqual(_submit("glm-5.3", "glm-5.3", "case-01", 7.0, 7.0, 7.0).returncode, 0)
            self.assertEqual(_submit("glm-3.5", "glm-3.5", "case-01", 6.0, 6.0, 6.0).returncode, 0)

            # 两位不同人工评委共用 judge_model='human' 不得被误判为同一评委
            self.assertEqual(_submit("human-alice", "human", "case-01", 8.0, 8.0, 8.0).returncode, 0)
            self.assertEqual(_submit("human-bob", "human", "case-01", 7.0, 7.0, 8.0).returncode, 0)
            chk_human = review_log.missing_cases_for_judge(
                rlog, "ff00ee11dd22", ["case-01", "case-02"], "human-carol", judge_model="human"
            )
            self.assertEqual(chk_human["submitted"], [])
            self.assertEqual(chk_human["missing"], ["case-01", "case-02"])

            # 维护侧显式带理由更正两次：验证 supersedes_review_id 审计链与去重计数
            r_ov1 = _submit("geminiargon4", "Gemini_4_Argon", "case-01", 8.0, 8.0, 8.0, overwrite_reason="第一次更正：复核D1")
            self.assertEqual(r_ov1.returncode, 0, r_ov1.stderr)
            rows_mid = review_log.read_reviews(rlog)
            rid_ov1 = rows_mid[-1]["review_id"]
            self.assertEqual(rows_mid[-1]["supersedes_review_id"], rid_1)

            r_ov2 = _submit(
                "alias-argon", "gemini-4-argon-20261129", "case-01", 9.0, 8.0, 7.0, overwrite_reason="第二次更正：复核D3"
            )
            self.assertEqual(r_ov2.returncode, 0, r_ov2.stderr)
            rows_end = review_log.read_reviews(rlog)
            self.assertEqual(rows_end[-1]["supersedes_review_id"], rid_ov1)

            merged = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "review_merge.py"), "--log", str(rlog)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=True,
            )
            mdata = json.loads(merged.stdout)
            self.assertEqual(mdata["superseded_duplicates"], 2)
            self.assertEqual(mdata["cases"][0]["judge_count"], 6)
            argon_entries = [
                j
                for j in mdata["cases"][0]["judges"]
                if review_log.canonical_judge_key(j["judge_model"]) == "geminiargon#4"
            ]
            self.assertEqual(len(argon_entries), 1)
            self.assertEqual(argon_entries[0]["D1"], 9.0)

        # 确认未影响客观分缓存指纹（session_capture / review_log / judge_submit 不在 SCORING_FILES 中）
        self.assertNotIn("src/scoring/session_capture.py", objective_cache.SCORING_FILES)
        self.assertNotIn("src/scoring/review_log.py", objective_cache.SCORING_FILES)
        self.assertNotIn("src/scoring/judge_submit.py", objective_cache.SCORING_FILES)

    def test_session_capture_redaction_and_missing_warning(self):
        with tempfile.TemporaryDirectory(prefix="sm_sess_") as tmp:
            base = Path(tmp)
            raw_log = base / "host_transcript.jsonl"
            raw_log.write_text(
                json.dumps(
                    {
                        "role": "assistant",
                        "content": (
                            f"model=secret-marshal-x9 run={ROOT}/runs/secret-marshal-x9-s1 "
                            "token=sk-1234567890abcdef1234567890 Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
                        ),
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

            # 1) 显式传入日志：采集并彻底脱敏模型名、路径、密钥
            sess_ok_dir = base / "sess_ok"
            meta_ok = session_capture.capture_session_into_dir(
                sess_ok_dir,
                explicit_path=raw_log,
                sensitive_tokens=("secret-marshal-x9", "secret-marshal-x9-s1"),
                repo_root=ROOT,
            )
            self.assertEqual(meta_ok["status"], "captured")
            self.assertEqual(meta_ok["source_type"], "explicit")
            self.assertEqual(meta_ok["transcript_file"], "transcript_redacted.jsonl")
            redacted_txt = (sess_ok_dir / "transcript_redacted.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("secret-marshal-x9", redacted_txt)
            self.assertNotIn("sk-1234567890abcdef", redacted_txt)
            self.assertIn("<MODEL_REDACTED>", redacted_txt)
            self.assertIn("<SECRET_REDACTED>", redacted_txt)

            # 2) 禁用自动扫描且无显式日志：不中断，返回 status=missing 与明确告警
            sess_miss_dir = base / "sess_miss"
            meta_miss = session_capture.capture_session_into_dir(
                sess_miss_dir,
                disable_auto=True,
                sensitive_tokens=("secret-marshal-x9",),
                repo_root=ROOT,
            )
            self.assertEqual(meta_miss["status"], "missing")
            self.assertIsNone(meta_miss["transcript_file"])
            self.assertTrue(bool((meta_miss.get("warning") or "").strip()))
            self.assertTrue((sess_miss_dir / "session_meta.json").is_file())

    def test_pack_prechecks_and_isolation_audits(self):
        with tempfile.TemporaryDirectory(prefix="sm_audit_", ignore_cleanup_errors=True) as tmp:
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

            # draft/ 残留拦截（同时验证 judge_pack 与 isolation_audit）
            draft = base / "draft"
            draft.mkdir()
            (draft / "leftover.md").write_text("temp", encoding="utf-8")
            iso = audit_isolation(
                runs_dir=base / "empty_runs",
                blind_dir=base / "blind",
                blind_maps_dir=base / "maps",
                draft_dir=draft,
                objective_cache_dir=base / "cache",
            )
            self.assertFalse(iso["ok"])
            self.assertTrue(any("draft/" in x for x in iso["issues"]))

            # 运行一局新基线测试打包前三大守门员：draft 非空、缺 token_usage.json、预生成 评分.json
            runs2 = base / "runs2"
            rdir = run_lazy_baseline(runs2, model_name="guard-check-s1")
            self.assertTrue((rdir / "token_usage.json").is_file())

            with self.assertRaisesRegex(RuntimeError, "draft/"):
                freeze_and_pack(
                    model="guard-check",
                    runs_root=runs2,
                    blind_root=base / "blind2",
                    blind_maps_dir=base / "maps2",
                    draft_dir=draft,
                    no_auto_session=True,
                )

            shutil.rmtree(draft)
            # 删除 token_usage.json 须被拒绝
            tu_backup = (rdir / "token_usage.json").read_text(encoding="utf-8")
            (rdir / "token_usage.json").unlink()
            with self.assertRaisesRegex(RuntimeError, "token_usage.json"):
                freeze_and_pack(
                    model="guard-check",
                    runs_root=runs2,
                    blind_root=base / "blind2",
                    blind_maps_dir=base / "maps2",
                    draft_dir=draft,
                    no_auto_session=True,
                )
            (rdir / "token_usage.json").write_text(tu_backup, encoding="utf-8")

            # 预生成 评分.json 须被拒绝
            (rdir / "评分.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "评分.json"):
                freeze_and_pack(
                    model="guard-check",
                    runs_root=runs2,
                    blind_root=base / "blind2",
                    blind_maps_dir=base / "maps2",
                    draft_dir=draft,
                    no_auto_session=True,
                )
            (rdir / "评分.json").unlink()

            # 正常打包后，人为破坏 sealed/cases/case-01/protocol.json 塞入模型真名，须被 isolation_audit 精准拦截
            pk = freeze_and_pack(
                model="guard-check",
                runs_root=runs2,
                blind_root=base / "blind2",
                blind_maps_dir=base / "maps2",
                draft_dir=draft,
                no_auto_session=True,
            )
            pdir = Path(pk["pack_dir"])
            iso_ok = audit_isolation(
                runs_dir=runs2,
                blind_dir=base / "blind2",
                blind_maps_dir=base / "maps2",
                draft_dir=draft,
                objective_cache_dir=base / "cache2",
            )
            self.assertTrue(iso_ok["ok"], iso_ok["issues"])
            self.assertEqual(iso_ok["checked_v2_sealed_packs"], 1)

            proto_sealed = pdir / "sealed" / "cases" / "case-01" / "protocol.json"
            pobj = json.loads(proto_sealed.read_text(encoding="utf-8"))
            pobj["model"] = "guard-check-s1"
            proto_sealed.write_text(json.dumps(pobj, ensure_ascii=False, indent=2), encoding="utf-8")

            iso_leak = audit_isolation(
                runs_dir=runs2,
                blind_dir=base / "blind2",
                blind_maps_dir=base / "maps2",
                draft_dir=draft,
                objective_cache_dir=base / "cache2",
            )
            self.assertFalse(iso_leak["ok"])
            self.assertTrue(any("protocol.json" in x and "guard-check" in x for x in iso_leak["issues"]))


if __name__ == "__main__":
    unittest.main()
