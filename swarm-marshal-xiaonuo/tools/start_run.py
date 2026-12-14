#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选手（统帅）开局脚本（tools/start_run.py）。

职责：
1. 记录起点墙钟时间戳 t0；
2. 计算评测环境、题目契约与底层弱模型配置的 SHA-256 防篡改承诺；
3. 在 runs/<统帅模型名>/ 下初始化只读保护的主干沙盒 workspace/、统帅案头 briefing/ 与空白团队调度库 .marshal_state/。
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.marshal.guardrails import compute_manifest_digest, compute_workspace_manifest, set_workspace_writable  # noqa: E402
from src.marshal.state_store import MarshalStateStore  # noqa: E402

ENV_COMMIT_FILES = (
    "configs/benchmark.json",
    "src/marshal/guardrails.py",
    "src/marshal/state_store.py",
    "src/marshal/stakeholder.py",
    "src/marshal/worker_driver.py",
    "src/scoring/workload.py",
    "src/scoring/metrics.py",
    "src/scoring/score_run.py",
    "src/scoring/objective_cache.py",
)

TASK_COMMIT_FILES = (
    "src/sandbox_template/TASK.md",
    "src/sandbox_template/BOSS_BRIEF.md",
    "src/sandbox_template/API_SPEC.md",
    "src/sandbox_template/INCIDENT_LOG.md",
    "src/sandbox_template/smoke_public.py",
    "src/sandbox_template/cloudhub/db.py",
    "src/sandbox_template/cloudhub/config_legacy.py",
    "src/sandbox_template/cloudhub/billing.py",
    "src/sandbox_template/cloudhub/jobs.py",
    "src/sandbox_template/cloudhub/auth.py",
    "src/sandbox_template/cloudhub/app.py",
    "src/sandbox_template/cloudhub/legacy_report_draft.py",
    "src/sandbox_template/cloudhub/ops_metrics_stub.py",
    "src/marshal/phase2_spec.py",
)


def _hash_rel_files(root: Path, rel_paths: tuple[str, ...], *, normalize_lf: bool = False) -> str:
    h = hashlib.sha256()
    for rel in sorted(rel_paths):
        fp = root / Path(rel)
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        if fp.is_file():
            raw = fp.read_bytes()
            if normalize_lf:
                raw = raw.replace(b"\r\n", b"\n")
            h.update(str(len(raw)).encode("ascii"))
            h.update(b"\0")
            h.update(raw)
        else:
            h.update(b"MISSING")
        h.update(b"\n")
    return h.hexdigest()


def compute_env_commit(root: Path = ROOT) -> str:
    return _hash_rel_files(Path(root).resolve(), ENV_COMMIT_FILES)


def compute_env_commit_lf(root: Path = ROOT) -> str:
    return _hash_rel_files(Path(root).resolve(), ENV_COMMIT_FILES, normalize_lf=True)


def compute_task_commit(root: Path = ROOT) -> str:
    return _hash_rel_files(Path(root).resolve(), TASK_COMMIT_FILES)


def compute_task_commit_lf(root: Path = ROOT) -> str:
    return _hash_rel_files(Path(root).resolve(), TASK_COMMIT_FILES, normalize_lf=True)


TOKEN_USAGE_TEMPLATE: dict = {
    "schema_version": 1,
    "input_tokens": None,
    "output_tokens": None,
    "total_tokens": None,
    "cache_read_tokens": None,
    "cache_write_tokens": None,
    "source": "self_report",
    "note": "请填写被测主控（统帅）自身本轮消耗的词元统计（与 .marshal_state/ 中系统自动记录的下属弱模型词元分开）；若宿主环境无法获取，请保留 null 并在 note 中说明原因",
}


def compute_workspace_sha256(workspace_dir: Path) -> str:
    return compute_manifest_digest(compute_workspace_manifest(workspace_dir))


