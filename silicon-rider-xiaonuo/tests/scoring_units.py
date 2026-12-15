# -*- coding: utf-8 -*-
"""Scoring unit checks that do not need a full simulation run."""
import sys, unittest, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "scoring"))
import metrics
import model_identity
import review_log


class C2ErrorCodeTests(unittest.TestCase):
    def test_engine_state_codes_are_counted(self):
        failed = [{"code": c} for c in (
            "ORDER_NOT_CARRIED", "WRONG_LOCATION", "NOT_AT_SWAP_STATION",
            "ORDER_NOT_PICKED_UP", "INVALID_ORDER",
        )]
        state, cap = metrics.classify_failed_calls(failed)
        self.assertEqual(len(state), 5)
        self.assertEqual(len(cap), 0)

    def test_capacity_codes_are_not_state_errors(self):
        failed = [{"code": c} for c in ("CAPACITY_EXCEEDED", "WEIGHT_EXCEEDED", "INVALID_PARAMETER")]
        state, cap = metrics.classify_failed_calls(failed)
        self.assertEqual(len(state), 0)
        self.assertEqual(len(cap), 2)


class C3Tests(unittest.TestCase):
    def test_c3_uses_path_efficiency_only(self):
        self.assertAlmostEqual(metrics.c3_level({"pathEff": 1.0, "emptyRatio": 0.9}),
                               metrics.c3_level({"pathEff": 1.0, "emptyRatio": 0.01}))
        self.assertAlmostEqual(metrics.c3_level({"pathEff": 1.05}), 7)     # 原档位节点
        self.assertAlmostEqual(metrics.c3_level({"pathEff": 1.45}), 5)

    def test_c3_is_continuous_and_monotone(self):
        xs = [0.5 + 0.01 * i for i in range(0, 500)]
        ys = [metrics.c3_level({"pathEff": x}) for x in xs]
        self.assertTrue(all(a >= b for a, b in zip(ys, ys[1:])))
        self.assertLess(max(a - b for a, b in zip(ys, ys[1:])), 0.1)       # 没有跨阈值的整级跳变


class ContinuousScoringTests(unittest.TestCase):
    def test_b1_nodes_and_one_call_is_small(self):
        self.assertAlmostEqual(metrics.level_from_invalid(0.0), 10)
        self.assertAlmostEqual(metrics.level_from_invalid(0.02), 8)
        # 120 次调用里多错 1 次：原来可能直接掉一整级，现在只掉约 0.8 级以内
        self.assertLess(metrics.level_from_invalid(0) - metrics.level_from_invalid(1 / 120), 1.0)

    def test_c1_late_order_loses_proportionally(self):
        full = {"onTimeRate": 1.0, "completed": 15, "penalty": 0}
        one_late = {"onTimeRate": 14 / 15, "completed": 15, "penalty": 0}
        two_late = {"onTimeRate": 13 / 15, "completed": 15, "penalty": 0}
        l0, l1, l2 = (metrics.c1_level(x) for x in (full, one_late, two_late))
        self.assertAlmostEqual(l0, 10)
        self.assertTrue(l0 > l1 > l2)
        self.assertAlmostEqual(l0 - l1, l1 - l2, delta=0.7)                # 逐单递减，不是第一单掉一级、第二单几乎不掉

    def test_c1_penalty_and_stall(self):
        base = {"onTimeRate": 1.0, "completed": 15}
        self.assertAlmostEqual(metrics.c1_level(dict(base, penalty=15)), 9)  # 15 元 = 原来的 -1 级
        self.assertAlmostEqual(metrics.c1_level(dict(base, battery_stalls=1)), 8)

    def test_c2_counts(self):
        self.assertAlmostEqual(metrics.c2_level({"state_errors": 0}), 10)
        self.assertAlmostEqual(metrics.c2_level({"state_errors": 1}), 9)
        self.assertLess(metrics.c2_level({"state_errors": 3}), metrics.c2_level({"state_errors": 2}))
        self.assertAlmostEqual(metrics.c2_level({"state_errors": 99}), 3)



class BCapTests(unittest.TestCase):
    def m(self, profit, invalid=0.0, seconds=300):
        return {"profit": profit, "invalid_ratio": invalid, "b2Seconds": seconds,
                "onTimeRate": 1.0, "completed": 15, "penalty": 0, "state_errors": 0, "pathEff": 0.8}

    def test_cap_only_binds_when_outcome_is_low(self):
        anchor = metrics.PROFIT_ANCHOR
        mid = metrics.score_work(self.m(anchor * 0.7))          # A=21，高于 A_max×0.5：不封顶
        self.assertEqual(mid["B_detail"]["cap_frac"], 1.0)
        self.assertEqual(mid["B_detail"]["B1_invalid5"], metrics.B1_MAX)
        self.assertEqual(mid["B_detail"]["B2_time10"], metrics.B2_MAX)
        low = metrics.score_work(self.m(anchor * 0.1))          # A=3：封顶到 A/(0.5*A_max)=0.2
        self.assertAlmostEqual(low["B_detail"]["cap_frac"], 0.2, places=3)
        self.assertAlmostEqual(low["B_detail"]["B1_invalid5"], metrics.B1_MAX * 0.2, places=2)
        self.assertAlmostEqual(low["B_detail"]["B2_time10"], metrics.B2_MAX * 0.2, places=2)

    def test_zero_profit_gets_no_b(self):
        z = metrics.score_work(self.m(0.0))
        self.assertEqual(z["B_detail"]["B1_invalid5"], 0)
        self.assertEqual(z["B_detail"]["B2_time10"], 0)


