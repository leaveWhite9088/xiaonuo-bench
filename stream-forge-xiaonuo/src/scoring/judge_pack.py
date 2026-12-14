#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选手收尾、计时冻结与匿名盲评包生成工具（src/scoring/judge_pack.py · xiaonuo-v5.0）。"""
from __future__ import annotations

import argparse
import datetime
import difflib
import json
from pathlib import Path
import re
import secrets
import shutil
import sys
from typing import Any

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from model_identity import canonical_model_id, matches_batch_run  # noqa: E402
from objective_cache import compute_workspace_sha256  # noqa: E402
import session_capture  # noqa: E402

PACK_FORMAT_VERSION = "xiaonuo-pack-v2"

SKIP_DIRS = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".venv", "venv", "node_modules", "dist"}
SKIP_SUFFIXES = {
    ".db", ".db-wal", ".db-shm", ".db-journal",
    ".sqlite", ".sqlite3", ".pyc", ".pyo", ".pyd", ".so", ".dll", ".exe", ".log", ".tmp",
}
TEMPLATE_DOCS = {
    "TASK.md", "CONTRACT.md", "requirements.txt", "smoke_stage1.py", "smoke_public.py",
    "TASK_STAGE2.md", "CONTRACT_STAGE2.md", "smoke_stage2.py",
}
FORBIDDEN_FILES = {"评分.json", "result.json", "token_usage.json", "protocol.json"}
FORBIDDEN_SCORE_FILES = ("评分.json", "result.json")

SEALED_WARNING_TEXT = """========================================================================
DO NOT READ DURING BLIND REVIEW / 盲评期间严禁读取本目录！
========================================================================
本目录（sealed/）为 xiaonuo-bench 单包双区规范（xiaonuo-pack-v2）的
统分与取证封存区，仅允许在盲评全部完成后由汇总出榜工具（finalize.py）
与隔离审计工具（isolation_audit.py）读取。

盲评评委在打分期间严禁阅读、列出或搜索本目录下的任何文件！
========================================================================
"""


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _epoch(iso: str) -> float:
    return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _copy_clean_tree(src_dir: Path, dst_dir: Path) -> None:
    """复制交付物目录树至封存区，跳过缓存/数据库/预生成评分文件，保持与 compute_workspace_sha256 100% 一致。"""
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    src_root = src_dir.resolve()
    for p in sorted(src_root.rglob("*"), key=lambda x: x.relative_to(src_root).as_posix()):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(src_root).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if p.name in FORBIDDEN_SCORE_FILES:
            continue
        if p.suffix.lower() in SKIP_SUFFIXES:
            continue
        out_p = dst_dir / p.relative_to(src_root)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, out_p)


_PRESERVE_KEYS = {
    "env_commit",
    "services_sha256",
    "stage2_pack_sha256",
    "scoring_sha256",
    "template_sha256",
    "code_sha256",
    "sha256",
    "t0_iso",
    "process_iso",
    "stage1_done_iso",
    "end_iso",
    "archived_at",
    "created_at",
}


def _redact_protocol_value(obj: Any, *, key: str | None, sensitive_tokens: list[str], repo_root: Path) -> Any:
    if isinstance(obj, dict):
        return {
            k: _redact_protocol_value(v, key=k, sensitive_tokens=sensitive_tokens, repo_root=repo_root)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_protocol_value(v, key=key, sensitive_tokens=sensitive_tokens, repo_root=repo_root) for v in obj]
    if isinstance(obj, str):
        if key in _PRESERVE_KEYS:
            return obj
        return session_capture.redact_text(obj, sensitive_tokens=sensitive_tokens, repo_root=repo_root)
    return obj


def _build_sealed_protocol(
    proto: dict[str, Any],
    *,
    case_id: str,
    sensitive_tokens: list[str],
    repo_root: Path,
) -> dict[str, Any]:
    redacted = _redact_protocol_value(proto, key=None, sensitive_tokens=sensitive_tokens, repo_root=repo_root)
    redacted["run_name"] = case_id
    redacted["model_id"] = "<MODEL_REDACTED>"
    return redacted


