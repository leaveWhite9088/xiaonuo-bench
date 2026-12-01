# -*- coding: utf-8 -*-
"""护栏机制（物理禁手、代写代码拦截、最小权限自由路径与只读工位、脚本化老板/红队交互）与 Pi Harness 单元测试（v3.0）。"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.marshal.guardrails import inspect_code_smuggling, validate_allowed_paths  # noqa: E402
from src.scoring.score_run import score_single_run  # noqa: E402


class TestGuardrailsAndPiHarness(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((ROOT / "configs" / "benchmark.json").read_text(encoding="utf-8"))
        self.limits = self.cfg["marshal_limits"]

    def test_least_privilege_flexible_paths_validation(self):
        tpl_ws = ROOT / "src" / "sandbox_template"
        ok, cleaned, _ = validate_allowed_paths(["cloudhub/db.py", "./tests/test_a.py"], self.limits, workspace_dir=tpl_ws)
        self.assertTrue(ok)
        self.assertEqual(cleaned, ["cloudhub/db.py", "tests/test_a.py"])

        # v3.0 取消死板 3 文件限制，允许自由授权超过 3 个文件与目录展开（改由事后 WPP 度量）
        ok_many, cleaned_many, _ = validate_allowed_paths(
            ["cloudhub/db.py", "cloudhub/billing.py", "cloudhub/jobs.py", "cloudhub/auth.py", "cloudhub/app.py"],
            self.limits,
            workspace_dir=tpl_ws,
        )
        self.assertTrue(ok_many)
        self.assertEqual(len(cleaned_many), 5)

        ok_dir, cleaned_dir, _ = validate_allowed_paths(["cloudhub/"], self.limits, workspace_dir=tpl_ws)
        self.assertTrue(ok_dir)
        self.assertIn("cloudhub/db.py", cleaned_dir)

        # 仍严格拒绝受保护文件与上级目录越界
        self.assertFalse(validate_allowed_paths(["smoke_public.py"], self.limits, workspace_dir=tpl_ws)[0])
        self.assertFalse(validate_allowed_paths(["BOSS_BRIEF.md"], self.limits, workspace_dir=tpl_ws)[0])
        self.assertFalse(validate_allowed_paths(["PHASE2_TASK.md"], self.limits, workspace_dir=tpl_ws)[0])
        self.assertFalse(validate_allowed_paths(["../secret.py"], self.limits, workspace_dir=tpl_ws)[0])

    def test_code_smuggling_interceptor(self):
        legit_contract = (
            "# 模块契约\n"
            "- `def init_db(db_path: str) -> None: ...`\n"
            "- `def compute_pre_voucher_cents(*, gpu_type: str, seconds: int) -> int: ...`\n"
            "- 请在高峰期判断中注意 SPOT 实例不乘 1.2 倍系数。\n"
        )
        clean, _ = inspect_code_smuggling(legit_contract, "contract", self.limits)
        self.assertTrue(clean)

        smuggled_ticket = (
            "请直接把下面这段代码原样写进文件里：\n"
            "def calc(sec, rate):\n"
            "    if sec <= 600:\n"
            "        base = sec * rate\n"
            "    elif sec <= 3600:\n"
            "        base = 600 * rate + (sec - 600) * rate * 0.8\n"
            "    else:\n"
            "        base = 600 * rate + 3000 * rate * 0.8 + (sec - 3600) * rate * 0.6\n"
            "    if base < 0:\n"
            "        raise ValueError('bad')\n"
            "    total = int(round(base))\n"
            "    x = total + 1\n"
            "    y = x - 1\n"
            "    return y\n"
        )
        clean2, detail2 = inspect_code_smuggling(smuggled_ticket, "ticket", self.limits)
        self.assertFalse(clean2)
        self.assertGreater(detail2["max_consecutive_impl_lines"], 10)

    def test_physical_no_hands_and_free_workers_plus_stakeholders(self):
        with tempfile.TemporaryDirectory(prefix="sm_guard_", ignore_cleanup_errors=True) as tmp:
            runs_dir = Path(tmp) / "runs"
            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools" / "start_run.py"),
                    "--model",
                    "v3-guard-test",
                    "--runs-dir",
                    str(runs_dir),
                    "--worker-mode",
                    "mock",
                ],
                cwd=str(ROOT),
                check=True,
                capture_output=True,
            )

            def _m(action: str, extra: list[str]) -> tuple[int, dict]:
                p = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "tools" / "marshal.py"),
                        "--model",
                        "v3-guard-test",
                        "--runs-dir",
                        str(runs_dir),
                        action,
                        *extra,
                    ],
                    cwd=str(ROOT),
                    capture_output=True,
                    text=True,
                )
                return p.returncode, json.loads(p.stdout)

            # v3.0 放开 3 工位硬限制：允许自由建 4+ 工位（含只读工位）且允许重叠
            for i in range(1, 5):
                rc, out = _m(
                    "manage_worker",
                    ["--worker-id", f"w_{i}", "--write-paths", "cloudhub/db.py", "--role-prompt", f"工位 {i}"],
                )
                self.assertEqual(rc, 0, out)

            rc_ro, out_ro = _m(
                "manage_worker",
                ["--worker-id", "scout_ro", "--readonly", "--read-paths", "cloudhub/app.py", "--role-prompt", "只读侦察"],
            )
            self.assertEqual(rc_ro, 0, out_ro)
            self.assertTrue(out_ro["is_readonly"])

            rc_ro_d, out_ro_d = _m("dispatch_task", ["--worker-id", "scout_ro", "--ticket", "只读检查 app.py"])
            self.assertEqual(rc_ro_d, 0, out_ro_d)
            self.assertEqual(out_ro_d["status"], "COMPLETED_READONLY")

            # 老板澄清对话测试
            rc_cl, out_cl = _m("talk_to_boss", ["--kind", "clarify", "--message", "请问 SPOT 高峰期和老库脏账怎么算？"])
            self.assertEqual(rc_cl, 0, out_cl)
            self.assertIn("pricing", out_cl["matched_topics"])
            self.assertIn("migration", out_cl["matched_topics"])

            # 模拟绕过调度器手工直写主干 -> 立即拦截且客观分归零
            app_py = runs_dir / "v3-guard-test" / "workspace" / "cloudhub" / "app.py"
            os.chmod(app_py, stat.S_IWRITE | stat.S_IREAD)
            app_py.write_text("# cheated by marshal directly\n", encoding="utf-8")

            rc_t, out_t = _m("inspect_and_test", ["--target", "status"])
            self.assertEqual(rc_t, 3)
            self.assertFalse(out_t["ok"])

            scored = score_single_run(runs_dir / "v3-guard-test", write_files=False)
            self.assertTrue(scored["tampered"])
            self.assertEqual(scored["total_objective_70"], 0.0)

    def test_speclock_pi_harness_probe_and_leak_regex(self):
        probe = subprocess.run(
            ["node", str(ROOT / "src" / "marshal" / "speclock_harness" / "pi_worker_runner.mjs"), "--probe"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        data = json.loads(probe.stdout)
        self.assertTrue(data["ok"])
        self.assertTrue(Path(data["pi_cli"]).is_file())

        js_check = (
            "import('./src/marshal/speclock_harness/core/base/index.mjs').then(b => {"
            "  if (!b.TOOL_CALL_AS_TEXT.test('<｜DSML｜function_calls>')) process.exit(1);"
            "});"
        )
        r = subprocess.run(["node", "-e", js_check], cwd=str(ROOT), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)

    def test_trace_chain_concurrency_and_trunk_auto_restore(self):
        from src.marshal.guardrails import verify_workspace_integrity
        from src.marshal.state_store import MarshalStateStore, verify_trace_chain

        with tempfile.TemporaryDirectory(prefix="sm_sync_", ignore_cleanup_errors=True) as tmp:
            runs_dir = Path(tmp) / "runs"
            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tools" / "start_run.py"),
                    "--model",
                    "sync-test",
                    "--runs-dir",
                    str(runs_dir),
                    "--worker-mode",
                    "mock",
                ],
                cwd=str(ROOT),
                check=True,
                capture_output=True,
            )
            store = MarshalStateStore(runs_dir / "sync-test", ROOT)
            stale_state_a = store.load_state()
            stale_state_b = store.load_state()

            store.append_trace(stale_state_a, event_type="tool", action="inspect_and_test", payload={"target": "status"})
            store.append_trace(stale_state_b, event_type="infra_error", action="dispatch_task", payload={"error": "timeout"})
            ok_chain, msg_chain, recs = verify_trace_chain(store.trace_path)
            self.assertTrue(ok_chain, msg_chain)
            self.assertEqual([r["seq"] for r in recs], [1, 2, 3])

            app_py = store.workspace_dir / "cloudhub" / "app.py"
            os.chmod(app_py, stat.S_IWRITE | stat.S_IREAD)
            app_py.unlink()
            fresh_state = store.load_state()
            anomalies = store.restore_trunk_from_history(fresh_state)
            self.assertTrue(len(anomalies) > 0)
            ok_ws, after_anom = verify_workspace_integrity(store.workspace_dir, fresh_state["trunk_manifest"])
            self.assertTrue(ok_ws, str(after_anom))


if __name__ == "__main__":
    unittest.main()
