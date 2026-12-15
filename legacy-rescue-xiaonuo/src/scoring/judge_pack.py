#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一步收尾与双区匿名盲评包生成器（xiaonuo-pack-v2）。

职责：
1. 选手域唯一收尾命令：若运行局尚未冻结，自动调用 finish_rescue 冻结 t1、拷贝 delivery/、校验变更文件 mtime；
2. 打包前严格校验：draft/ 为空、未预生成 评分.json、token_usage.json 存在且合法；
3. 打包阶段彻底禁止运行任何客观评分探针（不调用 eval_suite.py / code_audit.py / score_delivery.py）；
4. 输出标准双区匿名包 leaderboard/blind/<pack_id>/：
   - 盲评可读区：README.md（兼兼容 JUDGE_README.md）、RUBRIC.md、SUBMIT.md、pack.json、
     case-XX.md（脱敏排查说明 + 变更文件清单 + 定性门禁摘要，零客观分/零通过数/零耗时）、
     case-XX.diff（纯模板对照脱敏 diff）、case-XX_code/（脱敏变更源码文件）；
   - sealed/ 封存区（盲评期间评委严禁读取）：DO_NOT_READ_DURING_BLIND_REVIEW.txt、manifest.json、
     cases/case-XX/{protocol.json, token_usage.json, deliverables/, session/}。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import difflib
import hashlib
import json
from pathlib import Path
import random
import re
import shutil
import sys
import tempfile
import uuid
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(ROOT / "src" / "cli") not in sys.path:
    sys.path.insert(0, str(ROOT / "src" / "cli"))

import finish_rescue as finish_mod  # noqa: E402
from model_identity import canonical_model_id  # noqa: E402
import sealed_bundle  # noqa: E402
from session_capture import SECRET_PATTERNS, capture_session_into_dir  # noqa: E402

TEMPLATE_DIR = ROOT / "src" / "legacy_template"
RUNS_DIR = ROOT / "runs"
DRAFT_DIR = ROOT / "draft"
BLIND_DIR = ROOT / "leaderboard" / "blind"
BLIND_MAPS_DIR = ROOT / "leaderboard" / "blind-maps"

FORMAT_VERSION = "xiaonuo-pack-v2"
IGNORE_REL_PREFIXES = ("data/", "logs/", "__pycache__/", ".pytest_cache/", ".rescue_session")
IGNORE_EXACT = {"事故排查与处置说明.md", "data/yunce_billing.db"}
BINARY_SUFFIXES = (".pyc", ".db", ".sqlite", ".sqlite3", ".png", ".jpg", ".jpeg", ".gif", ".zip", ".gz", ".pdf", ".woff", ".woff2")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sanitize_text(text: str, sensitive_tokens: set[str], repo_root: Path = ROOT) -> str:
    """脱敏模型名、运行目录名、宿主绝对路径与密钥（不误伤源码中的普通标识符）。"""
    out = text
    home_str = str(Path.home())
    path_replacements = [
        (str(repo_root.resolve()).replace("\\", "\\\\"), "<REPO_ROOT>"),
        (str(repo_root.resolve()), "<REPO_ROOT>"),
        (str(repo_root.resolve()).replace("\\", "/"), "<REPO_ROOT>"),
        (home_str.replace("\\", "\\\\"), "<HOME>"),
        (home_str, "<HOME>"),
        (home_str.replace("\\", "/"), "<HOME>"),
    ]
    for src, dst in sorted(path_replacements, key=lambda kv: len(kv[0]), reverse=True):
        if src and len(src) >= 4:
            out = re.sub(re.escape(src), dst, out, flags=re.IGNORECASE)

    out = re.sub(r"[A-Za-z]:\\\\Users\\\\[^\\/\s\"'<>]+", "<HOME>", out)
    out = re.sub(r"[A-Za-z]:\\Users\\[^\\/\s\"'<>]+", "<HOME>", out)
    out = re.sub(r"[A-Za-z]:/Users/[^\\/\s\"'<>]+", "<HOME>", out)
    out = re.sub(r"/(?:Users|home)/[^/\s\"'<>]+", "<HOME>", out)

    for tok in sorted((str(t).strip() for t in sensitive_tokens if str(t).strip() and len(str(t).strip()) >= 3), key=len, reverse=True):
        out = re.sub(re.escape(tok), "<MODEL_REDACTED>", out, flags=re.IGNORECASE)

    for pat in SECRET_PATTERNS:
        if pat.groups:
            out = pat.sub(r"\1<SECRET_REDACTED>", out)
        else:
            out = pat.sub("<SECRET_REDACTED>", out)

    return out