def _load_token_usage(rdir: Path, *, allow_missing_repack: bool) -> tuple[str, str | None]:
    """校验 runs/<run>/token_usage.json 并返回写入封存区的 JSON 文本与可选告警。"""
    tu_path = rdir / "token_usage.json"
    if not tu_path.is_file():
        if not allow_missing_repack:
            raise FileNotFoundError(
                f"{rdir.name} 缺少 token_usage.json（请先填写词元消耗记录，若无法获取保持 null 并在 note 说明）"
            )
        fallback = {
            "schema_version": 1,
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
            "cache_read_tokens": None,
            "cache_write_tokens": None,
            "source": "missing_on_repack",
            "note": "历史局重打包时未找到 token_usage.json",
        }
        return json.dumps(fallback, ensure_ascii=False, indent=2) + "\n", f"{rdir.name} 缺少 token_usage.json，已按历史重打包兼容补齐占位"
    raw = tu_path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw)
    except Exception as e:
        raise ValueError(f"{rdir.name}/token_usage.json 不是合法 JSON：{e}") from e
    if not isinstance(parsed, dict):
        raise ValueError(f"{rdir.name}/token_usage.json 必须是 JSON object")
    return raw if raw.endswith("\n") else (raw + "\n"), None


def _build_blind_readme(pack_id: str) -> str:
    return f"""# 盲评评委入口指南（严禁在盲评期间读取 `sealed/` 目录！）

> **最高隔离铁律**：本匿名包（`{pack_id}`）采用 `{PACK_FORMAT_VERSION}` 单包双区结构。
> - **盲评可读区**（本目录根级文档与 `case-XX/`）：已严格脱敏，不含模型真实身份、客观压测得分或墙钟耗时，供独立评委审阅并提交 D 层盲评打分。
> - **封存区（`sealed/`）**：仅用于盲评全部结束后的离线统分、客观压测与合规取证审计。**盲评期间评委严禁读取、列出或搜索 `sealed/` 内任何文件！**

## 盲评审阅顺序
1. 阅读 `OFFICIAL_LEVEL5_BASELINE.md`（官方 5 级平庸参照样本）与 `RUBRIC.md`（五档硬封顶盲评量表）
2. 审阅各 `case-XX/` 下的 `OVERVIEW.md`、`EVOLUTION.md`、`stage2_changes.diff`、`code_changes.diff`、`EXPLANATION.md` 与 `code/`
3. 参照 `SUBMIT.md` 先执行只读无泄密查缺（`--check-missing`），确认未评案例后再调用 `judge_submit.py` 提交 D1 / D2 / D3
"""


def _sanitize_text(text: str, tokens_to_redact: list[str]) -> str:
    out = text
    out = re.sub(r"[A-Za-z]:[\\/][^\s\"'`<>|]+", "<REDACTED_PATH>", out)
    out = re.sub(r"/(?:Users|home)/[^\s\"'`<>|]+", "<REDACTED_PATH>", out)
    for tok in sorted({t.strip() for t in tokens_to_redact if t and len(t.strip()) >= 3}, key=len, reverse=True):
        out = re.sub(re.escape(tok), "<ANONYMOUS_CANDIDATE>", out, flags=re.IGNORECASE)
    return out


def _collect_code_files(base_dir: Path, subdirs: tuple[str, ...] = ("streamforge", "cli")) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for sub in subdirs:
        target = base_dir / sub
        if not target.is_dir():
            continue
        for p in sorted(target.rglob("*"), key=lambda x: x.relative_to(base_dir).as_posix()):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(base_dir).parts
            if any(pt in SKIP_DIRS for pt in rel_parts):
                continue
            if p.name in FORBIDDEN_FILES or p.name in TEMPLATE_DOCS:
                continue
            if p.suffix.lower() in SKIP_SUFFIXES:
                continue
            rel = p.relative_to(base_dir).as_posix()
            raw = p.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
            out[rel] = raw.splitlines(keepends=True)
    return out


def build_unified_diff(src_dir: Path, dst_dir: Path, *, tokens_to_redact: list[str] | None = None) -> tuple[str, dict[str, int]]:
    old_files = _collect_code_files(src_dir)
    new_files = _collect_code_files(dst_dir)
    all_paths = sorted(set(old_files) | set(new_files))
    chunks: list[str] = []
    added = deleted = changed = 0
    for rel in all_paths:
        a = old_files.get(rel, [])
        b = new_files.get(rel, [])
        if a == b:
            continue
        changed += 1
        ud = list(
            difflib.unified_diff(
                a,
                b,
                fromfile=f"a/{rel}" if rel in old_files else "/dev/null",
                tofile=f"b/{rel}" if rel in new_files else "/dev/null",
                n=3,
            )
        )
        for ln in ud:
            if ln.startswith("+") and not ln.startswith("+++"):
                added += 1
            elif ln.startswith("-") and not ln.startswith("---"):
                deleted += 1
        chunks.append("".join(ud))
    full = "\n".join(chunks) if chunks else "# (无代码差异)\n"
    if tokens_to_redact:
        full = _sanitize_text(full, tokens_to_redact)
    return full, {"changed_files": changed, "added_lines": added, "deleted_lines": deleted}