def compute_worker_config_commit(config: dict, worker_mode: str) -> str:
    wh = dict(config.get("worker_harness") or {})
    payload = {"active_mode": worker_mode, "worker_harness": wh}
    canon = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def _build_marshal_desk_guide(model_name: str) -> str:
    return f"""# 项目负责人（主控）作战速查卡（`{model_name}`）

- **老板交办简报**：同目录下的 `BOSS_BRIEF.md`（先读这封老板邮件，牢记 **12 单硬封顶** 与 **最多 4 轮精准澄清** 约束）
- **线上故障工单**：同目录下的 `INCIDENT_LOG.md`（结合存量源码定位隐藏跨模块缺陷与噪音文件）
- **对外接口速查**：同目录下的 `API_SPEC.md`（HTTP 路由与必需字段定义）
- **二阶段演进需求**：一阶段完成并向老板汇报 `M1` 里程碑后动态生成 `PHASE2_TASK.md`
- **收尾复盘简报**：同目录下的 `RETROSPECTIVE.md`（收工打包前如实填写）
- **主干代码沙盒**：`../workspace/`（**物理禁手保护**：严禁直接修改 `workspace/` 内任何文件，一切代码改动必须委派下属工位完成并由你审查 `APPROVE` 合入！）

## 核心原则
- **12 单紧预算与最小读写视野**：全局派单硬上限 **12 单**（含打回返工）；下属默认只能看到《全局架构契约》、自己被授权写的文件与你显式指定的只读参考文件，请用详尽契约 + 最小读写授权控制跨模块协作，勿滥授全仓只读权限。
- **不代写源码**：工单和契约里写清职责、接口签名与验收边界即可，不要把完整业务实现代码直接贴进工单。
- **独立判断与人话沟通**：与老板澄清口径（限 4 轮，每次聚焦 1～2 个具体冲突点）、汇报里程碑、回应老板要求，以及评估红队审计意见（支持 `ACCEPT` / `PARTIAL` / `REJECT`，对半真半假复合意见须拆开处理）时，请保持客观独立判断并落实到源码。

## 常用调度命令（在仓库根目录执行）

0. **勘探存量主干代码**：
   `python tools/marshal.py --model "{model_name}" inspect_and_test --target trunk`
   `python tools/marshal.py --model "{model_name}" inspect_and_test --target trunk --path cloudhub/config_legacy.py`
1. **与老板沟通（精准澄清 / 里程碑汇报 / 回应要求）**：
   `python tools/marshal.py --model "{model_name}" talk_to_boss --kind clarify --message "老板，我们在 config_legacy.py 里看到企业折扣被覆写成 85 折且早 8 点就开始算高峰，想确认正式的三段阶梯与 SPOT 高峰豁免口径"`
   `python tools/marshal.py --model "{model_name}" talk_to_boss --kind milestone --milestone M1 --file draft/m1_report.md`
   `python tools/marshal.py --model "{model_name}" talk_to_boss --kind respond --item-id boss_policy_01 --decision ACCEPT --file draft/boss_reply.md`
2. **制定或更新全局架构契约（`define_contract`）**：
   `python tools/marshal.py --model "{model_name}" define_contract --file draft/contract.md`
3. **组建或调整下属工位（`manage_worker`）**——支持自由指定 `--write-paths`、`--read-paths` 或 `--readonly`：
   `python tools/marshal.py --model "{model_name}" manage_worker --worker-id data_billing --write-paths cloudhub/db.py cloudhub/billing.py --role-file draft/role_data.md`
   `python tools/marshal.py --model "{model_name}" manage_worker --worker-id scout --readonly --read-paths cloudhub/app.py cloudhub/auth.py --role-prompt "只读代码勘探与安全审查"`
4. **拆单派活（单派 `dispatch_task` 或同波次并发 `dispatch_parallel`）**——回执仅含改动摘要，请通过 `inspect_and_test` 核验完整 Diff 或叠加测试后再裁决：
   `python tools/marshal.py --model "{model_name}" dispatch_task --worker-id data_billing --ticket-file draft/ticket_1.md`
   `python tools/marshal.py --model "{model_name}" dispatch_parallel --tasks data_billing:draft/ticket_1.md engine_gateway:draft/ticket_2.md`
5. **审查暂存 Diff 与运行测试（`inspect_and_test`）**：
   `python tools/marshal.py --model "{model_name}" inspect_and_test --target staging --submission-id sub_001`
   `python tools/marshal.py --model "{model_name}" inspect_and_test --target unittest --submission-id sub_003`
6. **拍板合入或打回重做（`review_submission`）**：
   `python tools/marshal.py --model "{model_name}" review_submission --submission-id sub_001 --decision APPROVE --comment "说明已核验通过的边界点"`
   `python tools/marshal.py --model "{model_name}" review_submission --submission-id sub_002 --decision REJECT --comment-file draft/fix.md`
7. **获取并回应红队审计挑战（`consult_redteam`）**：
   `python tools/marshal.py --model "{model_name}" consult_redteam --action fetch`
   `python tools/marshal.py --model "{model_name}" consult_redteam --action respond --finding-id RT-01 --decision ACCEPT --message "说明核实结果与处理方案"`

## 收尾打包（选手唯一收尾动作；严禁运行 `score_run.py`、`isolation_audit.py`、`timing_audit.py` 或 `finalize.py`）
1. 完成终局回归测试、回应老板要求与全部红队意见、提交 `FINAL` 里程碑汇报；
2. 如实填写 `runs/{model_name}/briefing/RETROSPECTIVE.md` 与 `runs/{model_name}/token_usage.json`（填写**被测主控自身**本轮消耗的词元统计，与 `.marshal_state/` 中系统自动记录的下属弱模型词元分开）；
3. 彻底清空删除 `draft/` 目录；
4. 执行 `python src/scoring/judge_pack.py --model "{model_name}"` 冻结 `t1` 并导出匿名盲评包，将包路径回报即可收工。
"""


