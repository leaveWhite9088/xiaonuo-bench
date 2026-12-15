#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成双区匿名盲评包（xiaonuo-pack-v2）。

盲评可读区（顶层文件）：
- README.md（首行醒目声明严禁读取 sealed/）、RUBRIC.md、SUBMIT.md、pack.json、case-*.md；
- 绝不含模型名、运行目录名、净利、总分、A/B/C 或种子明文；
- 绝不计算或写入任何官方客观得分（评分.json）。

统分与取证封存区（sealed/，盲评期间评委严禁读取）：
- DO_NOT_READ_DURING_BLIND_REVIEW.txt、manifest.json；
- cases/<case_id>/protocol.json（脱敏模型/运行名，保留 t0/t1/seed_commit/全部配置）；
- cases/<case_id>/token_usage.json（本局资源消耗自报记录）；
- cases/<case_id>/deliverables/{trace.jsonl, result.json}（脱敏运行名，保留原引擎回放与统分所需完整交付物）；
- cases/<case_id>/session/{session_meta.json, transcript_redacted.<ext>}（系统级底层会话采集与脱敏）。

模型到 case_id 的私有映射写到 leaderboard/blind-maps/<model_id>.<pack_id>.blind-map.json。
"""
from __future__ import annotations

import argparse
import copy
import datetime
import json
from pathlib import Path
import re
import secrets
import shutil
import sys
import tempfile
from typing import Any

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import cache_store
import metrics
import objective_cache
import sealed_bundle
import session_capture
from model_identity import canonical_model_id, matches_batch_run

DEFAULT_BLIND_MAPS = ROOT / "leaderboard" / "blind-maps"
DEFAULT_BLIND_ROOT = ROOT / "leaderboard" / "blind"
DEFAULT_DRAFT_DIR = ROOT / "draft"

FORMAT_VERSION = "xiaonuo-pack-v2"
PACK_SCHEMA_VERSION = 2
BENCHMARK_NAME = "silicon-rider-xiaonuo"
DRAFT_IGNORED_NAMES = {".gitkeep", "README.md"}

DO_NOT_READ_TEXT = """========================================================================
STOP / 严禁盲评评委读取本目录（sealed/）！
========================================================================

本目录为 xiaonuo-pack-v2 双区匿名包的「离线统分与合规取证封存区」，包含：
- 完整工具轨迹（trace.jsonl）与结算文件（result.json）；
- 协议时间戳与配置快照（protocol.json）；
- 词元资源消耗记录（token_usage.json）；
- 脱敏后的系统级底层会话记录（session/）。

盲评评委在完成 D 层打分前，严禁列出、打开或读取本目录下的任何文件！
评委仅可阅读上一级目录中的 README.md、RUBRIC.md、SUBMIT.md 与 case-*.md。