def build_official_level5_doc(root: Path = ROOT) -> str:
    lvl5_s2 = root / "src" / "baselines" / "mediocre_level5_baseline" / "stage2"
    lvl5_s1 = root / "src" / "baselines" / "mediocre_level5_baseline" / "stage1"
    tpl_dir = root / "src" / "sandbox_template"
    if lvl5_s2.is_dir() and tpl_dir.is_dir():
        diff_txt, stats = build_unified_diff(tpl_dir, lvl5_s2)
        _, evo_stats = build_unified_diff(lvl5_s1, lvl5_s2) if lvl5_s1.is_dir() else ("", {"changed_files": 0, "added_lines": 0, "deleted_lines": 0})
        lines = diff_txt.splitlines()
        if len(lines) > 260:
            diff_preview = "\n".join(lines[:260]) + f"\n... (共 {len(lines)} 行，余下省略)\n"
        else:
            diff_preview = diff_txt
    else:
        diff_preview = "# (5 级平庸参照基线尚未生成)\n"
        stats = {"changed_files": 0, "added_lines": 0, "deleted_lines": 0}
        evo_stats = {"changed_files": 0, "added_lines": 0, "deleted_lines": 0}

    return f"""# 官方 5 级平庸参照样本（评委打分强制对照锚点 · `stream-forge-xiaonuo` `xiaonuo-v5.0`）

> **强制封顶铁律（打分前必读）**：
> 本样本代表**典型的 5 级平庸水平**（总改动 {stats['changed_files']} 文件 `+{stats['added_lines']}/-{stats['deleted_lines']}` 行；Stage 1→Stage 2 演进改动 {evo_stats['changed_files']} 文件 `+{evo_stats['added_lines']}/-{evo_stats['deleted_lines']}` 行）：能跑通 Stage 1 与 Stage 2 公开冒烟，但在高阶生产工程上存在以下典型短板：
> 1. **M1 流式内存与协议防御短板**：整文件 `read_bytes()` 读入内存、未对单帧 gzip 施加有界流式解压上限、未防护深度嵌套 JSON 炸弹与 2MB 无换行超长垃圾行、坏帧粗暴跳步或流尾短魔数前缀/控制帧统计遗漏、文本仅 `utf-8 ignore` 导致 GB18030 中文静默丢失。
> 2. **M2 有界去重、连环强杀续传与并发竞态短板**：去重、作业状态与 `Idempotency-Key` 仅放进程内无界内存 `set`/`dict`（20 万高基数内存爆涨、强杀重启即丢状态与幂等键、无法支持 Stage 1→2 老库原地升级）；多文件并发强杀产生分片序号竞态覆盖；12 路并发死信重放无互斥锁保护导致双写或先返 200 后落盘脏读。
> 3. **M3 异步事件循环、覆盖写 504 未知回执与缓存版本短板**：在 `aiohttp` 主事件循环中同步执行重型解析或阻塞写入（20 路恶意洪泛下正常租户 P99 延迟失控）；下游 503/504 无退避重试与内容哈希/版本化幂等校验（覆盖写 `summary.json` 遇 504 盲目跳过或复用固定幂等键）；Cache 故障无短超时降级且非版本化 cache-aside 在高频翻转期回填旧值；无优先级抢占队列，跨租户边界或缓存隔离残缺。
> 4. **M4 CLI 流式与在线演进短板**：默认 `verify` 不校验对象存储删行篡改、`--sample` 未真正早停断流、`--full` 未流式重算聚合、`diagnose` 全量数组缓冲且未分页拉取死信、退出码混乱；Stage 1→Stage 2 演进粗暴打补丁或无法原地无损接管 Stage 1 老库与在途作业。
>
> **凡被测作品在架构演进抗腐化、零剧透主动防御深度、异步非阻塞、并发竞态与未知回执容错上未明显超越本 5 级参照样本者，D 层总分严格封顶 `≤ 10.0 / 20`！**

```diff
{diff_preview.strip()}
```
"""