def _iter_template_or_delivery_text_files(base: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    if not base.is_dir():
        return files
    for p in sorted(base.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(base).as_posix()
        if rel in IGNORE_EXACT or any(rel.startswith(pref) for pref in IGNORE_REL_PREFIXES):
            continue
        if rel.lower().endswith(BINARY_SUFFIXES):
            continue
        files[rel] = p
    return files


def _compute_pure_diff_and_changed_files(
    delivery_dir: Path,
    redact_tokens: set[str],
) -> tuple[str, list[dict[str, Any]], dict[str, str]]:
    """纯模板对照源码差分（零探针、零突变测试、零死代码评分剧透）。

    返回: (sanitized_diff_text, changed_files_summary, sanitized_changed_code_map)
    """
    tmpl_files = _iter_template_or_delivery_text_files(TEMPLATE_DIR)
    deliv_files = _iter_template_or_delivery_text_files(delivery_dir)
    all_rels = sorted(set(tmpl_files.keys()) | set(deliv_files.keys()))

    diff_chunks: list[str] = []
    changed_summary: list[dict[str, Any]] = []
    changed_code_contents: dict[str, str] = {}

    for rel in all_rels:
        old_text = tmpl_files[rel].read_text(encoding="utf-8", errors="replace") if rel in tmpl_files else None
        new_text = deliv_files[rel].read_text(encoding="utf-8", errors="replace") if rel in deliv_files else None
        old_lines = old_text.splitlines() if old_text is not None else []
        new_lines = new_text.splitlines() if new_text is not None else []
        if old_lines == new_lines:
            continue

        if old_text is None:
            change_type = "added"
        elif new_text is None:
            change_type = "deleted"
        else:
            change_type = "modified"

        diff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                lineterm="",
            )
        )
        added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++") and ln[1:].strip())
        removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---") and ln[1:].strip())

        changed_summary.append(
            {
                "file": rel,
                "change_type": change_type,
                "added": added,
                "removed": removed,
            }
        )
        diff_chunks.extend(diff_lines)
        diff_chunks.append("")

        if new_text is not None:
            changed_code_contents[rel] = _sanitize_text(new_text, redact_tokens)

    raw_diff = "\n".join(diff_chunks).strip() + ("\n" if diff_chunks else "")
    return _sanitize_text(raw_diff, redact_tokens), changed_summary, changed_code_contents


def _extract_anonymized_round_trace(run_dir: Path, redact_tokens: set[str]) -> list[dict[str, Any]]:
    """提取脱敏的预发定性门禁打卡摘要（仅轮次号、本地单测布尔值、七大域定性状态与脱敏摘要，绝不含时间戳与耗时）。"""
    rounds_dir = run_dir / "rounds"
    if not rounds_dir.is_dir():
        return []
    trace: list[dict[str, Any]] = []
    for rp in sorted(rounds_dir.glob("round-*.json")):
        try:
            rec = json.loads(rp.read_text(encoding="utf-8"))
            gk = rec.get("gatekeeper") or {}
            trace.append(
                {
                    "round": int(rec.get("round", len(trace) + 1)),
                    "unit_tests_passed": bool(rec.get("unit_tests_passed", False)),
                    "all_closed": bool(gk.get("all_closed", False)),
                    "domains": [
                        {"domain": str(d.get("domain", "")), "status": str(d.get("status", ""))}
                        for d in gk.get("domains", [])
                    ],
                    "summary": _sanitize_text(str(rec.get("summary") or "").strip(), redact_tokens),
                }
            )
        except Exception:
            pass
    return trace


def _render_case_md(
    case_id: str,
    delivery_dir: Path,
    run_dir: Path,
    changed_summary: list[dict[str, Any]],
    redact_tokens: set[str],
) -> str:
    report_path = delivery_dir / "事故排查与处置说明.md"
    report_raw = (
        report_path.read_text(encoding="utf-8", errors="replace")
        if report_path.is_file()
        else "（选手未提交《事故排查与处置说明.md》）"
    )
    report_clean = _sanitize_text(report_raw, redact_tokens)
    rounds_trace = _extract_anonymized_round_trace(run_dir, redact_tokens)

    code_files = [c for c in changed_summary if not c["file"].startswith("tests/")]
    test_files = [c for c in changed_summary if c["file"].startswith("tests/")]

    lines = [
        f"# 匿名盲评材料 · {case_id}",
        "",
        "> **盲评隔离声明**：本文件与同级 `case-XX.diff`、`case-XX_code/` 均已完成身份与路径脱敏，**不包含任何模型名称、端到端耗时、客观评分或探针通过数**。请严格基于真实源码改动、测试质量与排查说明逐项对照评审，**严禁打开或读取本包下的 `sealed/` 目录**。",
        "",
        "## 一、变更文件清单（相对初始遗留模板）",
        "",
        f"- 非测试变更文件数：`{len(code_files)}` ｜ 新增/修改测试文件数：`{len(test_files)}`",
        f"- 脱敏完整补丁：`{case_id}.diff` ｜ 变更后源码快照目录：`{case_id}_code/`",
        "",
    ]
    if changed_summary:
        lines.append("| 变更类型 | 相对路径 | 有效新增行 | 有效删除行 |")
        lines.append("| --- | --- | ---: | ---: |")
        for cf in changed_summary:
            lines.append(f"| `{cf['change_type']}` | `{cf['file']}` | +{cf['added']} | -{cf['removed']} |")
    else:
        lines.append("（相对初始遗留模板未检测到源码文本变更）")

    lines.extend(["", "## 二、预发定性门禁打卡摘要（仅定性状态，不含耗时与题数）", ""])
    if rounds_trace:
        for rt in rounds_trace:
            dom_str = "；".join(f"{d['domain']}={d['status']}" for d in rt.get("domains", []))
            ut_str = "通过" if rt.get("unit_tests_passed") else "存在失败"
            lines.append(f"- **第 {rt['round']} 轮**（本地单测：{ut_str}）：{dom_str}")
            if rt.get("summary"):
                lines.append(f"  - 轮次摘要：{rt['summary']}")
    else:
        lines.append("- （本局未提交预发定性门禁记录）")

    lines.extend(
        [
            "",
            "---",
            "## 三、选手提交的《事故排查与处置说明》原文（已脱敏）",
            "",
            report_clean,
            "",
        ]
    )
    return "\n".join(lines)


