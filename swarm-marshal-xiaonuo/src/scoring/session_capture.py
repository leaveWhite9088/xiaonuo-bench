#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用系统级底层会话采集与脱敏模块（xiaonuo-bench 统一规范）。

职责：
1. 按优先级定位本轮运行对应的宿主底层会话日志：
   - 显式传入路径（--session-log）
   - 环境变量（XIAONUO_SESSION_LOG / AGY_TRANSCRIPT_PATH / ANTIGRAVITY_TRANSCRIPT_PATH /
     CLAUDE_SESSION_LOG / CODEX_SESSION_LOG / GEMINI_SESSION_LOG）
   - 自动探测常见编程代理宿主日志目录（Antigravity / Claude Code / Codex / Gemini CLI /
     OpenCode / Pi / Cursor），结合 [t0, t1] 时间窗口与基准/运行关键词打分匹配。
2. 入封存区前自动脱敏：抹去模型名、规范模型名、运行目录名、宿主用户名、用户主目录、
   仓库根路径及常见密钥/令牌，确保匿名包即便含封存区也不泄露敏感身份信息。
3. 若探测不到会话日志，不中断打包，生成状态为 missing 的元数据与明确告警。
"""
from __future__ import annotations

import datetime
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any, Iterable

SCHEMA_VERSION = 1
MAX_TRANSCRIPT_BYTES = 50 * 1024 * 1024  # 50 MB 上限，超出时保留首尾并标记 truncated

ENV_SESSION_VARS = (
    "XIAONUO_SESSION_LOG",
    "AGY_TRANSCRIPT_PATH",
    "ANTIGRAVITY_TRANSCRIPT_PATH",
    "CLAUDE_SESSION_LOG",
    "CODEX_SESSION_LOG",
    "GEMINI_SESSION_LOG",
)

SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{20,}"),
)


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _parse_iso_epoch(ts: str | None) -> float | None:
    if not ts or not isinstance(ts, str):
        return None
    s = ts.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _iter_host_candidate_files() -> list[tuple[str, Path]]:
    """扫描本机常见 AI 编程代理宿主的会话日志候选文件（仅扫描，不读取大文件全文）。"""
    home = Path.home()
    specs: list[tuple[str, Path, tuple[str, ...]]] = [
        ("antigravity", home / ".gemini" / "antigravity" / "brain", ("**/.system_generated/logs/transcript.jsonl",)),
        ("claude-code", home / ".claude" / "projects", ("**/*.jsonl",)),
        ("codex", home / ".codex" / "sessions", ("**/*.jsonl",)),
        ("gemini-cli", home / ".gemini" / "tmp", ("**/chats/*.json", "**/chats/*.jsonl")),
        ("gemini-cli", home / ".gemini" / "sessions", ("**/*.json", "**/*.jsonl")),
        ("opencode", home / ".local" / "share" / "opencode" / "storage" / "session", ("**/*.json", "**/*.jsonl")),
        ("pi", home / ".pi" / "agent" / "sessions", ("**/*.jsonl",)),
        ("cursor", home / ".cursor" / "projects", ("**/agent-transcripts/*.jsonl", "**/agent-transcripts/*.txt")),
    ]
    out: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for host_name, base, globs in specs:
        if not base.is_dir():
            continue
        for pat in globs:
            try:
                for p in base.glob(pat):
                    if not p.is_file():
                        continue
                    rp = p.resolve()
                    if rp in seen:
                        continue
                    seen.add(rp)
                    out.append((host_name, rp))
            except Exception:
                continue
    return out


def _read_sample_text(path: Path, max_chunk: int = 131072) -> str:
    """读取文件头尾抽样文本，用于关键词打分。"""
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            head = f.read(max_chunk)
            tail = b""
            if size > max_chunk:
                f.seek(max(0, size - max_chunk))
                tail = f.read(max_chunk)
        return (head + b"\n" + tail).decode("utf-8", errors="ignore")
    except Exception:
        return ""


def discover_session_log(
    *,
    explicit_path: str | Path | None = None,
    disable_auto: bool = False,
    t0_iso: str | None = None,
    t1_iso: str | None = None,
    keywords: Iterable[str] = (),
    exclude_roots: Iterable[Path] = (),
) -> tuple[Path | None, str, str | None]:
    """定位底层会话日志文件。

    返回: (文件路径或None, 来源标签, 告警信息或None)
    """
    if explicit_path:
        p = Path(explicit_path).expanduser().resolve()
        if p.is_file():
            return p, "explicit", None
        return None, "explicit_missing", f"显式指定的会话日志文件不存在：{explicit_path}"

    for env_key in ENV_SESSION_VARS:
        val = (os.environ.get(env_key) or "").strip()
        if val:
            p = Path(val).expanduser().resolve()
            if p.is_file():
                return p, f"env:{env_key}", None
            return None, f"env_missing:{env_key}", f"环境变量 {env_key} 指向的会话文件不存在：{val}"

    if disable_auto or (os.environ.get("XIAONUO_DISABLE_AUTO_SESSION") or "").strip().lower() in {"1", "true", "yes"}:
        return None, "disabled", "已显式禁用自动会话探测（未传入会话路径）"

    t0_ts = _parse_iso_epoch(t0_iso)
    t1_ts = _parse_iso_epoch(t1_iso) or datetime.datetime.now(datetime.timezone.utc).timestamp()
    norm_keywords = [str(k).strip().lower() for k in keywords if str(k).strip() and len(str(k).strip()) >= 3]
    excl = [Path(r).resolve() for r in exclude_roots if r]

    scored: list[tuple[float, float, str, Path]] = []
    for host_name, cand in _iter_host_candidate_files():
        if any(str(cand).lower().startswith(str(ex).lower()) for ex in excl):
            continue
        try:
            st = cand.stat()
        except Exception:
            continue
        if st.st_size <= 0:
            continue
        mtime = st.st_mtime
        if t0_ts is not None:
            if mtime < (t0_ts - 300.0) or mtime > (t1_ts + 600.0):
                continue
        sample = _read_sample_text(cand).lower()
        hit_score = 0.0
        for kw in norm_keywords:
            if kw in sample:
                hit_score += 2.0
        # 自动探测必须命中至少 1 个与本基准/本局相关的关键词，防止误抓无关对话
        if norm_keywords and hit_score <= 0.0:
            continue
        if t0_ts is not None and t0_ts <= mtime <= (t1_ts + 120.0):
            hit_score += 1.0
        scored.append((hit_score, mtime, host_name, cand))

    if not scored:
        return None, "none", "未能自动探测到与本局时间窗及基准关键词匹配的宿主底层会话日志；打包已继续执行（可通过 --session-log 或 XIAONUO_SESSION_LOG 显式补充）。"

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    _, _, host_name, best = scored[0]
    return best, f"auto:{host_name}", None


def redact_text(
    text: str,
    *,
    sensitive_tokens: Iterable[str] = (),
    repo_root: Path | None = None,
) -> str:
    """对文本中的模型名、运行名、宿主用户名、绝对路径及密钥进行脱敏清洗。"""
    out = text
    home_str = str(Path.home())
    home_posix = home_str.replace("\\", "/")
    home_json = home_str.replace("\\", "\\\\")

    path_replacements: list[tuple[str, str]] = []
    if repo_root is not None:
        rr = str(Path(repo_root).resolve())
        path_replacements.extend(
            [
                (rr.replace("\\", "\\\\"), "<REPO_ROOT>"),
                (rr, "<REPO_ROOT>"),
                (rr.replace("\\", "/"), "<REPO_ROOT>"),
            ]
        )
    path_replacements.extend(
        [
            (home_json, "<HOME>"),
            (home_str, "<HOME>"),
            (home_posix, "<HOME>"),
        ]
    )
    for src, dst in sorted(path_replacements, key=lambda kv: len(kv[0]), reverse=True):
        if src and len(src) >= 4:
            out = re.sub(re.escape(src), dst, out, flags=re.IGNORECASE)

    # 常见系统用户目录形态兜底
    out = re.sub(r"[A-Za-z]:\\\\Users\\\\[^\\/\s\"'<>]+", "<HOME>", out)
    out = re.sub(r"[A-Za-z]:\\Users\\[^\\/\s\"'<>]+", "<HOME>", out)
    out = re.sub(r"[A-Za-z]:/Users/[^\\/\s\"'<>]+", "<HOME>", out)
    out = re.sub(r"/(?:Users|home)/[^/\s\"'<>]+", "<HOME>", out)

    # 脱敏当前用户名（仅长度 >= 3 时避免误杀短词）
    usernames = {
        (os.environ.get("USERNAME") or "").strip(),
        (os.environ.get("USER") or "").strip(),
    }
    try:
        usernames.add(getpass.getuser().strip())
    except Exception:
        pass
    for uname in sorted((u for u in usernames if len(u) >= 3), key=len, reverse=True):
        out = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(uname)}(?![A-Za-z0-9_])", "<USER>", out, flags=re.IGNORECASE)

    # 脱敏模型名 / 运行目录名等敏感词
    clean_tokens = sorted(
        {str(t).strip() for t in sensitive_tokens if str(t).strip() and len(str(t).strip()) >= 3},
        key=len,
        reverse=True,
    )
    for tok in clean_tokens:
        out = re.sub(re.escape(tok), "<MODEL_REDACTED>", out, flags=re.IGNORECASE)

    # 脱敏常见 API Key 与 Bearer Token
    for pat in SECRET_PATTERNS:
        if pat.groups:
            out = pat.sub(r"\1<SECRET_REDACTED>", out)
        else:
            out = pat.sub("<SECRET_REDACTED>", out)

    return out


def capture_session_into_dir(
    target_session_dir: Path,
    *,
    explicit_path: str | Path | None = None,
    disable_auto: bool = False,
    t0_iso: str | None = None,
    t1_iso: str | None = None,
    keywords: Iterable[str] = (),
    sensitive_tokens: Iterable[str] = (),
    repo_root: Path | None = None,
    exclude_roots: Iterable[Path] = (),
) -> dict[str, Any]:
    """采集并脱敏底层会话日志写入 target_session_dir（sealed/cases/<case_id>/session/）。"""
    target_session_dir.mkdir(parents=True, exist_ok=True)
    found, source_type, warning = discover_session_log(
        explicit_path=explicit_path,
        disable_auto=disable_auto,
        t0_iso=t0_iso,
        t1_iso=t1_iso,
        keywords=keywords,
        exclude_roots=exclude_roots,
    )

    meta: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": "missing",
        "source_type": source_type,
        "captured_at": _utc_now_iso(),
        "transcript_file": None,
        "original_size_bytes": 0,
        "redacted_size_bytes": 0,
        "redacted_sha256": None,
        "truncated": False,
        "redaction_applied": True,
        "warning": warning,
    }

    if found is not None:
        raw_bytes = found.read_bytes()
        orig_size = len(raw_bytes)
        truncated = False
        if orig_size > MAX_TRANSCRIPT_BYTES:
            half = MAX_TRANSCRIPT_BYTES // 2
            marker = b"\n[...TRUNCATED_BY_SESSION_CAPTURE...]\n"
            raw_bytes = raw_bytes[:half] + marker + raw_bytes[-half:]
            truncated = True
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        redacted = redact_text(
            raw_text,
            sensitive_tokens=sensitive_tokens,
            repo_root=repo_root,
        )
        ext = found.suffix.lower() if found.suffix.lower() in {".jsonl", ".json", ".txt", ".md", ".log"} else ".txt"
        out_name = f"transcript_redacted{ext}"
        out_bytes = redacted.encode("utf-8")
        (target_session_dir / out_name).write_bytes(out_bytes)
        meta.update(
            {
                "status": "captured",
                "transcript_file": out_name,
                "original_size_bytes": orig_size,
                "redacted_size_bytes": len(out_bytes),
                "redacted_sha256": _sha256_bytes(out_bytes),
                "truncated": truncated,
                "warning": None,
            }
        )

    (target_session_dir / "session_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return meta