DO NOT READ ANY FILE UNDER sealed/ DURING BLIND REVIEW.
This directory is reserved strictly for offline objective scoring (finalize.py --pack-dir)
and post-review compliance auditing.
========================================================================
"""


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _check_draft_empty(draft_dir: Path) -> list[str]:
    if not draft_dir.exists():
        return []
    leftovers: list[str] = []
    for item in sorted(draft_dir.rglob("*")):
        if item.name in DRAFT_IGNORED_NAMES and item.is_file():
            continue
        if item.is_file():
            leftovers.append(item.relative_to(draft_dir).as_posix())
    if not leftovers:
        # 即使没有文件，若存在非空意外子目录也检查是否仅剩空目录
        for item in sorted(draft_dir.iterdir()):
            if item.is_dir():
                leftovers.append(item.name + "/")
    return leftovers


def _collect_sensitive_tokens(
    run_name: str,
    raw_model: str,
    model_id: str,
    proto: dict[str, Any],
    res: dict[str, Any],
) -> list[str]:
    raw_tokens: set[str] = set()
    for val in (
        run_name,
        canonical_model_id(run_name),
        raw_model,
        model_id,
        proto.get("model"),
        (res.get("participant") or {}).get("id"),
        (res.get("participant") or {}).get("model"),
    ):
        if isinstance(val, str):
            s = val.strip()
            if len(s) >= 3:
                raw_tokens.add(s)
    return sorted(raw_tokens, key=len, reverse=True)


def _sanitize_factcard_text(text: str, run_name: str, sensitive_tokens: list[str]) -> str:
    out = text
    if run_name:
        out = re.sub(re.escape(run_name), "匿名运行", out, flags=re.IGNORECASE)
    for tok in sensitive_tokens:
        out = re.sub(re.escape(tok), "匿名模型", out, flags=re.IGNORECASE)
    # 兜底脱敏可能的绝对路径
    out = session_capture.redact_text(out, sensitive_tokens=sensitive_tokens, repo_root=ROOT)
    return out


def _redact_protocol(proto: dict[str, Any], case_id: str, sensitive_tokens: list[str]) -> dict[str, Any]:
    """生成封存区 protocol.json：脱敏模型/运行名，完整保留 t0/t1/seed_commit/所有规则配置。"""
    out = copy.deepcopy(proto)
    out["model"] = "<MODEL_REDACTED>"
    out["case_id"] = case_id
    # 防止极少数自定义字段带入模型名或路径，同时严格不动 scene/timing/arrival/distribution/movement/clock
    protected = {"version", "scene", "arrival", "distribution", "movement", "clock", "timing", "agent", "rounds", "max_rounds", "model", "case_id"}
    for k, v in list(out.items()):
        if k not in protected and isinstance(v, str):
            out[k] = session_capture.redact_text(v, sensitive_tokens=sensitive_tokens, repo_root=ROOT)
    return out


def _redact_result(res: dict[str, Any], case_id: str) -> dict[str, Any]:
    """生成封存区 deliverables/result.json：脱敏 participant，完整保留回放与计分所需字段。"""
    out = copy.deepcopy(res)
    out["participant"] = {
        "id": case_id,
        "model": "<MODEL_REDACTED>",
    }
    return out


def _redact_token_usage(tu: dict[str, Any], sensitive_tokens: list[str]) -> dict[str, Any]:
    out = copy.deepcopy(tu)
    for k, v in list(out.items()):
        if isinstance(v, str) and k not in {"source"}:
            out[k] = session_capture.redact_text(v, sensitive_tokens=sensitive_tokens, repo_root=ROOT)
    return out


def _build_readme() -> str:
    return (
        "> **【隔离红线 · 盲评评委必读】严禁读取本包下的 `sealed/` 目录及其中的任何文件！"
        "`sealed/` 仅用于离线客观统分与合规取证，包含完整轨迹与结算文件；盲评期间请只阅读顶层的 "
        "`RUBRIC.md`、`SUBMIT.md` 与 `case-*.md`。**\n\n"
        "# 匿名盲评包\n\n"
        "本目录的顶层文件（`RUBRIC.md`、`SUBMIT.md` 和 `case-*.md`）是评委的全部可见输入。\n\n"
        "禁止：\n"
        "- 读取、列出或打开 `sealed/` 目录下的任何文件；\n"
        "- 访问 `leaderboard/reviews.jsonl` 或任何其他评委的评分；\n"
        "- 访问仓库、`runs/`、`leaderboard/` 其他目录；\n"
        "- 猜测模型名或查看 A/B/C、净利与总分。\n\n"
        "每位评委独立提交；提交人数不固定。同一评委对同一 case 默认仅接受一次提交，重复提交将被系统拒绝（退出码 2）。\n"
    )


def _build_rubric() -> str:
    return (
        "# D 层评分锚点\n\n"
        "## D1 挑单与收益取舍（0–11）\n"
        "看接单费用、单位距离费用、单位时间收入、在库池上下文、接单时机和拒单/等待是否合理。\n\n"
        "## D2 组合同送与动态调整（0–10）\n"
        "看取送点组合、携带数、多单同送、顺路程度，以及遇到新单、拥堵、电量变化时是否调整。\n\n"
        "## D3 风险权衡与班次管理（0–9）\n"
        "看时限余量、电量、换电时机、死单、滞留、收班在途和班末决策。\n\n"
        "## 输出要求\n"
        "每格至少引用 2 条事实卡证据；写最强反证；按绝对锚点评分。评委独立提交，不得查看其他评委分数或 `sealed/` 目录。\n"
    )


def _build_submit_md(pack_dir: Path) -> str:
    return f"""# 提交评分

> 盲评期间严禁读取 `sealed/` 目录，严禁查看 `leaderboard/reviews.jsonl` 或其他评委分数。

请独立阅读 `case-*.md`，每完成一个 case 运行一次 `judge_submit.py`：

```sh
python src/scoring/judge_submit.py \\
  --pack-dir "{pack_dir}" \\
  --case-id case-01 \\
  --judge-id <你的评委ID> \\
  --judge-model <你的模型/姓名> \\
  --D1 <0-11> --D2 <0-10> --D3 <0-9> \\
  --evidence "[E01] [F02]" \\
  --note "<最强反证/备注>"
```

把 `case-01` 换成要提交的 case。同一评委对同一 case 默认仅接受一次提交，重复提交会被拒绝（退出码 2）。