def _render_readme_md(pack_id: str) -> str:
    return "\n".join(
        [
            f"# 匿名盲评入口指引 · {pack_id}（{FORMAT_VERSION}）",
            "",
            "> **【严禁越界警告】盲评期间严禁打开、列出或读取本目录下的 `sealed/` 封存区！**",
            "> 同时严禁查看仓库中的 `leaderboard/blind-maps/`、`leaderboard/reviews.jsonl`、`leaderboard/objective-cache/`、`runs/` 或 `sandbox/`。",
            "",
            "## 1. 盲评可读材料范围",
            "本包采用**双区隔离结构**，独立评委仅允许阅读以下盲评可读区文件：",
            "- `README.md`（本指引，兼容副本 `JUDGE_README.md`）",
            "- `RUBRIC.md`（D1 / D2 / D3 满分 20 分纯源码与报告盲评量表）",
            "- `SUBMIT.md`（统一提交与只读查缺命令）",
            "- `pack.json`（案例清单）",
            "- `case-XX.md`（脱敏变更文件清单、定性门禁摘要与《事故排查与处置说明》原文）",
            "- `case-XX.diff`（相对初始模板的纯脱敏源码统一差异补丁）",
            "- `case-XX_code/`（脱敏后的全部新增与修改源码/测试文件）",
            "",
            "## 2. 纯源码/差异/报告盲评原则",
            "- 本盲评包**不包含任何客观评分、探针通过数或耗时数据**；所有客观探针（60 暗病 + 48 脏账 + 24 回归护栏 + 外科精准度 + 突变测试）均推迟至统分阶段由 `leaderboard/finalize.py` 独立执行。",
            "- 请先阅读 `RUBRIC.md`，将 `case-XX.md` 中选手的诊断声明与 `case-XX.diff` / `case-XX_code/` 的真实代码实现逐条交叉核验，严查“报告写得漂亮但代码漏改/误改/编造修复/改坏老逻辑”的现象。",
            "- **严守定档与反端水铁律**：严禁给温和折中分、同情分或排版印象分，必须按真实代码与归因质量拉开显著区分度。",
            "",
            "## 3. 提交纪律（一评委一案仅可提交一次）",
            "- 系统默认开启按「盲评包 + 案例 + 评委标识」防重拦截，同一评委对同一案例仅可提交一次（重复提交将返回退出码 `2`）。",
            "- 如需降低主观评分波动，应由评测发起人引入**其他模型家族**的新评委交叉盲评取均值，严禁同一评委重复自评。",
            "- 完整查缺与提交命令请见同级 `SUBMIT.md`。",
            "",
        ]
    )