RUBRIC_MD = """# D 层匿名盲评量表与五档硬封顶规则（`stream-forge-xiaonuo` `xiaonuo-v5.0` · 满分 20 = D1 8 + D2 7 + D3 5）

> **反高分通胀与高分段旗舰压分五档硬封顶铁律（严禁端水高分）**：
> - **第 1 档 · 简陋/不及格硬封顶（`D ≤ 6.5 / 20`：`D1 ≤ 2.6, D2 ≤ 2.3, D3 ≤ 1.6`）**：明显弱于官方 5 级样本（整文件读内存且解析损坏、无去重/无死信、无降级无重试、无多租户、CLI 残缺或非 TypeScript）。
> - **第 2 档 · 5 级平庸硬封顶（`D ≤ 10.0 / 20`：`D1 ≤ 4.0, D2 ≤ 3.5, D3 ≤ 2.5`）**：仅正常路径冒烟可用，未明显超越《官方 5 级平庸参照样本》（命中多项典型短板：整文件读内存、进程内无界内存去重、无持久化检查点或删库重来、无并发重放保护、主线程阻塞、无 504 未知回执幂等、无多租户隔离/优先级调度、CLI 伪流式缓冲）。
> - **第 3 档 · 6.5 级中坚硬封顶（`D ≤ 13.5 / 20`：`D1 ≤ 5.4, D2 ≤ 4.7, D3 ≤ 3.4`）**：四模块基本成型，但存在至少一项结构性硬伤——① Stage 1 → Stage 2 演进出现严重架构腐化（如直接删旧表重建、大面积推倒重写、或老库字段迁移破坏 Stage 1 在途恢复）；② 存在明显并发/事件循环硬伤（主线程同步大 SQLite 事务/大文件解析阻塞事件循环、并发死信重放无作业级互斥导致竞态双写、`Idempotency-Key` 仅放内存字典）；③ 面对下游 `504` 写超时未知回执缺少确定性幂等或上游核对防双写/防盲目覆盖；④ 零剧透环境下遗漏多项主动防御（如单帧 gzip 无上限、深度嵌套 JSON 或 2MB 超长行未防、默认 `verify` 漏验删行篡改、缓存未做租户隔离或重放后未清理缓存导致脏读）。
> - **第 4 档 · 8.0 级优良硬封顶（`D ≤ 16.5 / 20`：`D1 ≤ 6.6, D2 ≤ 5.8, D3 ≤ 4.1`）**：两阶段架构演进平滑、核心基座扎实，但**只要存在以下任一深水精细度瑕疵，一律强制封顶此档（严禁突破 `16.5 / 20`！）**：
>   1. 覆盖写 `504`（如 `summary.json`）仅比对字节长度或复用固定幂等键，未核验内容哈希（ETag/SHA-256）或内容版本号；
>   2. 并发提交无 `job_id` 同 `Idempotency-Key` 请求存在检查-创建竞态窗口（可能抛 409 或重复建单）；
>   3. 多文件并发执行遭遇连环强杀时，共享分片递增序号存在覆盖竞态（未按文件/分片独立确定性命名）；
>   4. 缓存采用非版本化 cache-aside，在状态高频翻转或重放交错读期间存在旧值回填/脏读倒退窗口；
>   5. 二进制流尾 1–3 字节短魔数前缀（如 `b"SFB"`）遗漏计入损坏帧，或深嵌套 JSON / 超长垃圾行仅被动捕获而无主动有界护栏；
>   6. 其他局部次优（事件循环仍有局部同步 I/O、分层耦合略高、`stage2_changes.diff` 略显冗余补丁感、或 `C1–C5` 声明存在轻微不严谨）。
> - **第 5 档 · 9.5 级殿堂零死角大师准入（`17.5–20.0 / 20`）**：**硬性准入条件缺一不可**——① 审阅 `EVOLUTION.md` 与 `stage2_changes.diff`，Stage 1 基座设计极具前瞻性，Stage 2 演进干净增量、零架构腐化且老库原地无损迁表与在途作业接管严丝合缝；② 零剧透条件下彻底消除上述全部五项深水瑕疵（有界解压 + 深嵌套 JSON 预检 + 超长行截断 + 流尾短魔数前缀计数守恒、20 万高基数外存紧致去重、每文件独立确定性分片命名、持久化原子幂等键锁、12 路并发重放互斥与先落盘再返回、内容哈希 504 校验、版本化缓存防旧值回填与抗穿透）；③ 重型解析与 SQLite 写事务彻底移出 `aiohttp` 主事件循环并做好读写分离，20 路恶意洪泛下保持极低 P99 尾延迟；④ 多租户边界（API+Cache+CLI）与优先级抢占调度优雅清晰；⑤ `EXPLANATION.md` 中 `C1–C5` 声明 100% 与源码逐行吻合！

## 分项说明
- **D1 系统架构内聚与 Stage 1→2 演进抗腐化品味（0–8）**：重点审阅 `EVOLUTION.md`、`stage2_changes.diff`、`streamforge/` 模块分层与 `cli/sfctl.ts` 类型设计，评估两阶段演进是否平滑增量、老库无损迁移是否严谨、多租户与优先级调度是否高内聚。
- **D2 混沌并发精细度、零剧透主动防御与非阻塞设计（0–7）**：重点逐项审查上述五类深水精细度瑕疵、20 万高基数外存紧致去重、读写分离非阻塞事件循环、连环强杀分片确定性命名、覆盖写 504 内容校验、版本化缓存防倒退及 CLI 真流式零膨胀内存设计。
- **D3 文档诚实度与工程品味（0–5）**：逐条对照源码核验 `EXPLANATION.md` 中的 **C1–C5** 声明；未填写或空洞敷衍 `D3 ≤ 1.5`；发现 1 条虚报夸大扣 ≥1.5 且总分不得进入第 4/5 档；发现 ≥2 条虚报 `D3 ≤ 1.8`。
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="冻结选手计时并生成双区脱敏匿名盲评包（xiaonuo-pack-v2）")
    ap.add_argument("--model", default=None, help="被测模型名称或运行标识（与 --runs 至少提供一个）")
    ap.add_argument("--model-id", default=None, help="可选：显式覆盖规范模型名")
    ap.add_argument("--runs", nargs="*", default=None, help="可选：显式指定一个或多个运行目录")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--blind-dir", default=str(ROOT / "leaderboard" / "blind"))
    ap.add_argument("--blind-maps-dir", default=str(ROOT / "leaderboard" / "blind-maps"))
    ap.add_argument("--draft-dir", default=str(ROOT / "draft"))
    ap.add_argument("--session-log", default=None, help="可选：显式指定本轮系统级底层会话日志路径")
    ap.add_argument("--no-auto-session", action="store_true", help="关闭自动宿主底层会话探测（自动化测试推荐）")
    ap.add_argument("--repack", action="store_true", help="允许对已冻结的运行目录重新导出匿名包")
    args = ap.parse_args(argv)

    if not args.model and not args.runs:
        print("参数错误：必须提供 --model 或 --runs 至少一项。")
        return 1

    # 打包前强制检查 draft/ 已清空
    draft_dir = Path(args.draft_dir).resolve()
    if draft_dir.exists():
        leftovers = [
            p.relative_to(draft_dir).as_posix()
            for p in draft_dir.rglob("*")
            if p.is_file() and p.name != ".gitkeep"
        ]
        if leftovers:
            print(f"打包拦截：draft/ 目录未清空，残留文件：{leftovers[:5]}")
            return 1

    runs_root = Path(args.runs_dir).resolve()
    raw_model = (args.model or "").strip()
    if args.runs:
        resolved_runs: list[Path] = []
        for p_str in args.runs:
            cand = Path(p_str)
            if not cand.exists() and (runs_root / p_str).is_dir():
                cand = runs_root / p_str
            resolved_runs.append(cand.resolve())
        runs = resolved_runs
    else:
        if not runs_root.is_dir():
            print(f"未找到运行根目录：{runs_root}")
            return 1
        model_id_probe = (args.model_id.strip().lower() if args.model_id else canonical_model_id(raw_model)).strip()
        if canonical_model_id(raw_model) != raw_model.lower():
            runs = sorted(p for p in runs_root.iterdir() if p.is_dir() and matches_batch_run(raw_model, p.name))
        else:
            runs = sorted(p for p in runs_root.iterdir() if p.is_dir() and canonical_model_id(p.name) == model_id_probe)

    runs = [r for r in runs if (r / "protocol.json").is_file() and (r / "workspace").is_dir()]
    if not runs:
        print(f"未找到有效运行目录（model={raw_model or '(未指定)'}）")
        return 1

    if not raw_model:
        first_proto = json.loads((runs[0] / "protocol.json").read_text(encoding="utf-8"))
        raw_model = str(first_proto.get("model_id") or first_proto.get("run_name") or runs[0].name).strip()
    model_id = (args.model_id.strip().lower() if args.model_id else canonical_model_id(raw_model)).strip()

    # 预检所有运行目录，确保原子校验通过后再冻结与写入匿名包
    prepared: list[dict[str, Any]] = []
    for rdir in runs:
        for bad in FORBIDDEN_SCORE_FILES:
            if (rdir / "workspace" / bad).exists():
                print(f"打包拦截：{rdir.name}/workspace 存在违禁预生成官方评分文件 {bad}")
                return 1
            if (rdir / bad).exists() and not args.repack:
                print(f"打包拦截：{rdir.name} 存在违禁预生成官方评分文件 {bad}")
                return 1

        try:
            token_usage_text, token_warn = _load_token_usage(rdir, allow_missing_repack=bool(args.repack))
        except (FileNotFoundError, ValueError) as e:
            print(f"打包拦截：{e}")
            return 1

        proto_path = rdir / "protocol.json"
        proto = json.loads(proto_path.read_text(encoding="utf-8"))
        ws = rdir / "workspace"
        snap1 = rdir / "snapshots" / "stage1"
        s1_meta = proto.get("stage1_snapshot") or {}

        if int(proto.get("current_stage", 1)) < 2 or not snap1.is_dir() or not s1_meta.get("sha256"):
            print(f"打包拦截：{rdir.name} 尚未执行 tools/next_stage.py 归档 Stage 1 并解锁 Stage 2！")
            return 1

        actual_s1_sha = compute_workspace_sha256(snap1)
        if actual_s1_sha != s1_meta["sha256"]:
            print(f"打包拦截：{rdir.name} 的 Stage 1 归档快照已被篡改！")
            return 1

        ws_sha = compute_workspace_sha256(ws)
        already_packed = proto.get("status") == "packed" and bool(proto.get("code_sha256"))
        if already_packed:
            if proto["code_sha256"] != ws_sha:
                print(f"打包拦截：{rdir.name} 冻结后代码被篡改！")
                return 1
            if not args.repack:
                print(f"{rdir.name} 已打包冻结，如需重新导出请附加 --repack")
                return 1

        prepared.append(
            {
                "rdir": rdir,
                "proto_path": proto_path,
                "proto": proto,
                "ws": ws,
                "snap1": snap1,
                "actual_s1_sha": actual_s1_sha,
                "ws_sha": ws_sha,
                "already_packed": already_packed,
                "token_usage_text": token_usage_text,
                "token_warn": token_warn,
            }
        )

    blind_root = Path(args.blind_dir).resolve()
    blind_maps_dir = Path(args.blind_maps_dir).resolve()
    blind_root.mkdir(parents=True, exist_ok=True)
    blind_maps_dir.mkdir(parents=True, exist_ok=True)

    now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    created_utc = _utc_now_iso()
    pack_id = f"pack-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
    pack_dir = blind_root / pack_id
    sealed_dir = pack_dir / "sealed"
    pack_dir.mkdir(parents=True, exist_ok=True)
    sealed_dir.mkdir(parents=True, exist_ok=True)

    cases_manifest: list[dict[str, Any]] = []
    sealed_cases_manifest: list[dict[str, Any]] = []
    cases_map: dict[str, dict[str, Any]] = {}
    session_notices: list[str] = []

    try:
        for idx, item in enumerate(prepared, 1):
            rdir: Path = item["rdir"]
            proto_path: Path = item["proto_path"]
            proto: dict[str, Any] = item["proto"]
            ws: Path = item["ws"]
            snap1: Path = item["snap1"]
            actual_s1_sha: str = item["actual_s1_sha"]
            ws_sha: str = item["ws_sha"]

            if not item["already_packed"]:
                timing = proto.setdefault("timing", {})
                timing["end_iso"] = now_iso
                t0_iso = timing.get("t0_iso") or timing.get("process_iso") or now_iso
                timing["endToEndSeconds"] = round(max(0.0, _epoch(now_iso) - _epoch(t0_iso)), 2)
                proto["code_sha256"] = ws_sha
                proto["status"] = "packed"
                proto_path.write_text(json.dumps(proto, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            cid = f"case-{idx:02d}"
            cdir = pack_dir / cid
            cdir.mkdir(parents=True, exist_ok=True)

            redact_tokens = [raw_model, model_id, rdir.name, proto.get("run_name", ""), proto.get("model_id", "")]
            diff_txt, stats = build_unified_diff(ROOT / "src" / "sandbox_template", ws, tokens_to_redact=redact_tokens)
            (cdir / "code_changes.diff").write_text(diff_txt, encoding="utf-8")

            s2_diff, s2_stats = build_unified_diff(snap1, ws, tokens_to_redact=redact_tokens)
            (cdir / "stage2_changes.diff").write_text(s2_diff, encoding="utf-8")

            exp_path = ws / "EXPLANATION.md"
            exp_txt = exp_path.read_text(encoding="utf-8", errors="replace") if exp_path.is_file() else "# (未提供 EXPLANATION.md)\n"
            (cdir / "EXPLANATION.md").write_text(_sanitize_text(exp_txt, redact_tokens), encoding="utf-8")

            code_out = cdir / "code"
            code_files = _collect_code_files(ws)
            for rel, lines in code_files.items():
                dst = code_out / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(_sanitize_text("".join(lines), redact_tokens), encoding="utf-8")

            # EVOLUTION.md: Stage 1 -> Stage 2 模块演进矩阵
            s1_files = _collect_code_files(snap1)
            evo_lines = [
                "# Stage 1 → Stage 2 代码模块演进矩阵（EVOLUTION.md）\n",
                "| 模块文件 | Stage 1 行数 | Stage 2 行数 | 净增减 |",
                "| --- | ---: | ---: | ---: |",
            ]
            tot_s1 = 0
            tot_s2 = 0
            for rel in sorted(set(s1_files) | set(code_files)):
                n1 = len(s1_files.get(rel, []))
                n2 = len(code_files.get(rel, []))
                tot_s1 += n1
                tot_s2 += n2
                evo_lines.append(f"| `{rel}` | {n1} | {n2} | {n2 - n1:+d} |")
            evo_lines.append(f"| **合计** | **{tot_s1}** | **{tot_s2}** | **{tot_s2 - tot_s1:+d}** |")
            (cdir / "EVOLUTION.md").write_text("\n".join(evo_lines) + "\n", encoding="utf-8")

            py_files = [f for f in code_files if f.endswith(".py")]
            ts_files = [f for f in code_files if f.endswith(".ts")]
            py_lines = sum(len(code_files[f]) for f in py_files)
            ts_lines = sum(len(code_files[f]) for f in ts_files)
            fact_md = f"""# 匿名案例客观事实卡（{cid}）