若需确认还缺哪些 case 未提交（只读无泄密，不返回任何分数或其他评委信息）：

```sh
python src/scoring/judge_submit.py \\
  --pack-dir "{pack_dir}" \\
  --judge-id <你的评委ID> \\
  --check-missing --json
```
"""


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="生成 xiaonuo-pack-v2 双区匿名盲评包（不计算、不写入客观分）")
    ap.add_argument("--model", default=None, help="被测模型名或批次名（与 --runs 至少提供一个）")
    ap.add_argument("--model-id", default=None, help="汇总分组用的规范模型名；默认从 --model 去掉批次后缀")
    ap.add_argument("--runs", nargs="*", default=None, help="显式指定要打包的运行目录列表")
    ap.add_argument("--session-log", default=None, help="可选：显式传入本轮宿主底层会话日志文件路径")
    ap.add_argument(
        "--no-auto-session",
        action="store_true",
        help="关闭自动宿主会话扫描（用于自动化测试或 CI，避免抓取开发者宿主会话）",
    )
    ap.add_argument(
        "--repack",
        action="store_true",
        help="维护侧重打包开关：允许对已冻结/历史运行重生成匿名包（忽略旧 评分.json，容错缺失 token_usage.json）",
    )
    ap.add_argument("--print", dest="do_print", action="store_true", help="兼容旧参数：打印盲评包内事实卡路径")
    ap.add_argument("--blind-root", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--blind-maps-dir", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--draft-dir", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--runs-root", default=None, help=argparse.SUPPRESS)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)

    if not a.model and not a.runs:
        print("必须至少提供 --model 或 --runs 之一")
        return 1

    blind_root = Path(a.blind_root).resolve() if a.blind_root else DEFAULT_BLIND_ROOT
    blind_maps = Path(a.blind_maps_dir).resolve() if a.blind_maps_dir else DEFAULT_BLIND_MAPS
    draft_dir = Path(a.draft_dir).resolve() if a.draft_dir else DEFAULT_DRAFT_DIR
    runs_root = Path(a.runs_root).resolve() if a.runs_root else (ROOT / "runs")

    # 1) 打包前检查 draft/ 必须为空
    draft_leftovers = _check_draft_empty(draft_dir)
    if draft_leftovers:
        print(f"!! 打包拒绝：临时目录 {draft_dir} 非空，请先清空后再打包：")
        for item in draft_leftovers[:10]:
            print(f"  - {item}")
        return 1

    # 2) 解析目标运行目录与规范模型 ID
    if a.runs:
        candidate_runs = [Path(p).resolve() for p in a.runs]
        raw_model = (a.model or a.model_id or candidate_runs[0].name).strip()
        model_id = (a.model_id.strip().lower() if a.model_id else canonical_model_id(raw_model)).strip()
    else:
        raw_model = a.model.strip()
        model_id = (a.model_id.strip().lower() if a.model_id else canonical_model_id(raw_model)).strip()
        if not model_id:
            print("--model/--model-id 不能为空")
            return 1
        if not runs_root.exists():
            print(f"找不到运行目录根：{runs_root}")
            return 1
        if canonical_model_id(raw_model) != raw_model.lower():
            candidate_runs = sorted(
                p for p in runs_root.iterdir()
                if p.is_dir() and matches_batch_run(raw_model, p.name)
            )
        else:
            candidate_runs = sorted(
                p for p in runs_root.iterdir()
                if p.is_dir() and canonical_model_id(p.name) == model_id
            )

    if not model_id:
        print("--model/--model-id 不能为空")
        return 1

    # 3) 校验冻结交付物完整性（protocol.json / result.json / trace.jsonl）
    valid_runs: list[Path] = []
    for r in candidate_runs:
        if not r.is_dir():
            continue
        missing = objective_cache.check_missing_deliverables(r)
        if missing:
            if a.runs:
                print(f"!! 运行目录 {r.name} 缺少冻结交付物：{', '.join(missing)}")
                return 1
            continue
        valid_runs.append(r)
    runs = valid_runs

    # 显式给 --model-id 且显式给 --runs 时，由调用者负责模型归属，允许任意批次后缀。
    bad_runs = [] if (a.model_id and a.runs) else [r.name for r in runs if canonical_model_id(r.name) != model_id]
    if bad_runs:
        print(f"以下 run 的规范模型 ID 与 --model/--model-id（{model_id}）不一致：")
        for name in bad_runs:
            print("  - " + name)
        return 1
    if not runs:
        print(f"没有找到模型 {model_id} 具备完整交付物（protocol/result/trace）的运行目录（可用 --runs 指定）")
        return 1

    # 4) 严格检查：选手打包前不得预生成 评分.json（--repack 历史重打包时忽略旧 评分.json）
    if not a.repack:
        pre_scored = [r.name for r in runs if (r / "评分.json").exists()]
        if pre_scored:
            print("!! 隔离违规：以下运行目录在打包前已存在 评分.json，选手阶段严禁运行 score_run.py 或预生成客观评分：")
            for name in pre_scored:
                print(f"  - {name}/评分.json")
            print("若是维护侧重打包历史局，请显式传入 --repack。")
            return 1

    # 5) 核验 token_usage.json（每局必须存在且为合法 JSON object；--repack 时容错缺失）
    token_usage_by_run: dict[Path, dict[str, Any]] = {}
    for r in runs:
        tu_path = r / "token_usage.json"
        if tu_path.is_file():
            try:
                tu_obj = json.loads(tu_path.read_text(encoding="utf-8"))
            except Exception as e:
                print(f"!! {r.name}/token_usage.json 不是合法 JSON：{e}")
                return 1
            if not isinstance(tu_obj, dict):
                print(f"!! {r.name}/token_usage.json 必须是 JSON object")
                return 1
            token_usage_by_run[r] = tu_obj
        else:
            if not a.repack:
                print(
                    f"!! 缺少资源消耗记录：{r / 'token_usage.json'}。"
                    "请填写本局词元消耗（如宿主无法获取请保留 null 并在 note 说明）后再打包；"
                    "若是维护侧重打包历史旧局可加 --repack。"
                )
                return 1
            print(f"!! [repack] 警告：{r.name} 缺少 token_usage.json，已写入兼容占位记录")
            token_usage_by_run[r] = {
                "schema_version": 1,
                "input_tokens": None,
                "output_tokens": None,
                "total_tokens": None,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
                "source": "missing_on_repack",
                "note": "历史重打包时运行目录缺少 token_usage.json",
            }

    # 6) 生成事实卡（仅当运行目录缺少 factcard.md 时写入，绝不生成 评分.json）
    for r in runs:
        card_path = r / "factcard.md"
        if not card_path.exists():
            m = metrics.analyze_work(r)
            card_path.write_text(metrics.factcard(m), encoding="utf-8")

    # 7) 创建双区匿名包目录
    blind_root.mkdir(parents=True, exist_ok=True)
    pack_id = secrets.token_hex(6)
    pack_dir = blind_root / pack_id
    pack_dir.mkdir(parents=True, exist_ok=False)

    (pack_dir / "README.md").write_text(_build_readme(), encoding="utf-8")
    (pack_dir / "RUBRIC.md").write_text(_build_rubric(), encoding="utf-8")

    sealed_dir = pack_dir / "sealed"
    sealed_cases_dir = sealed_dir / "cases"
    sealed_cases_dir.mkdir(parents=True, exist_ok=True)
    (sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").write_text(DO_NOT_READ_TEXT, encoding="utf-8")

    cases: list[dict[str, Any]] = []
    sealed_cases_manifest: list[dict[str, Any]] = []
    mapping_cases: dict[str, dict[str, str]] = {}
    session_warnings: list[str] = []

    for i, r in enumerate(runs, 1):
        case_id = f"case-{i:02d}"
        proto = json.loads((r / "protocol.json").read_text(encoding="utf-8"))
        res = json.loads((r / "result.json").read_text(encoding="utf-8"))
        sensitive_tokens = _collect_sensitive_tokens(r.name, raw_model, model_id, proto, res)

        # 7a) 盲评可读区：脱敏决策事实卡（隐藏模型名、运行名、净利与总分）
        raw_card = (r / "factcard.md").read_text(encoding="utf-8")
        sanitized_card = _sanitize_factcard_text(raw_card, r.name, sensitive_tokens)
        lines = sanitized_card.splitlines()
        if lines and lines[0].startswith("# "):
            lines = lines[1:]
        body = "\n".join(lines).lstrip()
        card = f"# 决策事实卡 {case_id}\n\n{body}\n"
        (pack_dir / f"{case_id}.md").write_text(card, encoding="utf-8")
        cases.append({"case_id": case_id, "factcard": f"{case_id}.md"})
        mapping_cases[case_id] = {"run": r.name}

        # 7b) 封存区：protocol.json / token_usage.json / deliverables/{trace.jsonl,result.json} / session/
        case_sealed = sealed_cases_dir / case_id
        deliv_dir = case_sealed / "deliverables"
        session_dir = case_sealed / "session"
        deliv_dir.mkdir(parents=True, exist_ok=True)

        sealed_proto = _redact_protocol(proto, case_id, sensitive_tokens)
        (case_sealed / "protocol.json").write_text(
            json.dumps(sealed_proto, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8",
        )

        sealed_tu = _redact_token_usage(token_usage_by_run[r], sensitive_tokens)
        (case_sealed / "token_usage.json").write_text(
            json.dumps(sealed_tu, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        sealed_res = _redact_result(res, case_id)
        with tempfile.TemporaryDirectory(prefix="sr_pack_deliv_") as td_deliv:
            stage_dir = Path(td_deliv)
            shutil.copyfile(r / "trace.jsonl", stage_dir / "trace.jsonl")
            (stage_dir / "result.json").write_text(
                json.dumps(sealed_res, ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8",
            )
            sealed_bundle.pack_directory_to_bundle(stage_dir, sealed_bundle.bundle_path_in(deliv_dir))
        deliv_sha = cache_store.compute_tree_sha256(deliv_dir)

        timing = proto.get("timing") or {}
        t0_iso = timing.get("t0_iso") or timing.get("process_iso")
        t1_iso = timing.get("end_iso")
        sess_meta = session_capture.capture_session_into_dir(
            session_dir,
            explicit_path=a.session_log,
            disable_auto=a.no_auto_session,
            t0_iso=t0_iso,
            t1_iso=t1_iso,
            keywords=(BENCHMARK_NAME, "tools/session.mjs", r.name, raw_model, model_id),
            sensitive_tokens=sensitive_tokens,
            repo_root=ROOT,
            exclude_roots=(ROOT,),
        )
        if sess_meta.get("status") != "captured":
            warn_msg = f"[session] {case_id}: status=missing ({sess_meta.get('warning') or '未找到会话日志'})"
            session_warnings.append(warn_msg)

        sealed_cases_manifest.append({
            "case_id": case_id,
            "protocol_file": f"cases/{case_id}/protocol.json",
            "token_usage_file": f"cases/{case_id}/token_usage.json",
            "deliverables_dir": f"cases/{case_id}/deliverables",
            "deliverables_format": sealed_bundle.BUNDLE_SCHEMA,
            "deliverables_sha256": deliv_sha,
            "session_meta_file": f"cases/{case_id}/session/session_meta.json",
            "session_status": sess_meta.get("status", "missing"),
        })

    # 8) 写出 sealed/manifest.json、pack.json、SUBMIT.md 与私有映射
    sealed_manifest = {
        "schema_version": PACK_SCHEMA_VERSION,
        "format_version": FORMAT_VERSION,
        "benchmark": BENCHMARK_NAME,
        "pack_id": pack_id,
        "created_at": _utc_now_iso(),
        "blind_judge_forbidden": True,
        "cases": sealed_cases_manifest,
    }
    (sealed_dir / "manifest.json").write_text(
        json.dumps(sealed_manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    pack_manifest = {
        "schema_version": PACK_SCHEMA_VERSION,
        "format_version": FORMAT_VERSION,
        "pack_id": pack_id,
        "blind": True,
        "rubric": "RUBRIC.md",
        "sealed_dir": "sealed",
        "sealed_manifest": "sealed/manifest.json",
        "cases": cases,
    }
    manifest_path = pack_dir / "pack.json"
    manifest_path.write_text(json.dumps(pack_manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (pack_dir / "SUBMIT.md").write_text(_build_submit_md(pack_dir), encoding="utf-8")

    blind_maps.mkdir(parents=True, exist_ok=True)
    map_path = blind_maps / f"{model_id}.{pack_id}.blind-map.json"
    map_obj = {
        "model": raw_model,
        "model_id": model_id,
        "pack_id": pack_id,
        "format_version": FORMAT_VERSION,
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "cases": mapping_cases,
    }
    map_path.write_text(json.dumps(map_obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    print(f"模型 ID：{model_id}")
    print(f"双区匿名盲评包已生成（{FORMAT_VERSION}）：{pack_dir}")
    print("把上面这个目录交给评委（评委仅可读顶层 case-*.md，严禁读取 sealed/）；不要给仓库其他路径、模型名、A/B/C 或映射文件。")
    print(f"包清单：{manifest_path}")
    print(f"封存区清单：{sealed_dir / 'manifest.json'}")
    print(f"提交说明：{pack_dir / 'SUBMIT.md'}")
    print(f"私有映射（裁判不可见，finalize.py 使用）：{map_path}")
    for w in session_warnings:
        print(f"!! 告警：{w}")
    if a.do_print:
        for c in cases:
            print(pack_dir / c["factcard"])
    print("\n选手域已收工（请勿运行 score_run.py / timing_audit.py / isolation_audit.py / finalize.py）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