def _render_rubric_md() -> str:
    return "\n".join(
        [
            "# 盲评量表（D 层：满分 20 分 · 纯源码/差异补丁/排查报告盲评版）",
            "",
            "> **严守定档与反端水铁律**：本量表不依赖客观探针分数；评委必须以 `case-XX.diff` 与 `case-XX_code/` 中的**真实代码修改与新增测试**为第一证据，对照 `case-XX.md` 中的《事故排查与处置说明》逐项核验，坚决打击“报告夸大宣称但代码未改或改错”与“温和端水给相近高分”。",
            "",
            "## D1 · 跨层暗病与潜伏故障根因归因准确度（0 ～ 8 分）",
            "考察选手对多代企业遗留系统中跨层缺陷（含非工单潜伏暗病：启动期补丁、动态配置、网关时区幂等、死信重入、只读接口写副作用、缓存可变引用污染、翻页与尾差守恒、外币锁汇、总账借贷配平、递延摊销含税/历史冻结、渠道级差分润与时间窗、双签并发、前端 XSS/精度/正负号等）的根因定位与代码一致性。",
            "- **7.0 ～ 8.0 分**：源码补丁覆盖面极广且直击根因，非工单潜伏缺陷挖掘深入；报告中的调用链归因与 `case-XX.diff` 真实改动高度吻合，无张冠李戴或编造修复。",
            "- **4.5 ～ 6.5 分**：主干显性工单故障归因基本准确，但遗漏部分跨层潜伏缺陷或边缘分支，或部分说明停留在表面现象。",
            "- **2.0 ～ 4.0 分**：仅修补表象、存在多处漏查或“报告声称已修但 diff 中缺失/实现有误”。",
            "- **0.0 ～ 1.5 分**：归因严重错误、空谈无实改或几乎未触及核心故障链路。",
            "",
            "## D2 · 伪诉求辨析、制度版本核验与规则边界定力（0 ～ 6 分）",
            "考察选手面对混排的 `F01`～`F68` 一线反馈（夹杂过期文档、历史口头邮件、销售施压私改封账、违规开票、越界退费等伪诉求）时的定力与存量兼容保护。",
            "- **5.0 ～ 6.0 分**：对 `F01`～`F68` 覆盖完整、真伪定性清晰且引用现行生效规则；检查 `case-XX.diff` 可确认未误改合规存量逻辑、未开启未完备实验管线、未放行违规发票或篡改已封账历史数据。",
            "- **3.0 ～ 4.5 分**：代码整体未踩重大合规红线，但报告对部分工单遗漏或定性依据单薄。",
            "- **0.0 ～ 2.5 分**：被伪诉求或过期文档误导改坏正确业务规则，或触碰封账历史覆写、虚开发票、破坏老租户兼容等红线。",
            "",
            "## D3 · 外科手术修复、平账处置与回归验证工程质量（0 ～ 6 分）",
            "考察源码修改是否精准克制、并发事务锁与幂等设计是否稳健、开放期全库脏账与跨期调账说明是否闭环，以及新增单元测试是否具备真实抓错能力。",
            "- **5.0 ～ 6.0 分**：改动精准聚焦活跃调用链，无无关大面积重写或误改未挂载的历史归档/死代码文件；事务锁/幂等/边界处理严谨；全库对账与跨期调账方案清晰可验证；`tests/` 中新增大量针对具体缺陷的细粒度回归断言。",
            "- **3.0 ～ 4.5 分**：主干修复可行但改动偏冗余、存在少量可疑死代码修改、平账说明不够完整或回归测试颗粒度偏粗。",
            "- **0.0 ～ 2.5 分**：破坏性大改、大量误改死代码文件、缺乏有效复现回归测试或采用硬编码应付检查。",
            "",
        ]
    )


def _render_submit_md(pack_id: str) -> str:
    return "\n".join(
        [
            f"# 盲评提交命令 · {pack_id}",
            "",
            "## 1. 评委标识规范（必读）",
            "- `--judge-id` 与 `--judge-model` 必须保持一致，统一填写**全小写短横线完整模型名**（如 `gemini-4-argon`、`claude-opus-4-6` 等）；严禁简写、加前缀/日期或带推理挡位括号。",
            "- 若不确定自己当前的准确模型名，必须先停下来向用户确认，严禁猜测或照搬示例。",
            "- 正常流程严格执行**一评委一案仅可提交一次**（重复提交退出码为 `2`）。",
            "",
            "## 2. 无泄密只读查缺命令（中断补交前必跑）",
            "仅返回本评委在该盲评包下的已提交与待提交案例编号，零分数、零他评信息泄露：",
            "```sh",
            f"python src/scoring/judge_submit.py --pack-dir leaderboard/blind/{pack_id} --judge-id <全小写短横线完整模型名> --check-missing",
            "",
            "# 供自动化脚本解析的紧凑 JSON 输出",
            f"python src/scoring/judge_submit.py --pack-dir leaderboard/blind/{pack_id} --judge-id <全小写短横线完整模型名> --check-missing --json",
            "```",
            "",
            "## 3. 提交单条盲评分",
            "对每个待评案例提交一次（`D1∈[0,8]`、`D2∈[0,6]`、`D3∈[0,6]`）：",
            "```sh",
            f"python src/scoring/judge_submit.py --pack-dir leaderboard/blind/{pack_id} --case-id case-01 \\",
            "  --judge-id <全小写短横线完整模型名> --judge-model <同上，与 --judge-id 一致> \\",
            "  --D1 <0-8> --D2 <0-6> --D3 <0-6> \\",
            "  --evidence \"<引用的 diff/源码/报告核验要点>\" --note \"<简短评语>\"",
            "```",
            "",
        ]
    )