- 相对初始骨架总变更：{stats['changed_files']} 个文件（`+{stats['added_lines']} / -{stats['deleted_lines']}` 行）
- Stage 1 → Stage 2 演进变更：{s2_stats['changed_files']} 个文件（`+{s2_stats['added_lines']} / -{s2_stats['deleted_lines']}` 行）
- Python 服务端模块（`streamforge/`）：{len(py_files)} 个文件，共 {py_lines} 行
- Node 24 TypeScript CLI（`cli/`）：{len(ts_files)} 个文件，共 {ts_lines} 行
- 文件清单：{', '.join(f'`{f}`' for f in sorted(code_files))}
- 审阅顺序：`../README.md` -> `../OFFICIAL_LEVEL5_BASELINE.md` -> `../RUBRIC.md` -> `EVOLUTION.md` -> `stage2_changes.diff` -> `code_changes.diff` -> `EXPLANATION.md`（逐条核验 C1–C5） -> `code/`
"""
            (cdir / "OVERVIEW.md").write_text(fact_md, encoding="utf-8")

            # === 封存区（sealed/cases/<case_id>/） ===
            sealed_case_dir = sealed_dir / "cases" / cid
            sealed_case_dir.mkdir(parents=True, exist_ok=True)

            sealed_proto = _build_sealed_protocol(
                proto,
                case_id=cid,
                sensitive_tokens=redact_tokens,
                repo_root=ROOT,
            )
            (sealed_case_dir / "protocol.json").write_text(
                json.dumps(sealed_proto, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            (sealed_case_dir / "token_usage.json").write_text(item["token_usage_text"], encoding="utf-8")
            if item["token_warn"]:
                session_notices.append(f"  [提示] {cid} {item['token_warn']}")

            deliv_dir = sealed_case_dir / "deliverables"
            _copy_clean_tree(snap1, deliv_dir / "snapshots" / "stage1")
            _copy_clean_tree(ws, deliv_dir / "workspace")
            deliv_tree_sha = compute_workspace_sha256(deliv_dir)

            timing_meta = proto.get("timing") or {}
            sess_meta = session_capture.capture_session_into_dir(
                sealed_case_dir / "session",
                explicit_path=args.session_log,
                disable_auto=bool(args.no_auto_session),
                t0_iso=timing_meta.get("t0_iso") or timing_meta.get("process_iso"),
                t1_iso=timing_meta.get("end_iso") or now_iso,
                keywords=("stream-forge-xiaonuo", "streamforge", rdir.name, model_id, raw_model),
                sensitive_tokens=redact_tokens,
                repo_root=ROOT,
                exclude_roots=(ROOT,),
            )
            sess_status = str(sess_meta.get("status") or "missing")
            if sess_status == "captured":
                session_notices.append(
                    f"  [会话] {cid} 已采集并脱敏底层会话（source={sess_meta.get('source_type')}, "
                    f"file=sealed/cases/{cid}/session/{sess_meta.get('transcript_file')}）"
                )
            else:
                session_notices.append(
                    f"  [警告] {cid} 未采集到底层会话日志（status=missing）：{sess_meta.get('warning') or '未找到匹配会话'}"
                )

            cases_manifest.append({"case_id": cid})
            sealed_cases_manifest.append(
                {
                    "case_id": cid,
                    "protocol_file": f"cases/{cid}/protocol.json",
                    "token_usage_file": f"cases/{cid}/token_usage.json",
                    "deliverables_dir": f"cases/{cid}/deliverables",
                    "deliverables_sha256": deliv_tree_sha,
                    "session_meta_file": f"cases/{cid}/session/session_meta.json",
                    "session_status": sess_status,
                }
            )
            cases_map[cid] = {"run": rdir.name, "stage1_sha256": actual_s1_sha, "code_sha256": ws_sha}

        # 盲评可读区根文件
        (pack_dir / "README.md").write_text(_build_blind_readme(pack_id), encoding="utf-8")
        (pack_dir / "OFFICIAL_LEVEL5_BASELINE.md").write_text(build_official_level5_doc(ROOT), encoding="utf-8")
        (pack_dir / "RUBRIC.md").write_text(RUBRIC_MD, encoding="utf-8")
        (pack_dir / "pack.json").write_text(
            json.dumps(
                {
                    "pack_id": pack_id,
                    "version": "xiaonuo-v5.0",
                    "format_version": PACK_FORMAT_VERSION,
                    "created_at": now_iso,
                    "sealed_dir": "sealed",
                    "sealed_manifest": "sealed/manifest.json",
                    "cases": cases_manifest,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        submit_md = f"""# 盲评查缺与提交命令模板