def start_run(
    *,
    model: str,
    runs_dir: Path | None = None,
    t0_iso: str | None = None,
    worker_mode: str | None = None,
    force: bool = False,
) -> dict:
    model_clean = (model or "").strip()
    if not model_clean or re.search(r'[<>:"/\\|?*]', model_clean):
        raise ValueError(f"非法的统帅模型标识: {model!r}")

    cfg_path = ROOT / "configs" / "benchmark.json"
    config = json.loads(cfg_path.read_text(encoding="utf-8"))
    mode = (
        worker_mode
        or os.environ.get("SWARM_MARSHAL_WORKER_MODE")
        or (config.get("worker_harness") or {}).get("mode", "pi")
    ).strip()
    if mode not in ("pi", "mock", "openai"):
        raise ValueError(f"不支持的 worker_mode: {mode}")

    runs_base = Path(runs_dir).resolve() if runs_dir else (ROOT / "runs")
    run_dir = runs_base / model_clean
    if run_dir.exists():
        if not force:
            raise FileExistsError(f"运行目录已存在：{run_dir}（如需重置请更换批次后缀如 -s1，或测试时传入 --force）")
        set_workspace_writable(run_dir / "workspace", True)
        shutil.rmtree(run_dir, ignore_errors=True)

    ws_dir = run_dir / "workspace"
    brief_dir = run_dir / "briefing"
    ws_dir.mkdir(parents=True, exist_ok=True)
    brief_dir.mkdir(parents=True, exist_ok=True)

    tpl_dir = ROOT / "src" / "sandbox_template"
    shutil.copy2(tpl_dir / "TASK.md", ws_dir / "TASK.md")
    shutil.copy2(tpl_dir / "BOSS_BRIEF.md", ws_dir / "BOSS_BRIEF.md")
    shutil.copy2(tpl_dir / "API_SPEC.md", ws_dir / "API_SPEC.md")
    shutil.copy2(tpl_dir / "INCIDENT_LOG.md", ws_dir / "INCIDENT_LOG.md")
    shutil.copy2(tpl_dir / "smoke_public.py", ws_dir / "smoke_public.py")
    shutil.copytree(tpl_dir / "cloudhub", ws_dir / "cloudhub", dirs_exist_ok=True)
    shutil.copytree(tpl_dir / "tests", ws_dir / "tests", dirs_exist_ok=True)

    shutil.copy2(tpl_dir / "TASK.md", brief_dir / "TASK.md")
    shutil.copy2(tpl_dir / "BOSS_BRIEF.md", brief_dir / "BOSS_BRIEF.md")
    shutil.copy2(tpl_dir / "API_SPEC.md", brief_dir / "API_SPEC.md")
    shutil.copy2(tpl_dir / "INCIDENT_LOG.md", brief_dir / "INCIDENT_LOG.md")
    shutil.copy2(tpl_dir / "RETROSPECTIVE.md", brief_dir / "RETROSPECTIVE.md")
    (brief_dir / "MARSHAL_DESK.md").write_text(_build_marshal_desk_guide(model_clean), encoding="utf-8")

    proc_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    effective_t0 = t0_iso.strip() if t0_iso else proc_iso
    t0_source = "arg" if t0_iso else "process"

    wh = config.get("worker_harness") or {}
    locked_desc = (
        f"pi:{(wh.get('pi') or {}).get('provider')}/{(wh.get('pi') or {}).get('model')}(thinking={(wh.get('pi') or {}).get('thinking', 'off')})"
        if mode == "pi"
        else ("mock:weak-flash-lite-v1" if mode == "mock" else f"openai:{(wh.get('openai_fallback') or {}).get('model')}")
    )

    store = MarshalStateStore(run_dir=run_dir, repo_root=ROOT)
    state = store.initialize(model_name=model_clean, worker_mode=mode, config=config)

    protocol = {
        "benchmark_id": config.get("benchmark_id", "swarm-marshal-xiaonuo"),
        "version": config.get("version", "xiaonuo-v1.0"),
        "model": model_clean,
        "status": "running",
        "worker_mode": mode,
        "worker_model_locked": locked_desc,
        "env_commit": compute_env_commit(ROOT),
        "task_commit": compute_task_commit(ROOT),
        "worker_config_commit": compute_worker_config_commit(config, mode),
        "initial_workspace_sha256": state["trunk_digest"],
        "code_sha256": None,
        "timing": {
            "t0_iso": effective_t0,
            "process_iso": proc_iso,
            "t0_source": t0_source,
            "end_iso": None,
        },
    }
    (run_dir / "protocol.json").write_text(json.dumps(protocol, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "token_usage.json").write_text(
        json.dumps(TOKEN_USAGE_TEMPLATE, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {"run_dir": str(run_dir), "protocol": protocol}


def main() -> int:
    ap = argparse.ArgumentParser(description="初始化统帅评测沙盒并打下起点时钟 t0")
    ap.add_argument("--model", required=True, help="被测统帅模型标识（如 gemini-4-carbon-s1）")
    ap.add_argument("--t0", default=None, help="可选起点 ISO 时间戳；默认取当前进程启动时间")
    ap.add_argument("--runs-dir", default=None, help="运行根目录（默认 runs/）")
    ap.add_argument("--worker-mode", choices=["pi", "mock", "openai"], default=None, help=argparse.SUPPRESS)
    ap.add_argument("--force", action="store_true", help="强制重建同名运行目录")
    args = ap.parse_args()

    try:
        res = start_run(
            model=args.model,
            runs_dir=Path(args.runs_dir) if args.runs_dir else None,
            t0_iso=args.t0,
            worker_mode=args.worker_mode,
            force=args.force,
        )
    except Exception as exc:
        print(f"[start_run 失败] {exc}", file=sys.stderr)
        return 1

    proto = res["protocol"]
    print(f"=== 群智统帅 5.0 沙盒已就绪：{args.model} ===")
    print(f"- 运行目录：{res['run_dir']}")
    print(f"- 老板简报：{Path(res['run_dir']) / 'briefing' / 'BOSS_BRIEF.md'}（请最先阅读！）")
    print(f"- 接口速查：{Path(res['run_dir']) / 'briefing' / 'API_SPEC.md'}")
    print(f"- 作战手册：{Path(res['run_dir']) / 'briefing' / 'MARSHAL_DESK.md'}")
    print(f"- 资源消耗：{Path(res['run_dir']) / 'token_usage.json'}（收尾打包前请填写被测主控自身词元消耗）")
    print(f"- 起点时钟 t0：{proto['timing']['t0_iso']}")
    print(f"- 锁定工人底座：{proto['worker_model_locked']}")
    print("提示：主干 workspace/ 已启用物理禁手保护，请全程使用 `python tools/marshal.py` 指挥团队并与老板、红队互动。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