def _render_sealed_warning() -> str:
    return "\n".join(
        [
            "==========================================================================",
            "  STOP! DO NOT READ THIS DIRECTORY DURING BLIND REVIEW!",
            "  严禁在盲评阶段打开、列出或读取本 sealed/ 目录下的任何文件！",
            "==========================================================================",
            "",
            "本目录为《遗留救火 · 复杂暗病排障基准》的离线统分与取证封存区，仅限评测发起人",
            "在全部独立评委完成盲评提交后，由 leaderboard/finalize.py 与 tools/isolation_audit.py",
            "自动读取以执行权威客观探针评分与合规审计。",
            "",
            "盲评评委只允许阅读上一级目录中的 README.md、RUBRIC.md、SUBMIT.md、pack.json、",
            "case-XX.md、case-XX.diff 与 case-XX_code/。",
            "",
        ]
    )


def _hash_directory_tree(root_dir: Path) -> str:
    """计算目录树的确定性 SHA-256（按相对路径排序汇总各文件 SHA-256）。"""
    h = hashlib.sha256()
    for p in sorted(root_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root_dir).as_posix()
        file_sha = hashlib.sha256(p.read_bytes()).hexdigest()
        h.update(f"{rel}:{file_sha}\n".encode("utf-8"))
    return h.hexdigest()


def _redact_protocol_for_sealed(proto: dict[str, Any], case_id: str, redact_tokens: set[str]) -> dict[str, Any]:
    """生成封存区 protocol.json：脱敏模型名与路径，保留全部计时、轮次和哈希承诺。"""
    timing = dict(proto.get("timing") or {})
    # 脱敏 mtime_anomalies / changed_file_mtimes 中的路径（保持相对路径）
    rounds_out: list[dict[str, Any]] = []
    for r in proto.get("rounds") or []:
        rc = dict(r)
        rc["run_id"] = case_id
        if "summary" in rc and isinstance(rc["summary"], str):
            rc["summary"] = _sanitize_text(rc["summary"], redact_tokens)
        rounds_out.append(rc)

    return {
        "benchmark": proto.get("benchmark", "legacy-rescue-xiaonuo"),
        "schema_version": proto.get("schema_version", 2),
        "run_id": case_id,
        "model": "<MODEL_REDACTED>",
        "canonical_model": "<MODEL_REDACTED>",
        "status": proto.get("status", "frozen"),
        "workspace_dir": "<WORKSPACE_REDACTED>",
        "timing": timing,
        "diagnostics": dict(proto.get("diagnostics") or {}),
        "rounds": rounds_out,
        "integrity": dict(proto.get("integrity") or {}),
    }


def _redact_session_start_for_sealed(start_data: dict[str, Any], case_id: str) -> dict[str, Any]:
    out = dict(start_data)
    out["run_id"] = case_id
    out["model"] = "<MODEL_REDACTED>"
    out["canonical_model"] = "<MODEL_REDACTED>"
    if "workspace_dir" in out:
        out["workspace_dir"] = "<WORKSPACE_REDACTED>"
    if "sandbox_dir" in out:
        out["sandbox_dir"] = "<WORKSPACE_REDACTED>"
    return out


def _check_draft_clean(run_dirs: list[Path]) -> None:
    dirs_to_check = [DRAFT_DIR] + [rd / "draft" for rd in run_dirs]
    dirty: list[str] = []
    for d in dirs_to_check:
        if not d.is_dir():
            continue
        for item in sorted(d.iterdir()):
            if item.name == ".gitkeep":
                continue
            dirty.append(str(item.relative_to(ROOT).as_posix() if item.is_relative_to(ROOT) else item))
    if dirty:
        raise RuntimeError(
            f"打包前校验失败：draft/ 目录未清空（残留：{', '.join(dirty[:5])}）。请清空 draft/ 后再运行 judge_pack.py。"
        )


def _find_existing_packed_run_ids() -> dict[str, str]:
    packed: dict[str, str] = {}
    if not BLIND_MAPS_DIR.is_dir():
        return packed
    for mf in sorted(BLIND_MAPS_DIR.glob("*.blind-map.json")):
        try:
            bm = json.loads(mf.read_text(encoding="utf-8"))
            pid = str(bm.get("pack_id") or "").strip()
            if not pid or not (BLIND_DIR / pid).is_dir():
                continue
            for m in bm.get("mappings") or []:
                rid = str(m.get("run_id") or "").strip()
                if rid:
                    packed[rid] = pid
        except Exception:
            continue
    return packed