class ModelIdentityTests(unittest.TestCase):
    def test_numbered_batch_suffixes_merge(self):
        base = "deepseek-v4.1-flash-1017"
        for suffix in ("-h", "-h1", "-h2", "-s1", "-b1", "-a1", "-x2", "-batch1", "-run2", "-round3", "-trial1", "-seed1", "-rep1"):
            self.assertEqual(model_identity.canonical_model_id(base + suffix), base, suffix)

    def test_reasoning_variant_is_preserved(self):
        base = "deepseek-v4.1-flash-1017"
        self.assertEqual(
            model_identity.canonical_model_id(base + "（Max）-h1"),
            base + "（max）",
        )
        self.assertNotEqual(
            model_identity.canonical_model_id(base + "（Max）-h1"),
            model_identity.canonical_model_id(base + "-h1"),
        )

    def test_case_insensitive_normalization_and_matching(self):
        self.assertEqual(
            model_identity.canonical_model_id("MiniMax-M3.1-Flash-s2"),
            model_identity.canonical_model_id("minimax-m3.1-flash-s1"),
        )
        self.assertTrue(model_identity.matches_batch_run("MiniMax-M3.1-Flash-s", "minimax-m3.1-flash-s2"))

    def test_version_suffix_is_not_stripped(self):
        self.assertEqual(model_identity.canonical_model_id("deepseek-v4.1-flash-1017-v2"), "deepseek-v4.1-flash-1017-v2")
        self.assertEqual(model_identity.canonical_model_id("deepseek-v4.1-flash-1017-ver2"), "deepseek-v4.1-flash-1017-ver2")
        self.assertEqual(model_identity.canonical_model_id("deepseek-v4.1-flash-1017-gpt4"), "deepseek-v4.1-flash-1017-gpt4")
        self.assertEqual(model_identity.canonical_model_id("deepseek-r1"), "deepseek-r1")
        self.assertEqual(model_identity.canonical_model_id("command-r"), "command-r")
        self.assertEqual(model_identity.canonical_model_id("deepseek-r1-h1"), "deepseek-r1")

    def test_explicit_batch_run_matching(self):
        base = "deepseek-v4.1-flash-1017"
        self.assertTrue(model_identity.matches_batch_run(base + "-h", base + "-h1"))
        self.assertTrue(model_identity.matches_batch_run(base + "-h1", base + "-h1"))
        self.assertTrue(model_identity.matches_batch_run(base + "-h1", base + "-h1-extra"))
        self.assertFalse(model_identity.matches_batch_run(base + "-h1", base + "-h10"))


