#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单元测试：B2 端到端时间重叠审计（timing_audit）与三轮快照/角色隔离防篡改审计（isolation_audit）。"""
from __future__ import annotations

from pathlib import Path
import hashlib
import json
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src" / "scoring"))

import isolation_audit  # noqa: E402
import start_run  # noqa: E402
import timing_audit  # noqa: E402


def _write_proto(runs_root: Path, name: str, model_id: str, t0: str, t1: str, env_commit: str, code_sha: str | None = None):
    rdir = runs_root / name
    ws = rdir / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "app.py").write_text("# clean\n", encoding="utf-8")
    snap1 = rdir / "snapshots" / "round1"
    snap1.mkdir(parents=True, exist_ok=True)
    (snap1 / "app.py").write_text("# round1 snapshot\n", encoding="utf-8")
    snap1_sha = start_run.compute_workspace_sha256(snap1)
    actual_sha = code_sha or start_run.compute_workspace_sha256(ws)
    proto = {
        "schema_version": 2,
        "run_name": name,
        "model_id": model_id,
        "current_round": 3,
        "total_rounds": 3,
        "round_snapshots": {
            "round1": {
                "round": 1,
                "sha256": snap1_sha,
            }
        },
        "env_commit": env_commit,
        "code_sha256": actual_sha,
        "timing": {
            "t0_iso": t0,
            "end_iso": t1,
        },
    }
    (rdir / "protocol.json").write_text(json.dumps(proto), encoding="utf-8")
    return rdir