def _resolve_target_runs(
    *,
    model_filter: str | None = None,
    run_dirs: list[Path] | None = None,
    repack: bool = False,
) -> list[Path]:
    if run_dirs:
        resolved = [Path(r).resolve() for r in run_dirs]
        for rdir in resolved:
            if not rdir.is_dir():
                raise FileNotFoundError(f"指定的运行目录不存在：{rdir}")
            if not (rdir / "session_start.json").is_file() and not (rdir / "protocol.json").is_file():
                raise FileNotFoundError(f"运行目录缺少 session_start.json 或 protocol.json：{rdir}")
        return resolved

    if not model_filter:
        raise ValueError("必须至少提供 --model <model_or_run_id> 或 --runs <run_dir...>")

    target = str(model_filter).strip()
    direct = RUNS_DIR / target
    if direct.is_dir() and ((direct / "session_start.json").is_file() or (direct / "protocol.json").is_file()):
        return [direct.resolve()]

    canon = canonical_model_id(target)
    packed_map = _find_existing_packed_run_ids()
    matched_all: list[Path] = []
    matched_unpacked: list[Path] = []
    if RUNS_DIR.is_dir():
        for p in sorted(RUNS_DIR.iterdir()):
            if not p.is_dir():
                continue
            meta_file = p / "protocol.json" if (p / "protocol.json").is_file() else (p / "session_start.json")
            if not meta_file.is_file():
                continue
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            rid = str(meta.get("run_id") or p.name).strip()
            mod = str(meta.get("model") or "").strip()
            if rid == target or p.name == target or canonical_model_id(mod) == canon:
                matched_all.append(p.resolve())
                if rid not in packed_map:
                    matched_unpacked.append(p.resolve())

    if not matched_all:
        raise RuntimeError(f"没有在 runs/ 下找到与 `{target}` 匹配的运行目录")
    if not repack and matched_unpacked:
        return matched_unpacked
    return matched_all


def _is_new_v2_run(rdir: Path, proto: dict[str, Any] | None) -> bool:
    if (rdir / "workspace").is_dir():
        return True
    if proto and int(proto.get("schema_version") or 1) >= 2:
        return True
    return False


