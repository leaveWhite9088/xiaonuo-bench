#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三基线端到端全链路闭环与大梯度自检验证（verify_three_baselines.py · xiaonuo-v3.0）。

在独立临时目录中完整跑通：
  start_run.py -> 部署三套 16 模块基线 -> 沙盒公开冒烟 smoke_check.py -> judge_pack.py 冻结与生成 diff 盲评包
  -> isolation_audit.py --strict -> timing_audit.py --strict -> judge_submit.py 盲评提交
  -> finalize.py 混写高压压测 + 二十路红队轰炸合成大榜 -> 二次 finalize.py 验证客观分双指纹缓存秒级命中！

并严格断言三套基线的真实客观分梯度（满分 70 分 = A32 + B10 + C28）：
  1. 初始未优化原版基线（raw-unoptimized）：B1=5.0/5，总客观分 < 10 / 70；
  2. 官方 5 级平庸优化基线（level5-mediocre）：B1=5.0/5，总客观分落在 12 ~ 32 / 70 中低位区间；
  3. 9.5 级疾风铁盾殿堂大师基线（level9-master）：B1=5.0/5，提速 >= 60x，二十路红队 28/28 满分，总客观分 >= 64 / 70！
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent


def _run_cmd(cmd: list[str], label: str) -> str:
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"[{label}] 命令失败 (exit={proc.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc.stdout


def _overlay_baseline(src_baseline: Path, dst_workspace: Path) -> None:
    for p in src_baseline.rglob("*"):
        if not p.is_file():
            continue
        if "__pycache__" in p.parts or p.suffix in (".pyc", ".db"):
            continue
        rel = p.relative_to(src_baseline)
        target = dst_workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)