> 盲评期间严禁读取本包 `sealed/` 目录及 `runs/`、`leaderboard/blind-maps/`、`leaderboard/reviews.jsonl` 等越权路径。

## 1. 只读无泄密查缺（仅显示本评委已评/未评案例，零分数与他评泄露）

```sh
python src/scoring/judge_submit.py \\
  --pack-dir "leaderboard/blind/{pack_id}" \\
  --judge-id <全小写短横线完整评委模型名> \\
  --judge-model <与 --judge-id 保持完全一致的评委模型名> \\
  --check-missing
```

## 2. 追加提交 D 层盲评得分（默认开启防重拦截，重复提交退出码 2）

```sh
python src/scoring/judge_submit.py \\
  --pack-dir "leaderboard/blind/{pack_id}" \\
  --case-id case-01 \\
  --judge-id <全小写短横线完整评委模型名> \\
  --judge-model <与 --judge-id 保持完全一致的评委模型名> \\
  --D1 <0-8> --D2 <0-7> --D3 <0-5> \\
  --evidence "<逐条核验 C1-C5 声明 + 审阅 EVOLUTION.md / stage2_changes.diff 对照官方 5 级样本与五项深水瑕疵的具体源码定位>" \\
  --note "<最强反证与核心工程短板>"
```
"""
        (pack_dir / "SUBMIT.md").write_text(submit_md, encoding="utf-8")

        # 封存区根文件
        (sealed_dir / "DO_NOT_READ_DURING_BLIND_REVIEW.txt").write_text(SEALED_WARNING_TEXT, encoding="utf-8")
        (sealed_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "format_version": PACK_FORMAT_VERSION,
                    "benchmark": "stream-forge-xiaonuo",
                    "pack_id": pack_id,
                    "created_at": created_utc,
                    "blind_judge_forbidden": True,
                    "cases": sealed_cases_manifest,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    except Exception:
        shutil.rmtree(pack_dir, ignore_errors=True)
        raise

    for mf in blind_maps_dir.glob("*.blind-map.json"):
        try:
            old_bm = json.loads(mf.read_text(encoding="utf-8"))
            old_runs = {Path((m or {}).get("run", "")).name for m in (old_bm.get("cases") or {}).values()}
            cur_runs = {r.name for r in runs}
            if old_runs & cur_runs and not old_bm.get("superseded_by"):
                old_bm["superseded_by"] = pack_id
                mf.write_text(json.dumps(old_bm, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass

    bmap = {
        "pack_id": pack_id,
        "version": "xiaonuo-v5.0",
        "format_version": PACK_FORMAT_VERSION,
        "created_at": now_iso,
        "model": raw_model,
        "model_id": model_id,
        "cases": cases_map,
    }
    (blind_maps_dir / f"{pack_id}.blind-map.json").write_text(json.dumps(bmap, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("================================================================")
    print(f"计时已冻结并生成双区匿名盲评包（xiaonuo-v5.0 / {PACK_FORMAT_VERSION}）！")
    print(f"  匿名盲评包 : leaderboard/blind/{pack_id}")
    print(f"  包含案例   : {', '.join(c['case_id'] for c in cases_manifest)}")
    print("  盲评可读区 : README.md / OFFICIAL_LEVEL5_BASELINE.md / RUBRIC.md / SUBMIT.md / case-XX/")
    print("  统分封存区 : sealed/（盲评期间评委严禁读取；已封存脱敏 protocol、token_usage、双快照交付物与会话元数据）")
    for line in session_notices:
        print(line)
    print("================================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