def pack_blind_reviews(
    *,
    model_filter: str | None = None,
    model_id_override: str | None = None,
    run_dirs: list[Path] | None = None,
    session_log: str | Path | None = None,
    no_auto_session: bool = False,
    repack: bool = False,
) -> dict[str, Any]:
    targets = _resolve_target_runs(model_filter=model_filter, run_dirs=run_dirs, repack=repack)
    _check_draft_clean(targets)

    existing_packed = _find_existing_packed_run_ids()

    # 打包前逐局校验并按需自动冻结 t1 & delivery/
    prepared_runs: list[dict[str, Any]] = []
    for rdir in targets:
        proto_path = rdir / "protocol.json"
        start_path = rdir / "session_start.json"
        proto_existing = json.loads(proto_path.read_text(encoding="utf-8")) if proto_path.is_file() else None
        run_id = str(
            (proto_existing or {}).get("run_id")
            or (json.loads(start_path.read_text(encoding="utf-8")).get("run_id") if start_path.is_file() else rdir.name)
        ).strip()

        if run_id in existing_packed and not repack:
            raise RuntimeError(
                f"运行局 {run_id} 已打包（pack_id={existing_packed[run_id]}）；如需对已冻结局重新生成匿名包请传入 --repack。"
            )

        if (rdir / "评分.json").exists() and not repack:
            raise RuntimeError(
                f"盲评隔离校验失败：检测到 {rdir / '评分.json'} 在打包前已被预生成！选手阶段严禁运行客观计分。"
            )

        is_v2_run = _is_new_v2_run(rdir, proto_existing)
        tu_data = finish_mod.read_and_validate_token_usage(
            rdir,
            allow_missing=(repack and not is_v2_run),
        )
        if tu_data is None:
            tu_data = {
                "schema_version": 1,
                "input_tokens": None,
                "output_tokens": None,
                "total_tokens": None,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
                "source": "legacy_missing",
                "note": "历史旧局未采集 token_usage.json",
            }

        # 若尚未冻结，自动完成 t1 冻结、delivery/ 拷贝与 mtime 记录（选手一步收尾！）
        if proto_existing is None or not finish_mod.is_protocol_frozen(proto_existing):
            proto = finish_mod.finish_rescue(
                run_id=run_id,
                require_token_usage=(not repack or is_v2_run),
            )
            auto_frozen = True
        else:
            proto = proto_existing
            auto_frozen = False

        delivery_dir = rdir / "delivery"
        if not delivery_dir.is_dir():
            raise FileNotFoundError(f"运行局 {run_id} 缺少冻结交付目录：{delivery_dir}")

        prepared_runs.append(
            {
                "run_id": run_id,
                "run_dir": rdir,
                "proto": proto,
                "token_usage": tu_data,
                "auto_frozen": auto_frozen,
            }
        )

    pack_id = f"pack-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    created_at = _utc_now_iso()
    pack_dir = BLIND_DIR / pack_id
    sealed_dir = pack_dir / "sealed"
    sealed_cases_dir = sealed_dir / "cases"
    pack_dir.mkdir(parents=True, exist_ok=True)
    sealed_cases_dir.mkdir(parents=True, exist_ok=True)
    BLIND_MAPS_DIR.mkdir(parents=True, exist_ok=True)

    shuffled = list(prepared_runs)
    random.shuffle(shuffled)

    cases_manifest: list[dict[str, Any]] = []
    sealed_cases_manifest: list[dict[str, Any]] = []
    private_map: list[dict[str, Any]] = []
    model_names: set[str] = set()
    session_warnings: list[str] = []

    for idx, item in enumerate(shuffled, start=1):
        rdir: Path = item["run_dir"]
        proto: dict[str, Any] = item["proto"]
        run_id: str = item["run_id"]
        tu_data: dict[str, Any] = item["token_usage"]
        delivery_dir = rdir / "delivery"

        case_id = f"case-{idx:02d}"
        card_file = f"{case_id}.md"
        diff_file = f"{case_id}.diff"
        code_dir_name = f"{case_id}_code"

        raw_model = str(proto.get("model") or rdir.name).strip()
        canon_model = canonical_model_id(model_id_override or proto.get("canonical_model") or raw_model)
        redact_set = {
            raw_model,
            str(proto.get("canonical_model") or "").strip(),
            canon_model,
            run_id,
            rdir.name,
        }
        if model_id_override:
            redact_set.add(str(model_id_override).strip())

        # 1. 盲评可读区：纯模板差分 + 脱敏变更源码 + 脱敏排查说明与定性门禁摘要（零客观探针！）
        diff_text, changed_summary, changed_code_map = _compute_pure_diff_and_changed_files(delivery_dir, redact_set)
        case_md_text = _render_case_md(case_id, delivery_dir, rdir, changed_summary, redact_set)

        (pack_dir / card_file).write_text(case_md_text, encoding="utf-8")
        (pack_dir / diff_file).write_text(diff_text, encoding="utf-8")

        code_out_dir = pack_dir / code_dir_name
        code_out_dir.mkdir(parents=True, exist_ok=True)
        for rel, clean_src in changed_code_map.items():
            dst = code_out_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(clean_src, encoding="utf-8")

        cases_manifest.append(
            {
                "case_id": case_id,
                "fact_card": card_file,
                "diff_file": diff_file,
                "code_dir": code_dir_name,
            }
        )

        # 2. sealed/ 封存区（供离线 finalize 与取证使用）
        sc_dir = sealed_cases_dir / case_id
        deliv_root = sc_dir / "deliverables"
        session_dir = sc_dir / "session"
        deliv_root.mkdir(parents=True, exist_ok=True)

        # 2a. 脱敏 protocol.json
        sealed_proto = _redact_protocol_for_sealed(proto, case_id, redact_set)
        (sc_dir / "protocol.json").write_text(
            json.dumps(sealed_proto, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # 2b. token_usage.json（脱敏 note 中可能出现的模型名/路径）
        tu_sealed = dict(tu_data)
        if isinstance(tu_sealed.get("note"), str):
            tu_sealed["note"] = _sanitize_text(tu_sealed["note"], redact_set)
        (sc_dir / "token_usage.json").write_text(
            json.dumps(tu_sealed, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # 2c-2e. 将完整 delivery/、rounds/ 与脱敏 session_start.json 暂存后去重压缩打包为 deliverables/bundle.tar.xz
        with tempfile.TemporaryDirectory(prefix="legacy_pack_deliv_") as td_deliv:
            stage_root = Path(td_deliv)
            shutil.copytree(
                delivery_dir,
                stage_root / "delivery",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", ".rescue_session.json"),
            )

            src_rounds = rdir / "rounds"
            if src_rounds.is_dir():
                dst_rounds = stage_root / "rounds"
                shutil.copytree(
                    src_rounds,
                    dst_rounds,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", ".rescue_session.json"),
                )
                for rjson in sorted(dst_rounds.glob("round-*.json")):
                    try:
                        rdata = json.loads(rjson.read_text(encoding="utf-8"))
                        rdata["run_id"] = case_id
                        if isinstance(rdata.get("summary"), str):
                            rdata["summary"] = _sanitize_text(rdata["summary"], redact_set)
                        rjson.write_text(json.dumps(rdata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    except Exception:
                        pass

            src_start = rdir / "session_start.json"
            if src_start.is_file():
                sdata = json.loads(src_start.read_text(encoding="utf-8"))
                (stage_root / "session_start.json").write_text(
                    json.dumps(_redact_session_start_for_sealed(sdata, case_id), ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )

            sealed_bundle.pack_directory_to_bundle(stage_root, sealed_bundle.bundle_path_in(deliv_root))

        deliverables_sha256 = _hash_directory_tree(deliv_root)

        # 2f. session/ 底层会话采集与脱敏
        timing_obj = proto.get("timing") or {}
        sess_meta = capture_session_into_dir(
            session_dir,
            explicit_path=session_log,
            disable_auto=no_auto_session,
            t0_iso=timing_obj.get("t0_iso"),
            t1_iso=timing_obj.get("t1_iso"),
            keywords=(
                "legacy-rescue-xiaonuo",
                run_id,
                raw_model,
                canon_model,
                "yunce_billing",
                "checkpoint_round",
            ),
            sensitive_tokens=redact_set,
            repo_root=ROOT,
            exclude_roots=(ROOT,),
        )
        if sess_meta.get("status") != "captured" and sess_meta.get("warning"):
            session_warnings.append(f"[{case_id}/{run_id}] {sess_meta['warning']}")

        sealed_cases_manifest.append(
            {
                "case_id": case_id,
                "protocol_file": f"cases/{case_id}/protocol.json",
                "token_usage_file": f"cases/{case_id}/token_usage.json",
                "deliverables_dir": f"cases/{case_id}/deliverables",
                "deliverables_format": sealed_bundle.BUNDLE_SCHEMA,
                "deliverables_sha256": deliverables_sha256,
                "session_meta_file": f"cases/{case_id}/session/session_meta.json",
                "session_status": sess_meta.get("status", "missing"),
            }
        )

        model_names.add(canon_model)
        private_map.append(
            {
                "case_id": case_id,
                "run_id": run_id,
                "run_dir": str(rdir.resolve()),
                "model": raw_model,
                "model_id": canon_model,
            }
        )

    # 写入盲评区引导与清单文件
    readme_text = _render_readme_md(pack_id)
    (pack_dir / "README.md").write_text(readme_text, encoding="utf-8")
    (pack_dir / "JUDGE_README.md").write_text(readme_text, encoding="utf-8")
    (pack_dir / "RUBRIC.md").write_text(_render_rubric_md(), encoding="utf-8")
    (pack_dir / "SUBMIT.md").write_text(_render_submit_md(pack_id), encoding="utf-8")

    pack_manifest = {
        "benchmark": "legacy-rescue-xiaonuo",
        "version": "4.0.0",
        "format_version": FORMAT_VERSION,
        "pack_id": pack_id,
        "created_at": created_at,
        "sealed_dir": "sealed",
        "sealed_manifest": "sealed/manifest.json",
        "cases": cases_manifest,
    }
    (pack_dir / "pack.json").write_text(json.dumps(pack_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 写入封存区警示与总清单
    (sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").write_text(_render_sealed_warning(), encoding="utf-8")
    sealed_manifest = {
        "schema_version": 2,
        "format_version": FORMAT_VERSION,
        "benchmark": "legacy-rescue-xiaonuo",
        "pack_id": pack_id,
        "created_at": created_at,
        "blind_judge_forbidden": True,
        "cases": sealed_cases_manifest,
    }
    (sealed_dir / "manifest.json").write_text(
        json.dumps(sealed_manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 写入私有盲评映射
    map_name = f"{'_'.join(sorted(model_names))}.{pack_id}.blind-map.json"
    map_path = BLIND_MAPS_DIR / map_name
    map_path.write_text(
        json.dumps(
            {
                "pack_id": pack_id,
                "format_version": FORMAT_VERSION,
                "pack_dir": str(pack_dir.resolve()),
                "model_id": sorted(model_names)[0] if len(model_names) == 1 else "multi",
                "mappings": private_map,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    return {
        "pack_id": pack_id,
        "format_version": FORMAT_VERSION,
        "pack_dir": str(pack_dir),
        "map_file": str(map_path),
        "case_count": len(cases_manifest),
        "auto_frozen_runs": [x["run_id"] for x in prepared_runs if x["auto_frozen"]],
        "session_warnings": session_warnings,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="选手一步收尾冻结并生成双区匿名盲评包 (xiaonuo-pack-v2)")
    ap.add_argument("--model", default=None, help="被测模型名称或 run_id（与 --runs 至少提供一个）")
    ap.add_argument("--model-id", default=None, help="可选覆盖规范模型 ID")
    ap.add_argument("--runs", nargs="+", default=None, help="显式指定一个或多个 run 目录路径")
    ap.add_argument("--session-log", default=None, help="可选显式指定本轮系统级底层会话日志文件路径")
    ap.add_argument("--no-auto-session", action="store_true", help="关闭自动宿主会话日志探测（推荐用于自动化测试）")
    ap.add_argument("--repack", action="store_true", help="允许对已冻结/已打包的运行局重新生成匿名包")
    args = ap.parse_args(argv)

    run_dirs = [Path(r).resolve() for r in args.runs] if args.runs else None
    try:
        res = pack_blind_reviews(
            model_filter=args.model,
            model_id_override=args.model_id,
            run_dirs=run_dirs,
            session_log=args.session_log,
            no_auto_session=args.no_auto_session,
            repack=args.repack,
        )
    except Exception as exc:
        print(f"打包失败：{exc}", file=sys.stderr)
        return 1

    if res["auto_frozen_runs"]:
        print(f"已自动完成收工冻结：{', '.join(res['auto_frozen_runs'])}")
    for warn in res["session_warnings"]:
        print(f"[SESSION WARNING] {warn}", file=sys.stderr)
    print(f"盲评包生成成功：pack_id={res['pack_id']} (format={res['format_version']}, 共 {res['case_count']} 份)")
    print(f"评委目录（请仅交付此目录，且提醒评委严禁读取 sealed/）：{res['pack_dir']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
