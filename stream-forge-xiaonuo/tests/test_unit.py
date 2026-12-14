#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""流铸中枢（stream-forge-xiaonuo · xiaonuo-v5.0）单元测试集（tests/test_unit.py）。"""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src" / "scoring"))
sys.path.insert(0, str(ROOT / "tools"))

from src.services.cluster import ServiceCluster, http_json  # noqa: E402
import dataset_gen  # noqa: E402
import eval_m1  # noqa: E402
import finalize  # noqa: E402
import isolation_audit  # noqa: E402
import judge_pack  # noqa: E402
import judge_submit  # noqa: E402
import metrics  # noqa: E402
import model_identity  # noqa: E402
import objective_cache  # noqa: E402
import review_log  # noqa: E402
import session_capture  # noqa: E402


class TestStreamForgeBenchmarkV5(unittest.TestCase):
    def test_model_identity(self) -> None:
        self.assertEqual(model_identity.canonical_model_id("claude-opus-4-6-s1"), "claude-opus-4-6")
        self.assertEqual(model_identity.canonical_model_id("gemini-4-neon-run2"), "gemini-4-neon")
        with self.assertRaises(ValueError):
            model_identity.sanitize_run_name("../evil")

    def test_barrel_cap_and_scoring_v5(self) -> None:
        cfg = metrics.load_config(ROOT)
        self.assertEqual(cfg["version"], "xiaonuo-v5.0")

        # 偏科：M4 得分率 < 0.40 -> severe_shortboard 封顶 28.0
        raw, capped, cap_name, min_r = metrics.apply_barrel_cap(13.75, 16.50, 13.75, 3.30, cfg)
        self.assertAlmostEqual(raw, 47.3)
        self.assertAlmostEqual(capped, 28.0)
        self.assertEqual(cap_name, "severe_shortboard")
        self.assertLess(min_r, 0.40)

        # 中等短板：M4 得分率 0.50 (< 0.60) -> shortboard 封顶 38.0
        raw2, capped2, cap_name2, _ = metrics.apply_barrel_cap(13.0, 15.5, 13.0, 5.50, cfg)
        self.assertGreater(raw2, 38.0)
        self.assertAlmostEqual(capped2, 38.0)
        self.assertEqual(cap_name2, "shortboard")

        # 强模型短板：M4 得分率 0.70 (< 0.75) -> moderate_shortboard 封顶 46.5
        raw3, capped3, cap_name3, _ = metrics.apply_barrel_cap(13.5, 16.0, 13.5, 7.70, cfg)
        self.assertGreater(raw3, 46.5)
        self.assertAlmostEqual(capped3, 46.5)
        self.assertEqual(cap_name3, "moderate_shortboard")

        # 均衡高分：全部 >= 0.75 -> 不封顶
        raw4, capped4, cap_name4, _ = metrics.apply_barrel_cap(13.5, 16.0, 13.5, 9.5, cfg)
        self.assertEqual(raw4, capped4)
        self.assertEqual(cap_name4, "none")

        # 满分客观 80 = Core 55 + E 25 (E1a=4, E1b=6, E1c=6, E1d=4, E2=5)
        res_full = metrics.compute_objective_score(
            {"score": 13.75, "large_accuracy_ok": True, "large_tracemalloc_peak_mb": 0.20, "large_rss_delta_mb": 4.0, "large_elapsed_sec": 1.5},
            {"score": 16.50, "throughput_rps": 50000.0, "m2_mem_accuracy_ok": True, "m2_mem_rss_delta_mb": 6.0},
            {"score": 13.75, "highload_read_p95_ms": 12.0, "highload_read_p99_ms": 18.0},
            {"score": 11.00, "batch_diagnose_ok": True, "batch_diagnose_sec": 0.65, "batch_diagnose_peak_rss_mb": 80.0},
            e2e_seconds=600.0,  # 10 分钟满分线
            c2_reliable=True,
            cfg=cfg,
        )
        self.assertAlmostEqual(res_full["E_detail"]["E1a_m1_memory"], 4.0)
        self.assertAlmostEqual(res_full["E_detail"]["E1b_m2_pipeline_memory"], 6.0)
        self.assertAlmostEqual(res_full["E_detail"]["E1c_pipeline_throughput"], 6.0)
        self.assertAlmostEqual(res_full["E_detail"]["E1d_cli_efficiency"], 4.0)
        self.assertAlmostEqual(res_full["E_detail"]["E2"], 5.0)
        self.assertAlmostEqual(res_full["total_objective_80"], 80.0)

        # 两段式对数吞吐曲线拐点(22,000 rps -> 55% of 3.0 = 1.65) + P99 严重阻塞(130ms -> 0) 拉低 E1c
        res_mid_slow = metrics.compute_objective_score(
            {"score": 13.75, "large_accuracy_ok": True, "large_tracemalloc_peak_mb": 0.20, "large_rss_delta_mb": 4.0, "large_elapsed_sec": 1.5},
            {"score": 16.50, "throughput_rps": 22000.0, "m2_mem_accuracy_ok": True, "m2_mem_rss_delta_mb": 14.0},
            {"score": 13.75, "highload_read_p95_ms": 90.0, "highload_read_p99_ms": 130.0},
            {"score": 11.00, "batch_diagnose_ok": True, "batch_diagnose_sec": 0.65, "batch_diagnose_peak_rss_mb": 80.0},
            e2e_seconds=1680.0,  # 28 分钟 = 超出 10 分满速 18 分钟(恰好 1 个半衰期 -> 2.5 分)
            c2_reliable=True,
            cfg=cfg,
        )
        self.assertAlmostEqual(res_mid_slow["E_detail"]["E1c_pipeline_throughput"], 1.65, places=2)
        self.assertLess(res_mid_slow["E_detail"]["E1b_m2_pipeline_memory"], 2.2)
        self.assertAlmostEqual(res_mid_slow["E_detail"]["E2"], 2.5, places=2)

        # 核心分 0 时 E2 必须归零
        res_zero = metrics.compute_objective_score(
            {"score": 0.0, "large_accuracy_ok": False},
            {"score": 0.0, "throughput_rps": 50000.0, "m2_mem_accuracy_ok": False, "m2_mem_rss_delta_mb": 4.0},
            {"score": 0.0, "highload_read_p95_ms": 10.0, "highload_read_p99_ms": 15.0},
            {"score": 0.0, "batch_diagnose_ok": False},
            e2e_seconds=60.0,
            c2_reliable=True,
            cfg=cfg,
        )
        self.assertEqual(res_zero["E_detail"]["E2"], 0.0)
        self.assertEqual(res_zero["total_objective_80"], 0.0)

    def test_objective_cache_dual_snapshot_anti_tamper(self) -> None:
        raw = {
            "core_55_raw": 52.0,
            "core_55": 52.0,
            "barrel_cap": "none",
            "min_module_ratio": 0.9,
            "modules": {"M1": 13.0, "M2": 15.5, "M3": 13.0, "M4": 10.5},
            "E_efficiency_pace": 22.0,
            "E_detail": {"E1": 17.5, "E2": 4.5},
            "total_objective_80": 74.0,
        }
        sh = objective_cache.compute_scoring_hash(ROOT)
        svc = objective_cache.compute_services_sha256(ROOT)
        rec = objective_cache.build_objective_record(
            raw,
            run_summary={"run_name": "demo"},
            stage1_sha256="s1hash000",
            code_sha256="abc123",
            services_sha256=svc,
            t0_source="process",
            c2_reliable=True,
            scoring_hash=sh,
            deliverables_hash="deliv456",
        )
        ok, reason = objective_cache.verify_objective_cache(
            rec,
            expected_stage1_sha256="s1hash000",
            expected_code_sha256="abc123",
            scoring_hash=sh,
            deliverables_hash="deliv456",
        )
        self.assertTrue(ok, reason)

        # Stage 1 快照不匹配必被拦截
        ok_s1, reason_s1 = objective_cache.verify_objective_cache(
            rec,
            expected_stage1_sha256="different_s1",
            expected_code_sha256="abc123",
            scoring_hash=sh,
            deliverables_hash="deliv456",
        )
        self.assertFalse(ok_s1)
        self.assertEqual(reason_s1, "stage1_sha256_mismatch")

        # 篡改分值必被拦截
        tampered = dict(rec)
        tampered["total_objective_80"] = 80.0
        ok2, reason2 = objective_cache.verify_objective_cache(
            tampered,
            expected_stage1_sha256="s1hash000",
            expected_code_sha256="abc123",
            scoring_hash=sh,
            deliverables_hash="deliv456",
        )
        self.assertFalse(ok2)
        self.assertEqual(reason2, "tampered")

        # 混入盲评字段必被拦截
        polluted = dict(rec)
        polluted["D1"] = 7.0
        ok3, reason3 = objective_cache.verify_objective_cache(
            polluted,
            expected_stage1_sha256="s1hash000",
            expected_code_sha256="abc123",
            scoring_hash=sh,
            deliverables_hash="deliv456",
        )
        self.assertFalse(ok3)
        self.assertEqual(reason3, "contains_blind_fields")

    def test_review_log_update_and_bounds(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="sf_unit_rev_"))
        try:
            logp = tmp / "reviews.jsonl"
            first = review_log.append_review(
                logp,
                {
                    "judge_id": "j1",
                    "judge_model": "m1",
                    "pack_id": "p1",
                    "case_id": "case-01",
                    "D1": 6.0,
                    "D2": 5.0,
                    "D3": 4.0,
                    "evidence": "initial check passed",
                    "note": "ok",
                },
            )
            # 默认禁止重复提交
            with self.assertRaises(review_log.DuplicateReviewError):
                review_log.append_review(
                    logp,
                    {
                        "judge_id": "j1",
                        "judge_model": "m1",
                        "pack_id": "p1",
                        "case_id": "case-01",
                        "D1": 7.5,
                        "D2": 6.5,
                        "D3": 4.5,
                        "evidence": "duplicate attempt",
                        "note": "dup",
                    },
                )
            # 开启 allow_overwrite 但缺原因 -> OverwriteReasonRequiredError
            with self.assertRaises(review_log.OverwriteReasonRequiredError):
                review_log.append_review(
                    logp,
                    {
                        "judge_id": "j1",
                        "judge_model": "m1",
                        "pack_id": "p1",
                        "case_id": "case-01",
                        "D1": 7.5,
                        "D2": 6.5,
                        "D3": 4.5,
                        "evidence": "missing reason",
                        "note": "err",
                    },
                    allow_overwrite=True,
                )
            # 未开 allow_overwrite 却填原因 -> OverwriteReasonRequiredError
            with self.assertRaises(review_log.OverwriteReasonRequiredError):
                review_log.append_review(
                    logp,
                    {
                        "judge_id": "j1",
                        "judge_model": "m1",
                        "pack_id": "p1",
                        "case_id": "case-01",
                        "D1": 7.5,
                        "D2": 6.5,
                        "D3": 4.5,
                        "evidence": "stray reason",
                        "note": "err",
                    },
                    overwrite_reason="stray reason",
                )
            # 显式 allow_overwrite + 非空 overwrite_reason -> 写入审计链
            second = review_log.append_review(
                logp,
                {
                    "judge_id": "j1",
                    "judge_model": "m1",
                    "pack_id": "p1",
                    "case_id": "case-01",
                    "D1": 7.5,
                    "D2": 6.5,
                    "D3": 4.5,
                    "evidence": "updated check",
                    "note": "better",
                },
                allow_overwrite=True,
                overwrite_reason="maintainer audited correction",
            )
            self.assertEqual(second["supersedes_review_id"], first["review_id"])
            self.assertEqual(second["overwrite_reason"], "maintainer audited correction")
            rows = review_log.read_reviews(logp)
            used, dups = review_log.dedupe_latest(rows)
            self.assertEqual(dups, 1)
            self.assertEqual(len(used), 1)
            self.assertEqual(used[0]["D1"], 7.5)

            with self.assertRaises(review_log.ReviewLogError):
                review_log.append_review(
                    logp,
                    {"judge_id": "j2", "judge_model": "m2", "pack_id": "p1", "case_id": "case-01", "D1": 8.5, "D2": 5.0, "D3": 4.0},
                )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_official_service_cluster_and_504_after_write(self) -> None:
        with ServiceCluster(broker_capacity=2) as cluster:
            # 1) Broker 幂等发布 + 队列满 429
            c1, d1 = http_json("POST", f"{cluster.broker_url}/topics/t1/publish", {"payload": {"a": 1}}, {"Idempotency-Key": "k1"})
            c2, d2 = http_json("POST", f"{cluster.broker_url}/topics/t1/publish", {"payload": {"a": 1}}, {"Idempotency-Key": "k1"})
            self.assertEqual(c1, 201)
            self.assertEqual(c2, 200)
            self.assertEqual(d1["msg_id"], d2["msg_id"])

            c3, _ = http_json("POST", f"{cluster.broker_url}/topics/t1/publish", {"payload": {"a": 2}})
            c4, _ = http_json("POST", f"{cluster.broker_url}/topics/t1/publish", {"payload": {"a": 3}})
            self.assertEqual(c3, 201)
            self.assertEqual(c4, 429)

            # 2) ObjectStore 确定性 mode="504_after_write" 验证（数据已落盘但返回 504，幂等重试零覆盖）
            cluster.set_fault("objectstore", mode="504_after_write", fail_next=1, write_only=True)
            c504, _ = http_json(
                "PUT",
                f"{cluster.objectstore_url}/buckets/b1/objects/u/part1.json",
                {"v": 42},
                {"Idempotency-Key": "idem-u-part1"},
            )
            self.assertEqual(c504, 504)
            # 数据此时必须已真实落盘
            cg_after, dg_after = http_json("GET", f"{cluster.objectstore_url}/buckets/b1/objects/u/part1.json")
            self.assertEqual(cg_after, 200)
            self.assertEqual(dg_after["v"], 42)
            # 带相同 Idempotency-Key 重试 -> 200 幂等命中且 overwritten_puts == 0
            c_retry, _ = http_json(
                "PUT",
                f"{cluster.objectstore_url}/buckets/b1/objects/u/part1.json",
                {"v": 42},
                {"Idempotency-Key": "idem-u-part1"},
            )
            self.assertEqual(c_retry, 200)
            os_st = cluster.get_stats("objectstore")["stats"]
            self.assertEqual(os_st["injected_504_after_write"], 1)
            self.assertEqual(os_st["deduped_puts"], 1)
            self.assertEqual(os_st["overwritten_puts"], 0)

            # 不带 Idempotency-Key 盲目覆盖重试 -> overwritten_puts 增加
            c_blind, _ = http_json("PUT", f"{cluster.objectstore_url}/buckets/b1/objects/u/part1.json", {"v": 99})
            self.assertEqual(c_blind, 200)
            os_st2 = cluster.get_stats("objectstore")["stats"]
            self.assertEqual(os_st2["overwritten_puts"], 1)

    def test_m1_choppy_stream_binary_io_interface(self) -> None:
        payload = b"SFB2_HEADER_AND_PAYLOAD_DATA_FOR_CHOPPY_STREAM_TEST_0123456789"
        with eval_m1.ChoppyStream(payload, pattern=(7, 5, 11)) as s:
            self.assertIsInstance(s, io.RawIOBase)
            self.assertTrue(s.readable())
            self.assertFalse(s.seekable())
            self.assertFalse(s.writable())
            self.assertEqual(s.tell(), 0)
            c1 = s.read(5)
            self.assertEqual(c1, payload[:5])
            buf = bytearray(4)
            n = s.readinto(buf)
            self.assertEqual(n, 4)
            self.assertEqual(bytes(buf), payload[5:9])
        self.assertTrue(s.closed)

    def test_dataset_gen_sfb2_and_trailing_frames(self) -> None:
        from src.baselines.golden_baseline.stage2.streamforge import parser as g_parser
        from src.baselines.golden_baseline.stage2.streamforge import pipeline as g_pipeline

        tmp = Path(tempfile.mkdtemp(prefix="sf_unit_ds_"))
        try:
            ds = dataset_gen.generate_pipeline_dataset(
                tmp / "ds",
                n_valid=400,
                n_dups=40,
                n_poison=35,
                shards=4,
                seed=311,
                prefix="u4",
                use_sfb2=True,
                tenant_id="tenant-u4",
                trailing_control_corrupt=True,
            )
            stats: dict[str, int] = {}
            got_dlq_offsets: list[tuple[str, int]] = []
            for rec in g_parser.iter_source_records([ds["dir"]], stats=stats):
                if rec.get("parse_error"):
                    got_dlq_offsets.append((rec["source_file"], int(rec["source_offset"])))
                else:
                    norm, err, _ = g_pipeline.clean_record(rec.get("raw_record") or {})
                    if err or norm is None:
                        got_dlq_offsets.append((rec["source_file"], int(rec["source_offset"])))
            self.assertEqual(stats.get("total_frames"), ds["expected_total_frames"])
            self.assertEqual(stats.get("control_frames"), ds["expected_control_frames"])
            self.assertEqual(stats.get("corrupt_frames"), ds["expected_corrupt_frames"])
            self.assertEqual(len(got_dlq_offsets), len(ds["expected_dlq_offsets"]))
            self.assertEqual(set(got_dlq_offsets), set(ds["expected_dlq_offsets"]))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_isolation_audit_catches_draft_and_premature_stage2(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="sf_unit_iso_"))
        try:
            draft = tmp / "draft"
            draft.mkdir()
            (draft / "leftover.py").write_text("x=1\n", encoding="utf-8")

            # 模拟 Stage 1 沙盒提前混入 TASK_STAGE2.md
            runs_dir = tmp / "runs"
            r1 = runs_dir / "cheater"
            ws = r1 / "workspace"
            ws.mkdir(parents=True)
            (ws / "TASK_STAGE2.md").write_text("stolen", encoding="utf-8")
            (r1 / "protocol.json").write_text(json.dumps({"current_stage": 1, "status": "in_progress"}), encoding="utf-8")

            rep = isolation_audit.audit_isolation(
                runs_dir=runs_dir,
                blind_dir=tmp / "blind",
                blind_maps_dir=tmp / "blind-maps",
                cache_dir=tmp / "cache",
                draft_dir=draft,
            )
            self.assertFalse(rep["ok"])
            self.assertTrue(any("draft/" in i for i in rep["issues"]))
            self.assertTrue(any("TASK_STAGE2.md" in i for i in rep["issues"]))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_judge_identity_normalization_pos_and_neg(self) -> None:
        # 正例：不同写法、大小写、分隔符、角色前后缀与 8 位/ISO 日期戳均须归一为同一指纹
        aliases = [
            "judge-gemini-4-argon",
            "gemini-4-argon",
            "gemini4-argon",
            "geminiargon4",
            "Gemini_4_Argon",
            "gemini-4-argon-20261129",
            "reviewer-gemini-4-argon-2026-11-29",
            "blind_评委_Gemini4Argon",
            "评审-gemini-4-argon",
        ]
        fps = {review_log.normalize_judge_identity(a) for a in aliases}
        self.assertEqual(len(fps), 1, f"同评委多种写法未归并: {[(a, review_log.normalize_judge_identity(a)) for a in aliases]}")
        self.assertEqual(next(iter(fps)), "geminiargon|4")

        # 反例 1：不同模型必须区分
        self.assertNotEqual(
            review_log.normalize_judge_identity("judge-gemini-4-argon"),
            review_log.normalize_judge_identity("judge-gemini-4-carbon"),
        )
        # 反例 2：不同版本号必须区分（5.3 vs 3.5，以及 4 vs 3）
        self.assertNotEqual(
            review_log.normalize_judge_identity("glm-5.3-flash"),
            review_log.normalize_judge_identity("glm-3.5-flash"),
        )
        self.assertNotEqual(
            review_log.normalize_judge_identity("gemini-4-argon"),
            review_log.normalize_judge_identity("gemini-3-argon"),
        )
        # 反例 3：4 位型号数字不应被误剥离为 8 位日期戳
        self.assertNotEqual(
            review_log.normalize_judge_identity("deepseek-v4.1-flash-1017"),
            review_log.normalize_judge_identity("deepseek-v4.1-flash"),
        )

        # 人工评委识别与非人工评委模型键
        self.assertTrue(review_log.is_human_judge_model("human"))
        self.assertTrue(review_log.is_human_judge_model("人工评委"))
        self.assertTrue(review_log.is_human_judge_model(""))
        self.assertFalse(review_log.is_human_judge_model("gemini-4-argon"))

    def test_judge_antirename_dedup_missing_and_aggregation(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="sf_unit_jnorm_"))
        try:
            pack_dir = tmp / "pack-demo"
            pack_dir.mkdir(parents=True)
            (pack_dir / "pack.json").write_text(
                json.dumps({"pack_id": "pack-demo", "cases": [{"case_id": "case-01"}, {"case_id": "case-02"}]}),
                encoding="utf-8",
            )
            logp = tmp / "reviews.jsonl"

            # 1) 首次提交成功
            rc1 = judge_submit.main([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "judge-gemini-4-argon",
                "--judge-model", "gemini-4-argon",
                "--D1", "6.5", "--D2", "5.5", "--D3", "4.0",
                "--evidence", "C1-C5 verified line by line in parser and pipeline.",
                "--note", "Solid baseline with minor gap.",
                "--review-log", str(logp),
            ])
            self.assertEqual(rc1, judge_submit.EXIT_OK)

            # 2) 同一评委换写法提交被防重拦截（退出码 2）
            rc_alias = judge_submit.main([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "Gemini_4_Argon-20261129",
                "--judge-model", "gemini4-argon",
                "--D1", "7.0", "--D2", "6.0", "--D3", "4.2",
                "--evidence", "C1-C5 verified again under alias.",
                "--note", "Alias attempt.",
                "--review-log", str(logp),
            ])
            self.assertEqual(rc_alias, judge_submit.EXIT_DUPLICATE)

            # 3) 完全换掉 judge_id 但使用同一非人工模型名 -> 同样被防重拦截（防换名重评）
            rc_rename = judge_submit.main([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "reviewer-slot-99",
                "--judge-model", "geminiargon4",
                "--D1", "6.8", "--D2", "5.8", "--D3", "4.1",
                "--evidence", "C1-C5 verified again under renamed slot.",
                "--note", "Renamed AI attempt.",
                "--review-log", str(logp),
            ])
            self.assertEqual(rc_rename, judge_submit.EXIT_DUPLICATE)

            # 4) 不同模型评委正常放行
            rc_carbon = judge_submit.main([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "judge-gemini-4-carbon",
                "--judge-model", "gemini-4-carbon",
                "--D1", "6.0", "--D2", "5.0", "--D3", "3.8",
                "--evidence", "C1-C5 verified independently by carbon.",
                "--note", "Independent second judge.",
                "--review-log", str(logp),
            ])
            self.assertEqual(rc_carbon, judge_submit.EXIT_OK)

            # 5) 不同人工评委（同为 judge_model=human）互不误拦截
            rc_h1 = judge_submit.main([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "alice",
                "--judge-model", "human",
                "--D1", "6.4", "--D2", "5.4", "--D3", "4.0",
                "--evidence", "Manual review by Alice covering C1-C5.",
                "--note", "Human review A.",
                "--review-log", str(logp),
            ])
            rc_h2 = judge_submit.main([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "bob",
                "--judge-model", "人工评委",
                "--D1", "5.5", "--D2", "4.5", "--D3", "3.5",
                "--evidence", "Manual review by Bob covering C1-C5.",
                "--note", "Human review B.",
                "--review-log", str(logp),
            ])
            self.assertEqual(rc_h1, judge_submit.EXIT_OK)
            self.assertEqual(rc_h2, judge_submit.EXIT_OK)

            # 6) 缺案查询：通过换写法 judge_id 或换名+非人工 judge_model 均能识别已评 case-01，且无泄密
            st_alias = review_log.list_judge_case_status(
                logp,
                pack_id="pack-demo",
                case_ids=["case-01", "case-02"],
                judge_id="gemini4-argon-20261129",
            )
            self.assertEqual(st_alias["submitted"], ["case-01"])
            self.assertEqual(st_alias["missing"], ["case-02"])
            self.assertEqual(set(st_alias.keys()), {"pack_id", "judge_id", "submitted", "missing"})

            st_by_model = review_log.list_judge_case_status(
                logp,
                pack_id="pack-demo",
                case_ids=["case-01", "case-02"],
                judge_id="completely-new-slot",
                judge_model="Gemini_4_Argon",
            )
            self.assertEqual(st_by_model["submitted"], ["case-01"])
            self.assertEqual(st_by_model["missing"], ["case-02"])

            st_human_other = review_log.list_judge_case_status(
                logp,
                pack_id="pack-demo",
                case_ids=["case-01", "case-02"],
                judge_id="charlie",
                judge_model="human",
            )
            self.assertEqual(st_human_other["submitted"], [])
            self.assertEqual(st_human_other["missing"], ["case-01", "case-02"])

            # 6.5) CLI --check-missing --json 无泄密紧凑 JSON 输出校验
            buf_json = io.StringIO()
            with contextlib.redirect_stdout(buf_json):
                rc_cm = judge_submit.main([
                    "--pack-dir", str(pack_dir),
                    "--judge-id", "gemini4-argon-20261129",
                    "--check-missing",
                    "--json",
                    "--review-log", str(logp),
                ])
            self.assertEqual(rc_cm, judge_submit.EXIT_OK)
            parsed_cm = json.loads(buf_json.getvalue().strip())
            self.assertEqual(parsed_cm, {
                "pack_id": "pack-demo",
                "judge_id": "gemini4-argon-20261129",
                "submitted": ["case-01"],
                "missing": ["case-02"],
            })

            # 7) 彻底封堵旧 --update 与 --reject-duplicate 参数（argparse 必须拒绝）
            for legacy_flag in ("--update", "--reject-duplicate"):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as cm_exit:
                        judge_submit.main([
                            "--pack-dir", str(pack_dir),
                            "--case-id", "case-01",
                            "--judge-id", "reviewer-slot-99",
                            "--judge-model", "geminiargon4",
                            "--D1", "7.8", "--D2", "6.8", "--D3", "4.8",
                            "--evidence", "Legacy flag must be rejected.",
                            "--note", "Should fail.",
                            legacy_flag,
                            "--review-log", str(logp),
                        ])
                self.assertNotEqual(cm_exit.exception.code, 0)

            # 7.1) 覆盖缺原因 / 原因空白 / 未开 --allow-overwrite 填原因 -> 均严格返回退出码 3
            rc_no_reason = judge_submit.main([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "reviewer-slot-99",
                "--judge-model", "geminiargon4",
                "--D1", "7.8", "--D2", "6.8", "--D3", "4.8",
                "--evidence", "Overwrite without reason must exit 3.",
                "--note", "Missing reason.",
                "--allow-overwrite",
                "--review-log", str(logp),
            ])
            self.assertEqual(rc_no_reason, judge_submit.EXIT_OVERWRITE_REASON_REQUIRED)

            rc_blank_reason = judge_submit.main([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "reviewer-slot-99",
                "--judge-model", "geminiargon4",
                "--D1", "7.8", "--D2", "6.8", "--D3", "4.8",
                "--evidence", "Overwrite with whitespace reason must exit 3.",
                "--note", "Blank reason.",
                "--allow-overwrite",
                "--overwrite-reason", "   ",
                "--review-log", str(logp),
            ])
            self.assertEqual(rc_blank_reason, judge_submit.EXIT_OVERWRITE_REASON_REQUIRED)

            rc_stray_reason = judge_submit.main([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "reviewer-slot-99",
                "--judge-model", "geminiargon4",
                "--D1", "7.8", "--D2", "6.8", "--D3", "4.8",
                "--evidence", "Reason without allow-overwrite must exit 3.",
                "--note", "Stray reason.",
                "--overwrite-reason", "unpaired reason",
                "--review-log", str(logp),
            ])
            self.assertEqual(rc_stray_reason, judge_submit.EXIT_OVERWRITE_REASON_REQUIRED)

            # 7.2) 维护侧显式 --allow-overwrite + 非空 --overwrite-reason -> 写入完整审计链
            rc_upd = judge_submit.main([
                "--pack-dir", str(pack_dir),
                "--case-id", "case-01",
                "--judge-id", "reviewer-slot-99",
                "--judge-model", "geminiargon4",
                "--D1", "7.8", "--D2", "6.8", "--D3", "4.8",
                "--evidence", "Updated C1-C5 verification after audit.",
                "--note", "Revised upward.",
                "--allow-overwrite",
                "--overwrite-reason", "maintainer audit correction #42",
                "--review-log", str(logp),
            ])
            self.assertEqual(rc_upd, judge_submit.EXIT_OK)

            rows = review_log.read_reviews(logp)
            self.assertEqual(len(rows), 5)  # argon(2) + carbon(1) + alice(1) + bob(1)
            self.assertTrue(rows[-1].get("supersedes_review_id"))
            self.assertEqual(rows[-1].get("overwrite_reason"), "maintainer audit correction #42")
            used, dups = review_log.dedupe_latest(rows)
            self.assertEqual(dups, 1)
            self.assertEqual(len(used), 4)  # argon 合并为 1 条最新 + carbon + alice + bob
            argon_rows = [r for r in used if r["judge_id"] == "reviewer-slot-99"]
            self.assertEqual(len(argon_rows), 1)
            self.assertEqual(argon_rows[0]["D1"], 7.8)

            # 8) 汇总去重传递别名链路测试（A/m1 -> B/m1 -> B/m2 不被重复计分）
            chain = [
                {"schema_version": 1, "review_id": "r1", "created_at": "2026-12-01T10:00:00+08:00", "judge_id": "judge-glm-5.3", "judge_model": "glm-5.3", "pack_id": "px", "case_id": "case-01", "D1": 5.0, "D2": 5.0, "D3": 3.5},
                {"schema_version": 1, "review_id": "r2", "created_at": "2026-12-01T10:05:00+08:00", "judge_id": "blind-slot-x", "judge_model": "GLM_5.3_20261129", "pack_id": "px", "case_id": "case-01", "D1": 6.0, "D2": 6.0, "D3": 4.0},
                {"schema_version": 1, "review_id": "r3", "created_at": "2026-12-01T10:10:00+08:00", "judge_id": "judge-glm-3.5", "judge_model": "glm-3.5", "pack_id": "px", "case_id": "case-01", "D1": 7.0, "D2": 6.5, "D3": 4.5},
            ]
            c_used, c_dups = review_log.dedupe_latest(chain)
            self.assertEqual(c_dups, 1)
            self.assertEqual(len(c_used), 2)  # glm-5.3 合并取 r2，glm-3.5 保持独立 r3
            agg = review_log.aggregate_reviews(c_used, mode="mean")
            self.assertEqual(agg[0]["judge_count"], 2)
            self.assertAlmostEqual(agg[0]["D1"], 6.5)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _prepare_stage2_run(self, runs_dir: Path, run_name: str) -> Path:
        r1 = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "start_run.py"), "--model", run_name, "--runs-dir", str(runs_dir)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        self.assertEqual(r1.returncode, 0)
        r2 = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "next_stage.py"), "--model", run_name, "--runs-dir", str(runs_dir), "--force-advance"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        self.assertEqual(r2.returncode, 0)
        return runs_dir / run_name

    def test_start_run_token_usage_schema(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="sf_unit_tok_"))
        try:
            runs_dir = tmp / "runs"
            subprocess.run(
                [sys.executable, str(ROOT / "tools" / "start_run.py"), "--model", "tok-schema-demo", "--runs-dir", str(runs_dir)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            tu_path = runs_dir / "tok-schema-demo" / "token_usage.json"
            self.assertTrue(tu_path.is_file())
            tu = json.loads(tu_path.read_text(encoding="utf-8"))
            self.assertEqual(tu["schema_version"], 1)
            for k in ("input_tokens", "output_tokens", "total_tokens", "cache_read_tokens", "cache_write_tokens"):
                self.assertIn(k, tu)
                self.assertIsNone(tu[k])
            self.assertEqual(tu["source"], "self_report")
            self.assertTrue(isinstance(tu["note"], str) and len(tu["note"]) > 5)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_dual_zone_pack_session_redaction_and_isolation_audit(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="sf_unit_packv2_"))
        try:
            runs_dir = tmp / "runs"
            blind_dir = tmp / "blind"
            maps_dir = tmp / "blind-maps"
            cache_dir = tmp / "objective-cache"
            draft_dir = tmp / "draft"
            draft_dir.mkdir(parents=True)

            model_name = "secret-zeta-9000"
            rdir = self._prepare_stage2_run(runs_dir, model_name)

            # 1) draft/ 非空必须拦截打包
            (draft_dir / "scratch.py").write_text("print(1)\n", encoding="utf-8")
            rc_draft = judge_pack.main([
                "--model", model_name,
                "--runs-dir", str(runs_dir),
                "--blind-dir", str(blind_dir),
                "--blind-maps-dir", str(maps_dir),
                "--draft-dir", str(draft_dir),
                "--no-auto-session",
            ])
            self.assertEqual(rc_draft, 1)
            (draft_dir / "scratch.py").unlink()

            # 2) token_usage.json 缺失或损坏必须拦截打包
            tu_path = rdir / "token_usage.json"
            tu_backup = tu_path.read_text(encoding="utf-8")
            tu_path.unlink()
            rc_no_tu = judge_pack.main([
                "--model", model_name,
                "--runs-dir", str(runs_dir),
                "--blind-dir", str(blind_dir),
                "--blind-maps-dir", str(maps_dir),
                "--draft-dir", str(draft_dir),
                "--no-auto-session",
            ])
            self.assertEqual(rc_no_tu, 1)
            tu_path.write_text("{broken json", encoding="utf-8")
            rc_bad_tu = judge_pack.main([
                "--model", model_name,
                "--runs-dir", str(runs_dir),
                "--blind-dir", str(blind_dir),
                "--blind-maps-dir", str(maps_dir),
                "--draft-dir", str(draft_dir),
                "--no-auto-session",
            ])
            self.assertEqual(rc_bad_tu, 1)
            tu_path.write_text(tu_backup, encoding="utf-8")

            # 3) 预生成 评分.json 必须拦截打包
            (rdir / "评分.json").write_text("{}", encoding="utf-8")
            rc_pre = judge_pack.main([
                "--model", model_name,
                "--runs-dir", str(runs_dir),
                "--blind-dir", str(blind_dir),
                "--blind-maps-dir", str(maps_dir),
                "--draft-dir", str(draft_dir),
                "--no-auto-session",
            ])
            self.assertEqual(rc_pre, 1)
            (rdir / "评分.json").unlink()

            # 4) 显式 --session-log 采集 + 脱敏生成双区匿名包
            fake_sess = tmp / "host_session.jsonl"
            fake_sess.write_text(
                json.dumps({
                    "role": "assistant",
                    "model": model_name,
                    "repo": str(ROOT),
                    "home": str(Path.home()),
                    "token": "sk-testsecretkey1234567890abcdef",
                    "msg": f"working on stream-forge-xiaonuo run {model_name}",
                }) + "\n",
                encoding="utf-8",
            )
            rc_ok = judge_pack.main([
                "--model", model_name,
                "--runs-dir", str(runs_dir),
                "--blind-dir", str(blind_dir),
                "--blind-maps-dir", str(maps_dir),
                "--draft-dir", str(draft_dir),
                "--session-log", str(fake_sess),
            ])
            self.assertEqual(rc_ok, 0)

            packs = [p for p in blind_dir.iterdir() if p.is_dir()]
            self.assertEqual(len(packs), 1)
            pdir = packs[0]
            pack_meta = json.loads((pdir / "pack.json").read_text(encoding="utf-8"))
            self.assertEqual(pack_meta["format_version"], "xiaonuo-pack-v2")
            self.assertEqual(pack_meta["sealed_dir"], "sealed")
            self.assertIn("sealed", (pdir / "README.md").read_text(encoding="utf-8").lower())
            submit_txt = (pdir / "SUBMIT.md").read_text(encoding="utf-8")
            self.assertIn("--check-missing", submit_txt)
            self.assertNotIn("--update", submit_txt)

            # 校验封存区完整性与脱敏
            sealed_dir = pdir / "sealed"
            self.assertTrue((sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").is_file())
            smanifest = json.loads((sealed_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(smanifest["schema_version"], 2)
            self.assertTrue(smanifest["blind_judge_forbidden"])
            self.assertEqual(smanifest["cases"][0]["session_status"], "captured")

            scase = sealed_dir / "cases" / "case-01"
            sproto_txt = (scase / "protocol.json").read_text(encoding="utf-8")
            self.assertNotIn(model_name, sproto_txt)
            sproto = json.loads(sproto_txt)
            self.assertEqual(sproto["run_name"], "case-01")
            self.assertEqual(sproto["model_id"], "<MODEL_REDACTED>")
            self.assertTrue((scase / "token_usage.json").is_file())
            self.assertTrue((scase / "deliverables" / "workspace" / "cli" / "sfctl.ts").is_file())
            self.assertTrue((scase / "deliverables" / "snapshots" / "stage1" / "streamforge" / "parser.py").is_file())

            smeta = json.loads((scase / "session" / "session_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(smeta["status"], "captured")
            redacted_txt = (scase / "session" / smeta["transcript_file"]).read_text(encoding="utf-8")
            self.assertNotIn(model_name, redacted_txt)
            self.assertNotIn("sk-testsecretkey1234567890abcdef", redacted_txt)
            self.assertIn("<MODEL_REDACTED>", redacted_txt)
            self.assertIn("<SECRET_REDACTED>", redacted_txt)

            rep_clean = isolation_audit.audit_isolation(
                runs_dir=runs_dir,
                blind_dir=blind_dir,
                blind_maps_dir=maps_dir,
                cache_dir=cache_dir,
                draft_dir=draft_dir,
            )
            self.assertTrue(rep_clean["ok"], rep_clean["issues"])
            self.assertEqual(rep_clean["v2_packs"], 1)

            # 5) --no-auto-session --repack + --runs 缺会话不中断并给出 missing 告警
            buf_missing = io.StringIO()
            with contextlib.redirect_stdout(buf_missing):
                rc_repack = judge_pack.main([
                    "--runs", str(rdir),
                    "--runs-dir", str(runs_dir),
                    "--blind-dir", str(blind_dir),
                    "--blind-maps-dir", str(maps_dir),
                    "--draft-dir", str(draft_dir),
                    "--no-auto-session",
                    "--repack",
                ])
            self.assertEqual(rc_repack, 0)
            self.assertIn("status=missing", buf_missing.getvalue())
            new_packs = sorted(p for p in blind_dir.iterdir() if p.is_dir() and p != pdir)
            self.assertEqual(len(new_packs), 1)
            smeta_m = json.loads((new_packs[0] / "sealed" / "cases" / "case-01" / "session" / "session_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(smeta_m["status"], "missing")
            self.assertTrue(smeta_m.get("warning"))

            # 5.5) 向后兼容无 sealed/ 的老 v1 盲评包
            legacy_v1 = blind_dir / "pack-legacy-v1-demo"
            (legacy_v1 / "case-01").mkdir(parents=True, exist_ok=True)
            (legacy_v1 / "OFFICIAL_LEVEL5_BASELINE.md").write_text("# L5\n", encoding="utf-8")
            (legacy_v1 / "RUBRIC.md").write_text("# Rubric\n", encoding="utf-8")
            (legacy_v1 / "pack.json").write_text(
                json.dumps({"pack_id": "pack-legacy-v1-demo", "version": "xiaonuo-v5.0", "cases": [{"case_id": "case-01"}]}),
                encoding="utf-8",
            )
            rep_mixed = isolation_audit.audit_isolation(
                runs_dir=runs_dir,
                blind_dir=blind_dir,
                blind_maps_dir=maps_dir,
                cache_dir=cache_dir,
                draft_dir=draft_dir,
            )
            self.assertTrue(rep_mixed["ok"], rep_mixed["issues"])
            self.assertEqual(rep_mixed["v1_packs"], 1)
            self.assertEqual(rep_mixed["v2_packs"], 2)

            # 6) 审计必须拦截封存区泄密、交付物篡改与客观缓存篡改
            (scase / "session" / smeta["transcript_file"]).write_text(f"leaked {model_name}\n", encoding="utf-8")
            (scase / "deliverables" / "workspace" / "EXPLANATION.md").write_text("tampered\n", encoding="utf-8")
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / "fake-cache.json").write_text(
                json.dumps({"finalized": True, "scoring_hash": "a", "deliverables_hash": "b", "attestation": "bad"}),
                encoding="utf-8",
            )
            rep_bad = isolation_audit.audit_isolation(
                runs_dir=runs_dir,
                blind_dir=blind_dir,
                blind_maps_dir=maps_dir,
                cache_dir=cache_dir,
                draft_dir=draft_dir,
            )
            self.assertFalse(rep_bad["ok"])
            self.assertTrue(any("会话目录泄露" in i or "哈希校验失败" in i for i in rep_bad["issues"]))
            self.assertTrue(any("交付物" in i or "终局工作区哈希" in i for i in rep_bad["issues"]))
            self.assertTrue(any("fake-cache.json" in i for i in rep_bad["issues"]))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_finalize_restore_sealed_and_allow_partial(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="sf_unit_fin_"))
        try:
            runs_dir = tmp / "runs"
            blind_dir = tmp / "blind"
            maps_dir = tmp / "blind-maps"
            cache_dir = tmp / "objective-cache"
            verdicts_dir = tmp / "verdicts"
            draft_dir = tmp / "draft"
            draft_dir.mkdir(parents=True)
            logp = tmp / "reviews.jsonl"
            scores_md = tmp / "scores.md"

            r1 = self._prepare_stage2_run(runs_dir, "model-alpha")
            r2 = self._prepare_stage2_run(runs_dir, "model-beta")
            for m in ("model-alpha", "model-beta"):
                rc = judge_pack.main([
                    "--model", m,
                    "--runs-dir", str(runs_dir),
                    "--blind-dir", str(blind_dir),
                    "--blind-maps-dir", str(maps_dir),
                    "--draft-dir", str(draft_dir),
                    "--no-auto-session",
                ])
                self.assertEqual(rc, 0)

            # 查找两个包 ID 并验证从 sealed 还原的 deliverables_hash 与原 runs 完全一致
            pack_by_model: dict[str, Path] = {}
            for mf in maps_dir.glob("*.blind-map.json"):
                bm = json.loads(mf.read_text(encoding="utf-8"))
                pack_by_model[bm["model_id"]] = blind_dir / bm["pack_id"]

            orig_dh, orig_s1, orig_ws = objective_cache.compute_deliverables_hash(r1)
            restore_tmp = tmp / "restore_check"
            restored = finalize.restore_run_dir_from_sealed(
                pack_by_model["model-alpha"] / "sealed" / "cases" / "case-01",
                restore_tmp,
                run_name="model-alpha",
                model_id="model-alpha",
            )
            res_dh, res_s1, res_ws = objective_cache.compute_deliverables_hash(restored)
            self.assertEqual((res_dh, res_s1, res_ws), (orig_dh, orig_s1, orig_ws))

            # 为 model-alpha 写入合法签名的客观分缓存，并仅提交 model-alpha 的盲评
            sh = objective_cache.compute_scoring_hash(ROOT)
            svc = objective_cache.compute_services_sha256(ROOT)
            raw_obj = {
                "core_55_raw": 48.0,
                "core_55": 48.0,
                "barrel_cap": "none",
                "min_module_ratio": 0.85,
                "modules": {"M1": 12.0, "M2": 14.0, "M3": 12.0, "M4": 10.0},
                "E_efficiency_pace": 18.0,
                "E_detail": {"E1": 14.0, "E2": 4.0, "endToEndMin": 10.0},
                "total_objective_80": 66.0,
            }
            cache_rec = objective_cache.build_objective_record(
                raw_obj,
                run_summary={"run_name": "model-alpha", "model_id": "model-alpha"},
                stage1_sha256=orig_s1,
                code_sha256=orig_ws,
                services_sha256=svc,
                t0_source="process",
                c2_reliable=True,
                scoring_hash=sh,
                deliverables_hash=orig_dh,
            )
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / "model-alpha.json").write_text(json.dumps(cache_rec, ensure_ascii=False, indent=2), encoding="utf-8")

            rc_sub = judge_submit.main([
                "--pack-dir", str(pack_by_model["model-alpha"]),
                "--case-id", "case-01",
                "--judge-id", "gemini-4-argon",
                "--judge-model", "gemini-4-argon",
                "--D1", "6.0", "--D2", "5.0", "--D3", "4.0",
                "--evidence", "Verified C1-C5 and evolution diff for alpha.",
                "--note", "Good baseline.",
                "--review-log", str(logp),
            ])
            self.assertEqual(rc_sub, 0)

            # 删除 runs/ 目录，测试脱离 runs/ 凭 sealed/ + objective-cache 统分与 --allow-partial
            shutil.rmtree(runs_dir)
            runs_dir.mkdir()

            with self.assertRaises(RuntimeError):
                finalize.main([
                    "--runs-dir", str(runs_dir),
                    "--blind-dir", str(blind_dir),
                    "--blind-maps-dir", str(maps_dir),
                    "--review-log", str(logp),
                    "--verdicts-dir", str(verdicts_dir),
                    "--leaderboard", str(scores_md),
                    "--objective-cache-dir", str(cache_dir),
                    "--dry-run",
                ])

            rc_partial = finalize.main([
                "--runs-dir", str(runs_dir),
                "--blind-dir", str(blind_dir),
                "--blind-maps-dir", str(maps_dir),
                "--review-log", str(logp),
                "--verdicts-dir", str(verdicts_dir),
                "--leaderboard", str(scores_md),
                "--objective-cache-dir", str(cache_dir),
                "--allow-partial",
                "--dry-run",
            ])
            self.assertEqual(rc_partial, 0)
            self.assertFalse(scores_md.exists())

            # 显式 --pack-dir 单包离线出榜
            rc_pack = finalize.main([
                "--runs-dir", str(runs_dir),
                "--blind-dir", str(blind_dir),
                "--blind-maps-dir", str(maps_dir),
                "--pack-dir", str(pack_by_model["model-alpha"]),
                "--review-log", str(logp),
                "--verdicts-dir", str(verdicts_dir),
                "--leaderboard", str(scores_md),
                "--objective-cache-dir", str(cache_dir),
            ])
            self.assertEqual(rc_pack, 0)
            self.assertTrue(scores_md.is_file())
            v_alpha = json.loads((verdicts_dir / "model-alpha.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(v_alpha["mean"]["total"], 81.0)
            self.assertTrue(v_alpha["runs"][0]["from_cache"])
            self.assertEqual(v_alpha["runs"][0]["source_kind"], "sealed")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