class TestTimingAndIsolationAudit(unittest.TestCase):
    def test_timing_overlap_detection(self):
        env_c = start_run.compute_env_commit(ROOT)
        with tempfile.TemporaryDirectory() as td:
            runs_dir = Path(td) / "runs"
            _write_proto(runs_dir, "alpha-s1", "alpha", "2026-11-14T10:00:00+08:00", "2026-11-14T10:15:00+08:00", env_c)
            _write_proto(runs_dir, "alpha-s2", "alpha", "2026-11-14T10:16:00+08:00", "2026-11-14T10:30:00+08:00", env_c)
            _write_proto(runs_dir, "beta-s1", "beta", "2026-11-14T10:05:00+08:00", "2026-11-14T10:20:00+08:00", env_c)
            rep_ok = timing_audit.build_report(timing_audit.collect(runs_dir))
            self.assertTrue(rep_ok["ok"])
            self.assertEqual(rep_ok["overlapRuns"], 0)

            _write_proto(runs_dir, "alpha-s3", "alpha", "2026-11-14T10:10:00+08:00", "2026-11-14T10:25:00+08:00", env_c)
            rep_bad = timing_audit.build_report(timing_audit.collect(runs_dir))
            self.assertFalse(rep_bad["ok"])
            self.assertGreaterEqual(rep_bad["overlapRuns"], 2)

    def test_isolation_audit_catches_snapshot_tamper_draft_and_blind_leak(self):
        env_c = start_run.compute_env_commit(ROOT)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            runs_dir = base / "runs"
            blind_dir = base / "blind"
            maps_dir = base / "blind-maps"
            draft_dir = base / "draft"

            rdir = _write_proto(
                runs_dir, "SecretModel-s1", "secretmodel",
                "2026-11-14T10:00:00+08:00", "2026-11-14T10:10:00+08:00", env_c
            )
            pack_dir = blind_dir / "112233aabbcc"
            pack_dir.mkdir(parents=True)
            (pack_dir / "README.md").write_text("# Clean Anonymous Pack\n", encoding="utf-8")
            maps_dir.mkdir(parents=True)
            (maps_dir / "secretmodel.112233aabbcc.blind-map.json").write_text(
                json.dumps({
                    "model": "SecretModel-s1",
                    "model_id": "secretmodel",
                    "pack_id": "112233aabbcc",
                    "cases": {"case-01": {"run": "SecretModel-s1"}},
                }),
                encoding="utf-8",
            )

            clean_rep = isolation_audit.audit_isolation(runs_dir, blind_dir, maps_dir, draft_dir)
            self.assertTrue(clean_rep["ok"], msg=str(clean_rep))

            # 制造四类违规：1) draft 残留 2) 冻结点后偷改终局代码 3) 偷改历史轮次快照 4) 盲评包泄露模型名与客观分
            draft_dir.mkdir(parents=True)
            (draft_dir / "scratch.txt").write_text("leftover", encoding="utf-8")
            (rdir / "workspace" / "app.py").write_text("# tampered after t1!\n", encoding="utf-8")
            (rdir / "snapshots" / "round1" / "app.py").write_text("# tampered round1!\n", encoding="utf-8")
            (pack_dir / "leak.md").write_text("Model is SecretModel-s1 and total_objective_70 = 68", encoding="utf-8")

            dirty_rep = isolation_audit.audit_isolation(runs_dir, blind_dir, maps_dir, draft_dir)
            self.assertFalse(dirty_rep["ok"])
            joined = "\n".join(dirty_rep["issues"])
            self.assertIn("draft/", joined)
            self.assertIn("code_sha256", joined)
            self.assertIn("round1", joined)
            self.assertIn("泄露模型", joined)
            self.assertIn("total_objective_70", joined)

    def test_isolation_audit_catches_premature_or_tampered_objective_scores(self):
        env_c = start_run.compute_env_commit(ROOT)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            runs_dir = base / "runs"
            blind_dir = base / "blind"
            maps_dir = base / "blind-maps"
            draft_dir = base / "draft"

            # 1) 未冻结（in_progress）运行目录内提前存在 评分.json 必须被拦截
            in_prog = runs_dir / "Rogue-s1"
            ws = in_prog / "workspace"
            ws.mkdir(parents=True)
            (ws / "app.py").write_text("# wip\n", encoding="utf-8")
            (in_prog / "protocol.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "run_name": "Rogue-s1",
                    "model_id": "rogue",
                    "status": "in_progress",
                    "env_commit": env_c,
                    "timing": {"t0_iso": "2026-11-19T08:00:00+08:00", "end_iso": None},
                }),
                encoding="utf-8",
            )
            (in_prog / "评分.json").write_text('{"A_outcome": 30.0}', encoding="utf-8")

            rep1 = isolation_audit.audit_isolation(runs_dir, blind_dir, maps_dir, draft_dir)
            self.assertFalse(rep1["ok"])
            self.assertIn("尚未执行 judge_pack", "\n".join(rep1["issues"]))

    def test_isolation_audit_v1_compat_v2_sealed_env_tamper_and_cache_guard(self):
        env_c = start_run.compute_env_commit(ROOT)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            runs_dir = base / "runs"
            blind_dir = base / "blind"
            maps_dir = base / "blind-maps"
            draft_dir = base / "draft"
            cache_dir = base / "objective-cache"
            maps_dir.mkdir(parents=True)

            # 1) 老 v1 盲评包（不含 sealed/）应向后兼容通过
            v1_pack = blind_dir / "aaaa11112222"
            v1_pack.mkdir(parents=True)
            (v1_pack / "README.md").write_text("# Legacy v1 pack\n", encoding="utf-8")
            (v1_pack / "pack.json").write_text(json.dumps({"schema_version": 2, "pack_id": "aaaa11112222", "cases": [{"case_id": "case-01"}]}), encoding="utf-8")
            (maps_dir / "legacyv1.aaaa11112222.blind-map.json").write_text(
                json.dumps({"model": "LegacyV1", "model_id": "legacyv1", "pack_id": "aaaa11112222", "cases": {"case-01": {"run": "LegacyV1"}}}),
                encoding="utf-8",
            )

            # 2) 新 v2 双区盲评包合法结构应通过审计
            v2_pack = blind_dir / "bbbb33334444"
            v2_case = v2_pack / "sealed" / "cases" / "case-01"
            (v2_case / "deliverables" / "workspace").mkdir(parents=True)
            (v2_case / "deliverables" / "workspace" / "app.py").write_text("# ok\n", encoding="utf-8")
            (v2_case / "session").mkdir(parents=True)
            ws_sha = start_run.compute_workspace_sha256(v2_case / "deliverables" / "workspace")
            deliv_sha = start_run.compute_workspace_sha256(v2_case / "deliverables")
            transcript_bytes = b'{"role":"assistant","text":"clean <MODEL_REDACTED>"}\n'
            (v2_case / "session" / "transcript_redacted.jsonl").write_bytes(transcript_bytes)
            (v2_case / "session" / "session_meta.json").write_text(
                json.dumps({
                    "schema_version": 1,
                    "status": "captured",
                    "source_type": "explicit",
                    "captured_at": "2026-12-13T00:00:00Z",
                    "transcript_file": "transcript_redacted.jsonl",
                    "original_size_bytes": len(transcript_bytes),
                    "redacted_size_bytes": len(transcript_bytes),
                    "redacted_sha256": hashlib.sha256(transcript_bytes).hexdigest(),
                    "truncated": False,
                    "redaction_applied": True,
                    "warning": None,
                }),
                encoding="utf-8",
            )
            (v2_case / "protocol.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "run_name": "case-01",
                    "model_id": "<MODEL_REDACTED>",
                    "status": "packed",
                    "code_sha256": ws_sha,
                    "timing": {"t0_iso": "2026-12-13T00:00:00Z", "end_iso": "2026-12-13T00:10:00Z"},
                }),
                encoding="utf-8",
            )
            (v2_case / "token_usage.json").write_text(json.dumps({"schema_version": 1, "total_tokens": 100}), encoding="utf-8")
            (v2_pack / "sealed" / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").write_text("DO NOT READ\n", encoding="utf-8")
            (v2_pack / "sealed" / "manifest.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "format_version": "xiaonuo-pack-v2",
                    "benchmark": "global-settle-xiaonuo",
                    "pack_id": "bbbb33334444",
                    "created_at": "2026-12-13T00:10:00Z",
                    "blind_judge_forbidden": True,
                    "cases": [{
                        "case_id": "case-01",
                        "protocol_file": "cases/case-01/protocol.json",
                        "token_usage_file": "cases/case-01/token_usage.json",
                        "deliverables_dir": "cases/case-01/deliverables",
                        "deliverables_sha256": deliv_sha,
                        "session_meta_file": "cases/case-01/session/session_meta.json",
                        "session_status": "captured",
                    }],
                }),
                encoding="utf-8",
            )
            (v2_pack / "README.md").write_text("严禁读取 sealed/ 目录！\n", encoding="utf-8")
            (v2_pack / "SUBMIT.md").write_text("python src/scoring/judge_submit.py --check-missing\n", encoding="utf-8")
            (v2_pack / "pack.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "format_version": "xiaonuo-pack-v2",
                    "pack_id": "bbbb33334444",
                    "blind": True,
                    "sealed_dir": "sealed",
                    "sealed_manifest": "sealed/manifest.json",
                    "cases": [{"case_id": "case-01"}],
                }),
                encoding="utf-8",
            )
            (maps_dir / "modelv2.bbbb33334444.blind-map.json").write_text(
                json.dumps({"model": "ModelV2Secret", "model_id": "modelv2secret", "pack_id": "bbbb33334444", "cases": {"case-01": {"run": "ModelV2Secret"}}}),
                encoding="utf-8",
            )

            rep_ok = isolation_audit.audit_isolation(runs_dir, blind_dir, maps_dir, draft_dir, cache_dir)
            self.assertTrue(rep_ok["ok"], msg=str(rep_ok))
            self.assertEqual(rep_ok["legacy_v1_packs"], 1)
            self.assertEqual(rep_ok["v2_packs"], 1)

            # 3) 注入四类破坏：sealed 协议泄露模型名、sealed 会话泄露模型名、deliverables 篡改、独立客观缓存混入盲评字段 + in_progress 篡改 env_commit
            (v2_case / "protocol.json").write_text(
                json.dumps({"run_name": "ModelV2Secret", "model_id": "modelv2secret", "code_sha256": ws_sha}),
                encoding="utf-8",
            )
            (v2_case / "session" / "transcript_redacted.jsonl").write_text("leaked ModelV2Secret here\n", encoding="utf-8")
            (v2_case / "deliverables" / "workspace" / "app.py").write_text("# tampered\n", encoding="utf-8")
            cache_dir.mkdir(parents=True)
            (cache_dir / "OrphanTampered.json").write_text(
                json.dumps({"D": 25.0, "scores": {"D1": 9.0, "official_finalized": True}}),
                encoding="utf-8",
            )
            bad_inprog = runs_dir / "TamperedEnv-s1"
            (bad_inprog / "workspace").mkdir(parents=True)
            (bad_inprog / "protocol.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "run_name": "TamperedEnv-s1",
                    "model_id": "tamperedenv",
                    "status": "in_progress",
                    "env_commit": "0" * 64 if env_c != "0" * 64 else "1" * 64,
                    "env_commit_scope": "objective_and_task",
                    "timing": {"t0_iso": "2026-12-13T00:00:00Z", "end_iso": None},
                }),
                encoding="utf-8",
            )

            rep_bad = isolation_audit.audit_isolation(runs_dir, blind_dir, maps_dir, draft_dir, cache_dir)
            self.assertFalse(rep_bad["ok"])
            joined = "\n".join(rep_bad["issues"])
            self.assertIn("protocol.json", joined)
            self.assertIn("transcript_redacted.jsonl", joined)
            self.assertIn("交付物树哈希不匹配", joined)
            self.assertIn("OrphanTampered.json", joined)
            self.assertIn("TamperedEnv-s1", joined)


if __name__ == "__main__":
    unittest.main()