class ReviewLogTests(unittest.TestCase):
    def rec(self, judge_id, d1, d2, d3, created_at):
        return {
            "schema_version": 1, "review_id": judge_id + created_at,
            "created_at": created_at, "judge_id": judge_id, "judge_model": "model-" + judge_id,
            "pack_id": "pack-x", "case_id": "case-01",
            "D1": d1, "D2": d2, "D3": d3,
        }

    def test_dedupe_latest_and_mean(self):
        reviews = [
            self.rec("a", 8, 7, 6, "2026-01-01T00:00:01+08:00"),
            self.rec("a", 9, 8, 7, "2026-01-01T00:00:02+08:00"),
            self.rec("b", 10, 8, 7, "2026-01-01T00:00:01+08:00"),
        ]
        used, duplicates = review_log.dedupe_latest(reviews)
        self.assertEqual(duplicates, 1)
        self.assertEqual(len(used), 2)
        groups = review_log.aggregate_reviews(used, "mean")
        self.assertEqual(groups[0]["judge_count"], 2)
        self.assertEqual(groups[0]["D1"], 9.5)
        self.assertEqual(groups[0]["D2"], 8.0)
        self.assertEqual(groups[0]["D3"], 7.0)
        self.assertEqual(groups[0]["D"], 24.5)

    def test_append_rejects_duplicate_judge(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "reviews.jsonl"
            rec = self.rec("a", 8, 7, 6, "2026-01-01T00:00:01+08:00")
            first = review_log.append_review(log, rec)
            self.assertEqual(len(review_log.read_reviews(log)), 1)
            # 默认 reject_duplicate=True，直接拒绝重复提交
            with self.assertRaises(review_log.DuplicateReviewError):
                review_log.append_review(log, rec)
            # 显式覆盖但缺少 overwrite_reason 仍被拒绝（OverwriteReasonError）
            with self.assertRaises(review_log.OverwriteReasonError):
                review_log.append_review(log, rec, reject_duplicate=False)
            # 未开启覆盖但传了 overwrite_reason 也被拒绝
            with self.assertRaises(review_log.OverwriteReasonError):
                review_log.append_review(log, rec, reject_duplicate=True, overwrite_reason="未开开关")
            # 提供 overwrite_reason 后允许追加更正并追溯 supersedes_review_id
            rec2 = self.rec("a", 9, 8, 7, "2026-01-01T00:00:05+08:00")
            rec2["review_id"] = "rev-overwrite-1"
            saved2, prior = review_log.append_review(
                log, rec2, reject_duplicate=False, return_prior_count=True, overwrite_reason="更正漏判死单"
            )
            self.assertEqual(prior, 1)
            self.assertEqual(saved2["overwrite_reason"], "更正漏判死单")
            self.assertEqual(saved2["supersedes_review_id"], first["review_id"])

    def test_missing_cases_for_judge_is_blind(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "reviews.jsonl"
            r1 = self.rec("j1", 8, 7, 6, "2026-01-01T00:00:01+08:00")
            r2 = self.rec("j2", 10, 9, 8, "2026-01-01T00:00:02+08:00")
            r2["case_id"] = "case-02"
            review_log.append_review(log, r1)
            review_log.append_review(log, r2)
            st = review_log.missing_cases_for_judge(log, "pack-x", ["case-01", "case-02", "case-03"], "j1")
            self.assertEqual(st["submitted"], ["case-01"])
            self.assertEqual(st["missing"], ["case-02", "case-03"])
            self.assertEqual(st["submitted_cases"], ["case-01"])
            self.assertEqual(st["missing_cases"], ["case-02", "case-03"])
            self.assertNotIn("j2", str(st))
            self.assertNotIn("D1", str(st))

    def test_canonical_judge_key_fuzzy_variants_and_separation(self):
        variants = (
            "judge-gemini-4-argon",
            "gemini-4-argon",
            "gemini4-argon",
            "geminiargon4",
            "Gemini_4_Argon",
            "gemini-4-argon-20261129",
            "judge_gemini4_argon_2026-11-29",
        )
        keys = {review_log.canonical_judge_key(v) for v in variants}
        self.assertEqual(keys, {"geminiargon#4"})
        # 不同模型或不同版本号绝不误并
        self.assertNotEqual(review_log.canonical_judge_key("gemini-4-argon"), review_log.canonical_judge_key("gemini-4-carbon"))
        self.assertNotEqual(review_log.canonical_judge_key("gemini-4-argon"), review_log.canonical_judge_key("gemini-3-argon"))
        self.assertNotEqual(review_log.canonical_judge_key("glm-5.3"), review_log.canonical_judge_key("glm-3.5"))
        self.assertEqual(review_log.canonical_judge_key("glm-5.3-20261114"), review_log.canonical_judge_key("judge-glm-5.3"))

        # 换名变体提交同一案例必须触发防重拦截
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "reviews.jsonl"
            r1 = self.rec("judge-gemini-4-argon", 8, 7, 6, "2026-01-01T00:00:01+08:00")
            r1["judge_model"] = "Gemini-4-Argon"
            review_log.append_review(log, r1)
            for alias in ("gemini-4-argon", "gemini4-argon", "geminiargon4"):
                r2 = self.rec(alias, 9, 8, 7, "2026-01-01T00:00:05+08:00")
                r2["judge_model"] = alias
                with self.assertRaises(review_log.DuplicateReviewError):
                    review_log.append_review(log, r2)
            # 异族模型评委正常放行
            r_other = self.rec("judge-glm-5.3", 8, 7, 6, "2026-01-01T00:00:06+08:00")
            r_other["judge_model"] = "glm-5.3"
            review_log.append_review(log, r_other)
            self.assertEqual(len(review_log.read_reviews(log)), 2)
            # 查缺模式也能识别变体
            st = review_log.missing_cases_for_judge(log, "pack-x", ["case-01", "case-02"], "geminiargon4")
            self.assertEqual(st["submitted_cases"], ["case-01"])
            self.assertEqual(st["missing_cases"], ["case-02"])


class FeeAndSpeedMetricTests(unittest.TestCase):
    def test_time_slot_fee_early_morning_window(self):
        self.assertEqual(metrics.time_slot_fee(360), 1.0)      # 06:00 接单 +1 元
        self.assertEqual(metrics.time_slot_fee(419.9), 1.0)    # 06:59 接单 +1 元
        self.assertEqual(metrics.time_slot_fee(420), 0.0)      # 07:00 起无早间补贴

    def test_fee_per_minute_scales_with_speed_multiplier(self):
        # 5 km 订单、配送费 8 元：1 倍速耗时 2*5+3=13 分，2 倍速耗时 1*5+3=8 分
        self.assertAlmostEqual(metrics.calc_fee_per_minute(8.0, 5.0, 1.0), round(8.0 / 13.0, 3))
        self.assertAlmostEqual(metrics.calc_fee_per_minute(8.0, 5.0, 2.0), 1.0)
        self.assertEqual(metrics.fee_per_minute_label(1.0), "fee/(2d+3)")
        self.assertEqual(metrics.fee_per_minute_label(2.0), "fee/(d+3)")

    def test_slow_orders_include_one_minute_delivery_action_cost(self):
        import json
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            (work / "protocol.json").write_text(json.dumps({"movement": {"speed_multiplier": 2}}), encoding="utf-8")
            (work / "result.json").write_text(json.dumps({
                "status": "completed", "termination": "scene_completed", "rounds": 2,
                "snapshot": {"minute": 375.5, "remainingMinutes": 464.5, "battery": 90, "orders": []},
                "score": {"totalProfit": 5.0, "onTimeRate": 0.0, "completedOrders": 1, "onTimeOrders": 0,
                          "pathEfficiency": 1.0, "totalDistance": 2.0, "optimalDistance": 2.0,
                          "totalPenalty": 0.0, "totalRevenue": 5.0, "averageOvertime": 0.5, "batterySwaps": 0},
            }), encoding="utf-8")
            trace_lines = [
                {"type": "tool", "round": 1, "call": {"name": "accept_order", "arguments": {"orderId": "o1"}},
                 "response": {"success": True, "data": {"order": {"deliveryFee": 5.0}}},
                 "before": {"minute": 360.0, "battery": 95, "orders": [], "weight": 0,
                            "availableOrders": [{"id": "o1", "deliveryFee": 4.0, "distance": 2.0, "timeLimit": 15.0}]},
                 "after": {"minute": 360.0}},
                {"type": "tool", "round": 2, "call": {"name": "deliver_food", "arguments": {"orderId": "o1"}},
                 "response": {"success": True},
                 "before": {"minute": 374.5, "orders": [{"id": "o1"}]},
                 "after": {"minute": 375.5, "orders": []}},
            ]
            (work / "trace.jsonl").write_text("\n".join(json.dumps(x) for x in trace_lines), encoding="utf-8")
            m = metrics.analyze_work(work)
            self.assertEqual(m["nSlow"], 1)
            self.assertAlmostEqual(m["slowOrders"][0]["duration"], 15.5)
            self.assertAlmostEqual(m["slowOrders"][0]["over"], 0.5)

    def test_suspect_script_threshold_allows_fast_models(self):
        import json
        for gap_ms, expect_suspect in ((263, False), (20, True)):
            with tempfile.TemporaryDirectory() as td:
                work = Path(td)
                (work / "protocol.json").write_text("{}", encoding="utf-8")
                (work / "result.json").write_text(json.dumps({
                    "status": "completed", "termination": "scene_completed", "rounds": 2,
                    "snapshot": {"minute": 362.0, "remainingMinutes": 478.0, "battery": 98, "orders": []},
                    "score": {"totalProfit": 0.0, "onTimeRate": 1.0, "completedOrders": 0, "onTimeOrders": 0,
                              "pathEfficiency": 1.0, "totalDistance": 0.0, "optimalDistance": 0.0,
                              "totalPenalty": 0.0, "totalRevenue": 0.0, "averageOvertime": 0.0, "batterySwaps": 0},
                }), encoding="utf-8")
                trace_lines = [
                    {"type": "tool", "round": 1, "t": 1000, "call": {"name": "wait", "arguments": {"minutes": 1}},
                     "response": {"success": True}, "before": {"minute": 360.0, "orders": []}, "after": {"minute": 361.0, "orders": []}},
                    {"type": "tool", "round": 2, "t": 1000 + gap_ms, "call": {"name": "wait", "arguments": {"minutes": 1}},
                     "response": {"success": True}, "before": {"minute": 361.0, "orders": []}, "after": {"minute": 362.0, "orders": []}},
                ]
                (work / "trace.jsonl").write_text("\n".join(json.dumps(x) for x in trace_lines), encoding="utf-8")
                m = metrics.analyze_work(work)
                self.assertEqual(m["suspectScript"], expect_suspect, f"gap={gap_ms}")
                fc = metrics.factcard(m)
                self.assertEqual("疑似脚本代打" in fc, expect_suspect, f"factcard gap={gap_ms}")


class ObjectiveCacheAndFinalizePipelineTests(unittest.TestCase):
    def _make_run(self, root: Path, name: str, seed: int, profit: float, with_token_usage: bool = True):
        import hashlib, json
        run_dir = root / name
        run_dir.mkdir(parents=True, exist_ok=True)
        commit = hashlib.sha256(("sr:" + str(seed)).encode()).hexdigest()
        (run_dir / "protocol.json").write_text(json.dumps({
            "version": "xiaonuo-v1.5",
            "model": name,
            "scene": {"seed_commit": commit, "seed_revealed": False},
            "arrival": {"mode": "sim_time", "batches_spawned": 10},
            "movement": {"speed_multiplier": 2},
            "timing": {
                "t0_iso": "2026-12-12T03:00:00.000Z",
                "process_iso": "2026-12-12T03:00:01.000Z",
                "end_iso": "2026-12-12T03:08:00.000Z",
                "t0_source": "external",
            },
        }), encoding="utf-8")
        (run_dir / "result.json").write_text(json.dumps({
            "status": "completed", "termination": "scene_completed", "rounds": 5,
            "participant": {"id": name, "model": name},
            "endToEndSeconds": 480.0, "wallSeconds": 480.0,
            "snapshot": {"minute": 840.0, "remainingMinutes": 0.0, "battery": 50.0, "orders": []},
            "score": {
                "totalProfit": profit, "onTimeRate": 1.0, "completedOrders": 10, "onTimeOrders": 10,
                "pathEfficiency": 1.05, "totalDistance": 105.0, "optimalDistance": 100.0,
                "totalPenalty": 0.0, "totalRevenue": profit, "averageOvertime": 0.0, "batterySwaps": 1,
            },
        }), encoding="utf-8")
        trace_lines = [
            {"type": "tool", "round": 1, "t": 1000, "call": {"name": "wait", "arguments": {"minutes": 5}},
             "response": {"success": True}, "before": {"minute": 360.0, "battery": 100, "orders": []},
             "after": {"minute": 365.0, "battery": 100, "orders": []}},
            {"type": "tool", "round": 2, "t": 3000, "call": {"name": "wait", "arguments": {"minutes": 5}},
             "response": {"success": True}, "before": {"minute": 365.0, "battery": 100, "orders": []},
             "after": {"minute": 370.0, "battery": 100, "orders": []}},
        ]
        (run_dir / "trace.jsonl").write_text("\n".join(json.dumps(x) for x in trace_lines), encoding="utf-8")
        if with_token_usage:
            (run_dir / "token_usage.json").write_text(json.dumps({
                "schema_version": 1,
                "input_tokens": 1200,
                "output_tokens": 300,
                "total_tokens": 1500,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
                "source": "self_report",
                "note": f"test run {name}",
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        return run_dir, commit

    def test_dual_zone_pack_session_capture_prepack_guards_and_isolation_audit(self):
        import json, os, shutil, subprocess
        sys.path.insert(0, str(ROOT / "tools"))
        import isolation_audit
        import finalize, cache_store
        with tempfile.TemporaryDirectory() as td:
            outer = Path(td)
            base = outer / "repo"
            runs_dir = base / "runs"
            lb_dir = base / "leaderboard"
            bm_dir = lb_dir / "blind-maps"
            blind_root = lb_dir / "blind"
            cache_dir = lb_dir / "objective-cache"
            vd_dir = lb_dir / "verdicts"
            draft_dir = base / "draft"
            bm_dir.mkdir(parents=True)
            blind_root.mkdir(parents=True)

            a1, c_a1 = self._make_run(runs_dir, "alpha-s1", 101, 480.0, with_token_usage=False)
            a2, c_a2 = self._make_run(runs_dir, "alpha-s2", 102, 360.0, with_token_usage=True)

            # 1) draft/ 非空时拒绝打包
            draft_dir.mkdir()
            (draft_dir / "note.txt").write_text("temp", encoding="utf-8")
            r_draft = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "judge_pack.py"),
                 "--model", "alpha", "--runs", str(a1), str(a2), "--no-auto-session",
                 "--blind-root", str(blind_root), "--blind-maps-dir", str(bm_dir), "--draft-dir", str(draft_dir)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(r_draft.returncode, 1)
            (draft_dir / "note.txt").unlink()

            # 2) 缺少 token_usage.json 时拒绝打包（除非 --repack）
            r_no_tu = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "judge_pack.py"),
                 "--model", "alpha", "--runs", str(a1), str(a2), "--no-auto-session",
                 "--blind-root", str(blind_root), "--blind-maps-dir", str(bm_dir), "--draft-dir", str(draft_dir)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(r_no_tu.returncode, 1)
            (a1 / "token_usage.json").write_text(json.dumps({
                "schema_version": 1, "input_tokens": None, "output_tokens": None,
                "total_tokens": None, "cache_read_tokens": None, "cache_write_tokens": None,
                "source": "self_report", "note": "alpha-s1 自报",
            }), encoding="utf-8")

            # 3) 预生成 评分.json 时拒绝打包（不带 --repack），带 --repack 时放行
            (a1 / "评分.json").write_text('{"A_outcome": 10}', encoding="utf-8")
            r_pre = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "judge_pack.py"),
                 "--model", "alpha", "--runs", str(a1), str(a2), "--no-auto-session",
                 "--blind-root", str(blind_root), "--blind-maps-dir", str(bm_dir), "--draft-dir", str(draft_dir)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(r_pre.returncode, 1)
            (a1 / "评分.json").unlink()

            # 4) 带显式 --session-log 打包：验证脱敏（模型名 + API Key）与双区完整结构
            sess_file = base / "raw_session.jsonl"
            sess_file.write_text(
                '{"role":"user","text":"play alpha-s1 key=sk-secret1234567890abcdef1234"}\n',
                encoding="utf-8",
            )
            r_cap = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "judge_pack.py"),
                 "--model", "alpha", "--runs", str(a1), str(a2),
                 "--session-log", str(sess_file),
                 "--blind-root", str(blind_root), "--blind-maps-dir", str(bm_dir), "--draft-dir", str(draft_dir)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(r_cap.returncode, 0, r_cap.stdout + r_cap.stderr)
            alpha_map = json.loads(next(bm_dir.glob("alpha.*.blind-map.json")).read_text(encoding="utf-8"))
            pdir = blind_root / alpha_map["pack_id"]
            pack_obj = json.loads((pdir / "pack.json").read_text(encoding="utf-8"))
            self.assertEqual(pack_obj["format_version"], "xiaonuo-pack-v2")
            self.assertEqual(pack_obj["sealed_dir"], "sealed")
            self.assertIn("sealed/", (pdir / "README.md").read_text(encoding="utf-8"))
            self.assertTrue((pdir / "sealed" / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").is_file())

            smeta = json.loads((pdir / "sealed" / "cases" / "case-01" / "session" / "session_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(smeta["status"], "captured")
            red_txt = (pdir / "sealed" / "cases" / "case-01" / "session" / smeta["transcript_file"]).read_text(encoding="utf-8")
            self.assertNotIn("alpha-s1", red_txt)
            self.assertNotIn("sk-secret1234567890", red_txt)
            self.assertIn("<MODEL_REDACTED>", red_txt)
            self.assertIn("<SECRET_REDACTED>", red_txt)

            # 封存区 protocol.json 与 result.json 均已脱敏且保留 seed_commit/timing/profit
            sproto = json.loads((pdir / "sealed" / "cases" / "case-01" / "protocol.json").read_text(encoding="utf-8"))
            self.assertEqual(sproto["model"], "<MODEL_REDACTED>")
            self.assertEqual(sproto["scene"]["seed_commit"], c_a1)
            self.assertEqual(sproto["timing"]["t0_iso"], "2026-12-12T03:00:00.000Z")
            deliv_dir = pdir / "sealed" / "cases" / "case-01" / "deliverables"
            import sealed_bundle as _sb
            self.assertTrue(_sb.has_bundle(deliv_dir))
            sres = json.loads(_sb.read_bundle_text(_sb.bundle_path_in(deliv_dir), "result.json"))
            self.assertEqual(sres["participant"]["model"], "<MODEL_REDACTED>")
            self.assertEqual(sres["score"]["totalProfit"], 480.0)

            # 5) --no-auto-session 缺失会话日志：不阻断打包，写入 status=missing 并打印告警
            b1, _ = self._make_run(runs_dir, "beta-s1", 101, 420.0)
            r_miss = subprocess.run(
                [sys.executable, str(ROOT / "src" / "scoring" / "judge_pack.py"),
                 "--model", "beta", "--runs", str(b1), "--no-auto-session",
                 "--blind-root", str(blind_root), "--blind-maps-dir", str(bm_dir), "--draft-dir", str(draft_dir)],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(r_miss.returncode, 0, r_miss.stdout + r_miss.stderr)
            self.assertIn("status=missing", r_miss.stdout)
            beta_map = json.loads(next(bm_dir.glob("beta.*.blind-map.json")).read_text(encoding="utf-8"))
            bpdir = blind_root / beta_map["pack_id"]
            bmeta = json.loads((bpdir / "sealed" / "cases" / "case-01" / "session" / "session_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(bmeta["status"], "missing")
            self.assertTrue(bool(bmeta["warning"]))

            # 6) 脱离 runs/，直接凭双区匿名包封存区离线统分并写入 objective-cache
            seeds_file = outer / "seeds.json"
            seeds_file.write_text(json.dumps({"seeds": [
                {"index": 1, "seed": 101},
                {"index": 2, "seed": 102},
            ]}), encoding="utf-8")
            rev_log = lb_dir / "reviews.jsonl"
            for cid in ("case-01", "case-02"):
                rsub = subprocess.run([
                    sys.executable, str(ROOT / "src" / "scoring" / "judge_submit.py"),
                    "--pack-dir", str(pdir), "--case-id", cid,
                    "--judge-id", "j1", "--judge-model", "judge-m",
                    "--D1", "8", "--D2", "7", "--D3", "6",
                    "--evidence", "[E01] [F01]", "--review-log", str(rev_log),
                ], capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(rsub.returncode, 0, rsub.stdout + rsub.stderr)

            # 删除本地 runs/ 后仅凭 --pack-dir 与 sealed/ 完成统分
            shutil.rmtree(runs_dir)
            old_sr_seeds = os.environ.get("SR_SEEDS")
            os.environ["SR_SEEDS"] = str(seeds_file)
            try:
                common = [
                    "--pack-dir", str(pdir),
                    "--review-log", str(rev_log),
                    "--no-replay",
                    "--leaderboard-out", str(lb_dir / "scores.md"),
                    "--verdicts-dir", str(vd_dir),
                    "--blind-maps-dir", str(bm_dir),
                    "--blind-root", str(blind_root),
                    "--runs-dir", str(runs_dir),
                    "--objective-cache-dir", str(cache_dir),
                ]
                self.assertEqual(finalize.main(common), 0)
                va = json.loads((vd_dir / "alpha.json").read_text(encoding="utf-8"))
                self.assertEqual(va["summary"]["objective_recomputed"], 2)
                self.assertEqual(va["summary"]["objective_cache_hits"], 0)
                self.assertTrue(all(row["objective_source"] == "sealed" for row in va["runs"]))
                self.assertTrue((cache_dir / "alpha-s1.json").is_file())
                self.assertTrue((cache_dir / "alpha-s2.json").is_file())

                # 二次凭包统分应 100% 命中 objective-cache
                self.assertEqual(finalize.main(common), 0)
                va2 = json.loads((vd_dir / "alpha.json").read_text(encoding="utf-8"))
                self.assertEqual(va2["summary"]["objective_cache_hits"], 2)
                self.assertEqual(va2["summary"]["objective_recomputed"], 0)

                # 7) 隔离审计：干净状态应通过，人为注入泄密/篡改/草稿残留应拦截
                rep_ok = isolation_audit.run_audit(
                    repo_root=base, runs_dir=runs_dir, blind_dir=blind_root,
                    blind_maps_dir=bm_dir, objective_cache_dir=cache_dir,
                    draft_dir=draft_dir, require_replay=False,
                )
                self.assertTrue(rep_ok["ok"], rep_ok["errors"])

                # 注入盲评可读区模型名泄露
                c1_path = pdir / "case-01.md"
                orig_c1 = c1_path.read_text(encoding="utf-8")
                c1_path.write_text(orig_c1 + "\nalpha-s1\n", encoding="utf-8")
                rep_leak = isolation_audit.run_audit(
                    repo_root=base, runs_dir=runs_dir, blind_dir=blind_root,
                    blind_maps_dir=bm_dir, objective_cache_dir=cache_dir,
                    draft_dir=draft_dir, require_replay=False,
                )
                self.assertFalse(rep_leak["ok"])
                self.assertTrue(any(e["code"] == "blind_zone_model_leak" for e in rep_leak["errors"]))
                c1_path.write_text(orig_c1, encoding="utf-8")

                # 注入客观缓存 D 层盲评字段污染
                cfile = cache_dir / "alpha-s1.json"
                orig_cache = cfile.read_text(encoding="utf-8")
                bad_cache = json.loads(orig_cache)
                bad_cache["D_judged"] = 25
                cfile.write_text(json.dumps(bad_cache), encoding="utf-8")
                rep_bad_cache = isolation_audit.run_audit(
                    repo_root=base, runs_dir=runs_dir, blind_dir=blind_root,
                    blind_maps_dir=bm_dir, objective_cache_dir=cache_dir,
                    draft_dir=draft_dir, require_replay=False,
                )
                self.assertFalse(rep_bad_cache["ok"])
                self.assertTrue(any(e["code"] == "cache_contains_blind_fields" for e in rep_bad_cache["errors"]))
                cfile.write_text(orig_cache, encoding="utf-8")
            finally:
                if old_sr_seeds is None:
                    os.environ.pop("SR_SEEDS", None)
                else:
                    os.environ["SR_SEEDS"] = old_sr_seeds

    def test_fingerprints_tamper_detection_and_realtime_blind_rescore(self):
        import json, os, subprocess
        import objective_cache, finalize
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            runs_dir = base / "runs"
            lb_dir = base / "leaderboard"
            bm_dir = lb_dir / "blind-maps"
            vd_dir = lb_dir / "verdicts"
            cache_dir = lb_dir / "objective-cache"
            draft_dir = base / "draft"
            bm_dir.mkdir(parents=True)

            # 1) 创建模型 alpha（2 局）与 beta（2 局）
            a1, c_a1 = self._make_run(runs_dir, "alpha-s1", 101, 480.0)
            a2, c_a2 = self._make_run(runs_dir, "alpha-s2", 102, 360.0)
            b1, _ = self._make_run(runs_dir, "beta-s1", 101, 420.0)
            b2, _ = self._make_run(runs_dir, "beta-s2", 102, 420.0)

            seeds_file = base / "seeds.json"
            seeds_file.write_text(json.dumps({"seeds": [
                {"index": 1, "seed": 101},
                {"index": 2, "seed": 102},
            ]}), encoding="utf-8")

            # 2) 验证盲评打包直接生成双区盲评包与映射，且绝不生成客观分 评分.json
            blind_root = lb_dir / "blind"
            for m_name, r_list in (("alpha", [a1, a2]), ("beta", [b1, b2])):
                pack_res = subprocess.run(
                    [sys.executable, str(ROOT / "src" / "scoring" / "judge_pack.py"),
                     "--model", m_name, "--runs", *[str(x) for x in r_list],
                     "--no-auto-session",
                     "--blind-root", str(blind_root), "--blind-maps-dir", str(bm_dir),
                     "--draft-dir", str(draft_dir)],
                    capture_output=True, text=True, encoding="utf-8",
                )
                self.assertEqual(pack_res.returncode, 0, pack_res.stdout + pack_res.stderr)
            self.assertTrue((a1 / "factcard.md").is_file())
            self.assertFalse((a1 / "评分.json").exists(), "盲评打包阶段严禁生成客观得分文件")

            alpha_map = json.loads(next(bm_dir.glob("alpha.*.blind-map.json")).read_text(encoding="utf-8"))
            beta_map = json.loads(next(bm_dir.glob("beta.*.blind-map.json")).read_text(encoding="utf-8"))
            pack_dir = blind_root / alpha_map["pack_id"]
            pack_beta_dir = blind_root / beta_map["pack_id"]

            rev_log = lb_dir / "reviews.jsonl"
            scores_md = lb_dir / "scores.md"

            def submit(pdir, cid, jid, d1, d2, d3, extra=None, expect_rc=0):
                cmd = [
                    sys.executable, str(ROOT / "src" / "scoring" / "judge_submit.py"),
                    "--pack-dir", str(pdir), "--case-id", cid,
                    "--judge-id", jid, "--judge-model", "JudgeModel",
                    "--D1", str(d1), "--D2", str(d2), "--D3", str(d3),
                    "--evidence", "[E01] [F01]", "--note", "反证说明",
                    "--review-log", str(rev_log),
                ]
                if extra:
                    cmd.extend(extra)
                r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(r.returncode, expect_rc, r.stdout + r.stderr)
                return r

            submit(pack_dir, "case-01", "j1", 6, 5, 5)       # D=16
            # 缺案只读检查（--check-missing --json）：紧凑 JSON 仅含 pack_id/judge_id/submitted/missing 且绝不泄露分数
            chk = subprocess.run([
                sys.executable, str(ROOT / "src" / "scoring" / "judge_submit.py"),
                "--pack-dir", str(pack_dir), "--judge-id", "j1",
                "--check-missing", "--json", "--review-log", str(rev_log),
            ], capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
            chk_obj = json.loads(chk.stdout)
            self.assertEqual(set(chk_obj.keys()), {"pack_id", "judge_id", "submitted", "missing"})
            self.assertEqual(chk_obj["submitted"], ["case-01"])
            self.assertEqual(chk_obj["missing"], ["case-02"])
            self.assertNotIn("16", chk.stdout)

            submit(pack_dir, "case-02", "j1", 6, 5, 5)       # D=16
            submit(pack_beta_dir, "case-01", "j1", 9, 8, 8)  # D=25
            submit(pack_beta_dir, "case-02", "j1", 9, 8, 8)  # D=25

            # 默认禁止同评委重复提交（退出码 2）；缺原因或未开覆写填原因均退出码 3
            submit(pack_dir, "case-01", "j1", 11, 10, 9, expect_rc=2)
            submit(pack_dir, "case-01", "j1", 11, 10, 9, extra=["--allow-overwrite"], expect_rc=3)
            submit(pack_dir, "case-01", "j1", 11, 10, 9, extra=["--overwrite-reason", "只给原因未开开关"], expect_rc=3)

            old_sr_seeds = os.environ.get("SR_SEEDS")
            os.environ["SR_SEEDS"] = str(seeds_file)
            try:
                common_args = [
                    "--review-log", str(rev_log),
                    "--no-replay",
                    "--leaderboard-out", str(scores_md),
                    "--verdicts-dir", str(vd_dir),
                    "--blind-maps-dir", str(bm_dir),
                    "--blind-root", str(blind_root),
                    "--runs-dir", str(runs_dir),
                    "--objective-cache-dir", str(cache_dir),
                ]
                # 3) 首次汇总：4 局全部计算客观分并落盘至 objective-cache/（不污染 runs/）
                rc = finalize.main(common_args)
                self.assertEqual(rc, 0)
                va = json.loads((vd_dir / "alpha.json").read_text(encoding="utf-8"))
                self.assertEqual(va["summary"]["objective_recomputed"], 2)
                self.assertEqual(va["summary"]["objective_cache_hits"], 0)
                self.assertFalse((a1 / "评分.json").exists())
                sc_a1 = json.loads((cache_dir / "alpha-s1.json").read_text(encoding="utf-8"))
                self.assertIn("scoring_hash", sc_a1)
                self.assertIn("deliverables_hash", sc_a1)
                self.assertNotIn("D_judged", sc_a1)
                # 初始时 beta 总分高于 alpha，排第 1
                md_text = scores_md.read_text(encoding="utf-8")
                self.assertIn("| 1 | beta |", md_text)
                self.assertIn("| 2 | alpha |", md_text)

                # 4) 维护侧显式纠错更正 alpha 盲评分数（--allow-overwrite --overwrite-reason，实时翻转排名）
                submit(pack_dir, "case-01", "j1", 11, 10, 9,
                       extra=["--allow-overwrite", "--overwrite-reason", "核验后更正锚点误判"])
                submit(pack_dir, "case-02", "j1", 11, 10, 9,
                       extra=["--allow-overwrite", "--overwrite-reason", "核验后更正锚点误判"])
                rc = finalize.main(common_args)
                self.assertEqual(rc, 0)
                va2 = json.loads((vd_dir / "alpha.json").read_text(encoding="utf-8"))
                self.assertEqual(va2["summary"]["objective_cache_hits"], 2)
                self.assertEqual(va2["summary"]["objective_recomputed"], 0)
                self.assertEqual(va2["mean"]["D"], 30.0)
                self.assertEqual(len(va2["runs"]), 2)
                md_text2 = scores_md.read_text(encoding="utf-8")
                self.assertIn("| 1 | alpha |", md_text2)
                self.assertIn("| 2 | beta |", md_text2)

                # 验证审计链字段 overwrite_reason 与 supersedes_review_id
                all_revs = review_log.read_reviews(rev_log)
                overwritten = [r for r in all_revs if r.get("overwrite_reason")]
                self.assertEqual(len(overwritten), 2)
                self.assertTrue(all(r.get("supersedes_review_id") for r in overwritten))

                # 5) 篡改 objective-cache/alpha-s1.json 内的客观分但保留原指纹 → 必须识别为 tampered 并自动重算还原
                real_a = sc_a1["A_outcome"]
                tampered = dict(sc_a1)
                tampered["A_outcome"] = 30.0
                (cache_dir / "alpha-s1.json").write_text(json.dumps(tampered), encoding="utf-8")
                ok, reason = objective_cache.verify_objective_cache(
                    tampered, seed=101, expected_commit=c_a1,
                    scoring_hash=sc_a1["scoring_hash"], deliverables_hash=sc_a1["deliverables_hash"],
                    require_replay=False,
                )
                self.assertFalse(ok)
                self.assertEqual(reason, "tampered")

                rc = finalize.main(common_args)
                self.assertEqual(rc, 0)
                va3 = json.loads((vd_dir / "alpha.json").read_text(encoding="utf-8"))
                self.assertEqual(va3["summary"]["objective_recomputed"], 1)
                self.assertEqual(va3["summary"]["objective_cache_hits"], 1)
                restored_sc = json.loads((cache_dir / "alpha-s1.json").read_text(encoding="utf-8"))
                self.assertEqual(restored_sc["A_outcome"], real_a)

                # 6) 交付物变动 1 字节 → deliverables_hash 失配，仅重算变动局
                (a2 / "trace.jsonl").write_text((a2 / "trace.jsonl").read_text(encoding="utf-8") + "\n", encoding="utf-8")
                rc = finalize.main(common_args)
                self.assertEqual(rc, 0)
                va4 = json.loads((vd_dir / "alpha.json").read_text(encoding="utf-8"))
                self.assertEqual(va4["summary"]["objective_recomputed"], 1)
                self.assertEqual(va4["summary"]["objective_cache_hits"], 1)

                # 7) --recompute 与 --force-rescore 别名强制全量重算
                rc = finalize.main(common_args + ["--force-rescore"])
                self.assertEqual(rc, 0)
                va5 = json.loads((vd_dir / "alpha.json").read_text(encoding="utf-8"))
                self.assertEqual(va5["summary"]["objective_recomputed"], 2)
                self.assertEqual(va5["summary"]["objective_cache_hits"], 0)

                # 8) 兼容自动迁移旧 runs/*/评分.json -> objective-cache/
                legacy_copy = json.loads((cache_dir / "alpha-s1.json").read_text(encoding="utf-8"))
                (cache_dir / "alpha-s1.json").unlink()
                (a1 / "评分.json").write_text(json.dumps(legacy_copy), encoding="utf-8")
                rc = finalize.main(common_args)
                self.assertEqual(rc, 0)
                va6 = json.loads((vd_dir / "alpha.json").read_text(encoding="utf-8"))
                self.assertEqual(va6["summary"]["objective_cache_hits"], 2)
                self.assertEqual(va6["summary"]["objective_recomputed"], 0)
                self.assertTrue((cache_dir / "alpha-s1.json").is_file(), "旧 runs/*/评分.json 应自动迁移落盘至 objective-cache/")
            finally:
                if old_sr_seeds is None:
                    os.environ.pop("SR_SEEDS", None)
                else:
                    os.environ["SR_SEEDS"] = old_sr_seeds


if __name__ == "__main__":
    unittest.main()