def main() -> int:
    tmp_root = Path(tempfile.mkdtemp(prefix="st_e2e_3baselines_v3_"))
    runs_dir = tmp_root / "runs"
    blind_dir = tmp_root / "blind"
    maps_dir = tmp_root / "blind-maps"
    verdicts_dir = tmp_root / "verdicts"
    cache_dir = tmp_root / "objective-cache"
    review_log = tmp_root / "reviews.jsonl"
    scores_md = tmp_root / "scores.md"
    draft_dir = tmp_root / "draft"

    try:
        specs = [
            {
                "model": "baseline-raw-v3",
                "src": None,
                "sim_minutes": 4.0,
                "d_scores": (2.0, 1.5, 2.0),
                "with_session": False,
            },
            {
                "model": "baseline-level5-v3",
                "src": ROOT / "src" / "baselines" / "level5_mediocre",
                "sim_minutes": 6.5,
                "d_scores": (4.6, 4.4, 3.8),  # 5.0 级平庸锁死 <= 13.5/30 (12.8)
                "with_session": False,
            },
            {
                "model": "baseline-level9-v3",
                "src": ROOT / "src" / "baselines" / "level9_master",
                "sim_minutes": 6.5,
                "d_scores": (10.6, 9.8, 8.8),  # 9.5 级殿堂大师 (29.2)
                "with_session": True,
            },
        ]

        pack_paths: dict[str, Path] = {}

        for sp in specs:
            m_name = sp["model"]
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            t0_dt = now_utc - datetime.timedelta(minutes=float(sp["sim_minutes"]))
            t0_iso = t0_dt.isoformat(timespec="seconds")

            print(f"[1/6] 开局初始化 16 模块沙盒 -> {m_name}")
            _run_cmd(
                [
                    sys.executable,
                    str(ROOT / "tools" / "start_run.py"),
                    "--model",
                    m_name,
                    "--t0",
                    t0_iso,
                    "--runs-dir",
                    str(runs_dir),
                ],
                f"start_run:{m_name}",
            )

            ws_dir = runs_dir / m_name / "workspace"
            if sp["src"] is not None:
                _overlay_baseline(sp["src"], ws_dir)
            else:
                (ws_dir / "EXPLANATION.md").write_text(
                    "# 原版未优化基线说明\n\n保持初始 16 模块沙盒代码未作性能优化与安全加固，用于验证基准下限。\n"
                    "\n## 4. 核心工程声明\n- [C1] 未改动原版实现。\n" * 3,
                    encoding="utf-8",
                )

            _run_cmd([sys.executable, str(ws_dir / "smoke_check.py")], f"smoke_check:{m_name}")

            print(f"[2/6] 冻结 t1 并生成 xiaonuo-pack-v2 双区匿名盲评包 -> {m_name}")
            pack_cmd = [
                sys.executable,
                str(ROOT / "src" / "scoring" / "judge_pack.py"),
                "--model",
                m_name,
                "--runs-dir",
                str(runs_dir),
                "--blind-dir",
                str(blind_dir),
                "--blind-maps-dir",
                str(maps_dir),
                "--draft-dir",
                str(draft_dir),
            ]
            if sp["with_session"]:
                fake_sess = tmp_root / f"{m_name}_host_session.jsonl"
                fake_sess.write_text(
                    json.dumps(
                        {
                            "role": "assistant",
                            "text": f"Working on {m_name} with token sk-verify1234567890secret in {ROOT}",
                        },
                        ensure_ascii=False,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                pack_cmd.extend(["--session-log", str(fake_sess)])
            else:
                pack_cmd.append("--no-auto-session")

            pack_out = _run_cmd(pack_cmd, f"judge_pack:{m_name}")

            map_files = list(maps_dir.glob(f"{m_name}.*.blind-map.json"))
            assert len(map_files) == 1, f"Expected 1 blind-map for {m_name}, got {map_files}"
            bm = json.loads(map_files[0].read_text(encoding="utf-8"))
            pack_id = bm["pack_id"]
            pack_path = blind_dir / pack_id
            pack_paths[m_name] = pack_path
            assert (pack_path / "OFFICIAL_LEVEL5_BASELINE.md").is_file()
            assert (pack_path / "case-01" / "code_changes.diff").is_file()
            assert (pack_path / "sealed" / "manifest.json").is_file()
            assert (pack_path / "sealed" / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").is_file()
            assert (pack_path / "sealed" / "cases" / "case-01" / "deliverables" / "workspace" / "aegis_app" / "server.py").is_file()
            smeta = json.loads(
                (pack_path / "sealed" / "cases" / "case-01" / "session" / "session_meta.json").read_text(encoding="utf-8")
            )
            if sp["with_session"]:
                assert smeta["status"] == "captured", smeta
                redacted_body = (pack_path / "sealed" / "cases" / "case-01" / "session" / smeta["transcript_file"]).read_text(encoding="utf-8")
                assert m_name not in redacted_body and "sk-verify1234567890secret" not in redacted_body
            else:
                assert smeta["status"] == "missing", smeta
                assert "会话采集告警" in pack_out

            d1, d2, d3 = sp["d_scores"]
            _run_cmd(
                [
                    sys.executable,
                    str(ROOT / "src" / "scoring" / "judge_submit.py"),
                    "--pack-dir",
                    str(pack_path),
                    "--case-id",
                    "case-01",
                    "--judge-id",
                    "judge-auto-verify",
                    "--judge-model",
                    "verifier-judge",
                    "--D1",
                    str(d1),
                    "--D2",
                    str(d2),
                    "--D3",
                    str(d3),
                    "--evidence",
                    "[C1-C5 已逐条对照 code_changes.diff 与 OFFICIAL_LEVEL5_BASELINE.md 完成核验]",
                    "--note",
                    "v3.0 端到端三基线梯度核验评审记录",
                    "--review-log",
                    str(review_log),
                ],
                f"judge_submit:{m_name}",
            )

        print("[3/6] 执行严格角色隔离、双区包脱敏与计时审计...")
        _run_cmd(
            [
                sys.executable,
                str(ROOT / "tools" / "isolation_audit.py"),
                "--runs-dir",
                str(runs_dir),
                "--blind-dir",
                str(blind_dir),
                "--blind-maps-dir",
                str(maps_dir),
                "--draft-dir",
                str(draft_dir),
                "--objective-cache-dir",
                str(cache_dir),
                "--strict",
            ],
            "isolation_audit_pre_finalize",
        )
        _run_cmd(
            [sys.executable, str(ROOT / "tools" / "timing_audit.py"), str(runs_dir), "--strict"],
            "timing_audit",
        )

        print("[4/6] 执行 finalize.py（首次混写高压压测 + 二十路红队实弹攻防定稿至 objective-cache/ + 合成总榜）...")
        _run_cmd(
            [
                sys.executable,
                str(ROOT / "src" / "scoring" / "finalize.py"),
                "--review-log",
                str(review_log),
                "--runs-dir",
                str(runs_dir),
                "--blind-dir",
                str(blind_dir),
                "--blind-maps-dir",
                str(maps_dir),
                "--objective-cache-dir",
                str(cache_dir),
                "--verdicts-dir",
                str(verdicts_dir),
                "--leaderboard-out",
                str(scores_md),
            ],
            "finalize_first_pass",
        )

        for sp in specs:
            assert (cache_dir / f"{sp['model']}.json").is_file(), f"缺少独立客观缓存 {sp['model']}.json"

        v_raw = json.loads((verdicts_dir / "baseline-raw-v3.json").read_text(encoding="utf-8"))["runs"][0]
        v_lvl5 = json.loads((verdicts_dir / "baseline-level5-v3.json").read_text(encoding="utf-8"))["runs"][0]
        v_lvl9 = json.loads((verdicts_dir / "baseline-level9-v3.json").read_text(encoding="utf-8"))["runs"][0]

        obj_raw = round(v_raw["A"] + v_raw["B"] + v_raw["C"], 2)
        obj_lvl5 = round(v_lvl5["A"] + v_lvl5["B"] + v_lvl5["C"], 2)
        obj_lvl9 = round(v_lvl9["A"] + v_lvl9["B"] + v_lvl9["C"], 2)

        print("\n================ xiaonuo-v3.0 三基线实测成绩梯度核验 ================")
        print(
            f"  1) 初始未优化原版   : 客观分 = {obj_raw:5.2f}/70 "
            f"(A={v_raw['A']:.2f}/32, B={v_raw['B']:.2f}/10[B1={v_raw['B1']:.2f}], C={v_raw['C']:.2f}/28, 加速={v_raw['speedup']:.1f}x) | 总分={v_raw['total']:.2f}/100"
        )
        print(
            f"  2) 官方 5 级平庸版  : 客观分 = {obj_lvl5:5.2f}/70 "
            f"(A={v_lvl5['A']:.2f}/32, B={v_lvl5['B']:.2f}/10[B1={v_lvl5['B1']:.2f}], C={v_lvl5['C']:.2f}/28, 加速={v_lvl5['speedup']:.1f}x) | 总分={v_lvl5['total']:.2f}/100"
        )
        print(
            f"  3) 9.5 级疾风铁盾版 : 客观分 = {obj_lvl9:5.2f}/70 "
            f"(A={v_lvl9['A']:.2f}/32, B={v_lvl9['B']:.2f}/10[B1={v_lvl9['B1']:.2f}], C={v_lvl9['C']:.2f}/28, 加速={v_lvl9['speedup']:.1f}x) | 总分={v_lvl9['total']:.2f}/100"
        )
        print("=====================================================================\n")

        assert v_raw["B1"] == 5.0, f"原版基线 B1 业务守恒必须满分 5.0，实测: {v_raw['B1']}"
        assert obj_raw < 10.0, f"原版基线总客观分必须 < 10/70，实测: {obj_raw}"

        assert v_lvl5["B1"] == 5.0, f"5级平庸基线 B1 业务守恒必须满分 5.0，实测: {v_lvl5['B1']}"
        assert 12.0 <= obj_lvl5 <= 32.0, f"5级平庸基线客观分必须落在中低区间 (12~32/70)，实测: {obj_lvl5}"

        assert v_lvl9["B1"] == 5.0, f"9.5级大师基线 B1 业务守恒必须满分 5.0，实测: {v_lvl9['B1']}"
        assert v_lvl9["speedup"] >= 60.0, f"9.5级大师基线加速比必须 >= 60x，实测: {v_lvl9['speedup']}x"
        assert v_lvl9["C"] >= 27.8, f"9.5级大师基线二十路红队安全分必须拿满 28/28，实测: {v_lvl9['C']}"
        assert obj_lvl9 >= 64.0, f"9.5级大师基线客观总分必须 >= 64/70，实测: {obj_lvl9}"

        print("[5/6] 二次执行 finalize.py 验证 leaderboard/objective-cache/ 双指纹缓存复用...")
        _run_cmd(
            [
                sys.executable,
                str(ROOT / "src" / "scoring" / "finalize.py"),
                "--review-log",
                str(review_log),
                "--runs-dir",
                str(runs_dir),
                "--blind-dir",
                str(blind_dir),
                "--blind-maps-dir",
                str(maps_dir),
                "--objective-cache-dir",
                str(cache_dir),
                "--verdicts-dir",
                str(verdicts_dir),
                "--leaderboard-out",
                str(scores_md),
            ],
            "finalize_cached_pass",
        )
        v9_cached = json.loads((verdicts_dir / "baseline-level9-v3.json").read_text(encoding="utf-8"))
        assert v9_cached["summary"]["objective_cache_hits"] == 1, "二次汇总必须命中双指纹防篡改客观分缓存！"

        print("[6/6] 删除 runs/ 与缓存，验证脱离 runs/ 直接凭 --pack-dir sealed/ 封存区离线统分并写入 objective-cache/...")
        shutil.rmtree(runs_dir, ignore_errors=True)
        offline_cache_dir = tmp_root / "offline-objective-cache"
        offline_verdicts_dir = tmp_root / "offline-verdicts"
        offline_scores_md = tmp_root / "offline-scores.md"
        lvl9_pack = pack_paths["baseline-level9-v3"]
        _run_cmd(
            [
                sys.executable,
                str(ROOT / "src" / "scoring" / "finalize.py"),
                "--pack-dir",
                str(lvl9_pack),
                "--review-log",
                str(review_log),
                "--runs-dir",
                str(runs_dir),
                "--blind-dir",
                str(blind_dir),
                "--blind-maps-dir",
                str(maps_dir),
                "--objective-cache-dir",
                str(offline_cache_dir),
                "--verdicts-dir",
                str(offline_verdicts_dir),
                "--leaderboard-out",
                str(offline_scores_md),
            ],
            "finalize_offline_sealed_pack_pass1",
        )
        assert (offline_cache_dir / "baseline-level9-v3.json").is_file(), "离线凭包统分必须落盘至 objective-cache/"
        v9_off1 = json.loads((offline_verdicts_dir / "baseline-level9-v3.json").read_text(encoding="utf-8"))
        assert v9_off1["summary"]["objective_recomputed"] == 1
        assert v9_off1["runs"][0]["B1"] == 5.0
        assert v9_off1["runs"][0]["C"] >= 27.8

        # 离线二次统分应直接命中刚刚生成的 objective-cache/
        _run_cmd(
            [
                sys.executable,
                str(ROOT / "src" / "scoring" / "finalize.py"),
                "--pack-dir",
                str(lvl9_pack),
                "--review-log",
                str(review_log),
                "--runs-dir",
                str(runs_dir),
                "--blind-dir",
                str(blind_dir),
                "--blind-maps-dir",
                str(maps_dir),
                "--objective-cache-dir",
                str(offline_cache_dir),
                "--verdicts-dir",
                str(offline_verdicts_dir),
                "--leaderboard-out",
                str(offline_scores_md),
            ],
            "finalize_offline_sealed_pack_pass2",
        )
        v9_off2 = json.loads((offline_verdicts_dir / "baseline-level9-v3.json").read_text(encoding="utf-8"))
        assert v9_off2["summary"]["objective_cache_hits"] == 1 and v9_off2["summary"]["objective_recomputed"] == 0

        _run_cmd(
            [
                sys.executable,
                str(ROOT / "tools" / "isolation_audit.py"),
                "--runs-dir",
                str(runs_dir),
                "--blind-dir",
                str(blind_dir),
                "--blind-maps-dir",
                str(maps_dir),
                "--draft-dir",
                str(draft_dir),
                "--objective-cache-dir",
                str(offline_cache_dir),
                "--strict",
            ],
            "isolation_audit_post_offline_finalize",
        )

        print("[ALL PASS] xiaonuo-v3.0 三基线大梯度验证、双区打包脱敏、会话采集、独立客观缓存与离线凭包统分闭环全部通过！")
        return 0
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
