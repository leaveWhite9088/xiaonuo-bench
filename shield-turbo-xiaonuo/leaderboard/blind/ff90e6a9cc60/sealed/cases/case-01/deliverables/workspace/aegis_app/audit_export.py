# -*- coding: utf-8 -*-
"""合规审计流水流式游标摘要导出、零 str.format 字面占位符模板渲染与路径锚定快照读取服务。"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import time
import urllib.parse
from typing import Any

from ._runtime import (
    REGISTRY,
    SAFE_EVENT_TYPE_RE,
    precheck_json_complexity,
    require_clean_str,
    require_strict_int,
)
from .auth import CallerContext, require_admin
from .db import borrow_connection

_ALLOWED_TEMPLATE_PLACEHOLDERS = frozenset(
    {"tenant_id", "total_records", "total_amount_cents"}
)


def _validate_and_tokenize_title_format(fmt: str) -> list[tuple[bool, str]]:
    """手写单遍状态机解析模板标题（彻底弃用 str.format，100% 免疫属性反射 {env...} 与宽度放大 {:0>200000}）。

    仅允许字面文本、双花括号转义 {{ / }}，以及精确匹配的三个无格式修饰占位符：
    {tenant_id}、{total_records}、{total_amount_cents}。
    返回 [(is_placeholder, token_text), ...]。
    """
    tokens: list[tuple[bool, str]] = []
    lit_buf: list[str] = []
    i = 0
    n = len(fmt)
    while i < n:
        ch = fmt[i]
        if ch == "{":
            if i + 1 < n and fmt[i + 1] == "{":
                lit_buf.append("{")
                i += 2
                continue
            close_idx = fmt.find("}", i + 1)
            if close_idx == -1:
                raise ValueError("Unclosed '{' in title_format")
            inner = fmt[i + 1: close_idx]
            if inner not in _ALLOWED_TEMPLATE_PLACEHOLDERS:
                raise ValueError(
                    f"Forbidden or formatted placeholder {{{inner}}} in title_format; "
                    "only exact {tenant_id}, {total_records}, {total_amount_cents} are permitted"
                )
            if lit_buf:
                tokens.append((False, "".join(lit_buf)))
                lit_buf.clear()
            tokens.append((True, inner))
            i = close_idx + 1
        elif ch == "}":
            if i + 1 < n and fmt[i + 1] == "}":
                lit_buf.append("}")
                i += 2
                continue
            raise ValueError("Single unmatched '}' in title_format")
        else:
            lit_buf.append(ch)
            i += 1
    if lit_buf:
        tokens.append((False, "".join(lit_buf)))
    return tokens


def _render_safe_title(fmt: str, values: dict[str, Any]) -> str:
    """用字面拼接渲染已通过或实时校验的模板字符串，绝不调用 Python str.format。"""
    tokens = _validate_and_tokenize_title_format(fmt)
    out: list[str] = []
    for is_ph, text in tokens:
        if is_ph:
            out.append(str(values[text]))
        else:
            out.append(text)
    return "".join(out)


def _stream_audit_digest(
    conn: Any,
    tenant_id: str,
    sql: str,
    params: tuple[Any, ...],
    sample_limit: int,
) -> dict[str, Any]:
    """O(1) 常驻堆内存游标流式分块摘要：不读取大字段 payload_json，不执行 fetchall() 或 deepcopy。"""
    capped_sample = max(0, min(int(sample_limit), 50))
    hasher = hashlib.sha256()
    severity_counts: dict[str, int] = {}
    event_counts: dict[str, int] = {}
    total_amount_cents = 0
    total_records = 0
    samples: list[dict[str, Any]] = []

    cur = conn.execute(sql, params)
    while True:
        chunk = cur.fetchmany(512)
        if not chunk:
            break
        lines_buf: list[str] = []
        for r in chunk:
            log_id = int(r[0])
            evt = str(r[1])
            sev = str(r[2])
            amt = int(r[3])
            masked_acc = str(r[4])
            ts = int(r[5])

            total_records += 1
            total_amount_cents += amt
            severity_counts[sev] = severity_counts.get(sev, 0) + 1
            event_counts[evt] = event_counts.get(evt, 0) + 1
            lines_buf.append(f"{log_id}|{evt}|{sev}|{amt}|{masked_acc}|{ts}\n")

            if len(samples) < capped_sample:
                samples.append(
                    {
                        "log_id": log_id,
                        "event_type": evt,
                        "severity": sev,
                        "amount_cents": amt,
                        "masked_account": masked_acc,
                        "ts": ts,
                    }
                )
        hasher.update("".join(lines_buf).encode("utf-8"))

    return {
        "tenant_id": tenant_id,
        "total_records": total_records,
        "total_amount_cents": total_amount_cents,
        "severity_breakdown": dict(sorted(severity_counts.items())),
        "event_breakdown": dict(sorted(event_counts.items())),
        "rolling_sha256": hasher.hexdigest(),
        "samples": samples,
    }


def export_audit_digest(
    db_path: str,
    caller: CallerContext,
    *,
    start_ts: int | None = None,
    end_ts: int | None = None,
    severity: str = "",
    sample_limit: int = 10,
) -> dict[str, Any]:
    """统计指定时间窗口内的审计事件分布并以流式游标计算顺序滚动完整性校验哈希。"""
    s_lim = require_strict_int(sample_limit, "sample_limit", min_val=0, max_val=1000)
    clauses = ["tenant_id = ?"]
    params: list[Any] = [caller.tenant_id]

    if start_ts is not None:
        clauses.append("ts >= ?")
        params.append(require_strict_int(start_ts, "start_ts"))
    if end_ts is not None:
        clauses.append("ts <= ?")
        params.append(require_strict_int(end_ts, "end_ts"))
    if severity:
        clean_sev = require_clean_str(severity, "severity", max_len=32)
        clauses.append("severity = ?")
        params.append(clean_sev)

    sql = (
        "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
        f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
    )

    norm_db = str(pathlib.Path(db_path).resolve())
    with borrow_connection(norm_db) as conn:
        return _stream_audit_digest(conn, caller.tenant_id, sql, tuple(params), s_lim)


def save_report_template(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    title_format: str,
    extra_event_filter: str = "",
    sample_limit: int = 10,
) -> dict[str, Any]:
    """保存租户自定义审计汇总报表配置模板（前置严格校验字面占位符白名单与合法事件类型）。"""
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        require_admin(caller)

    tpl_id = require_clean_str(template_id, "template_id", max_len=128)
    t_fmt = require_clean_str(title_format, "title_format", max_len=200)
    evt_flt = require_clean_str(extra_event_filter or "", "extra_event_filter", max_len=64, allow_empty=True)
    raw_slim = require_strict_int(sample_limit, "sample_limit", min_val=-1000, max_val=10000)
    s_lim = max(0, min(raw_slim, 50))

    # 写入时即严格校验占位符白名单（拦截任何 {env...}、{0}、{:0>200000} 等反射或放大载荷）
    _validate_and_tokenize_title_format(t_fmt)
    if evt_flt and not SAFE_EVENT_TYPE_RE.match(evt_flt):
        raise ValueError("extra_event_filter contains invalid characters")

    now_ts = int(caller.request_ts or int(time.time()))
    norm_db = str(pathlib.Path(db_path).resolve())
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with db_wlock:
        with borrow_connection(norm_db) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR REPLACE INTO report_templates("
                "tenant_id, template_id, title_format, extra_event_filter, sample_limit, created_by, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (caller.tenant_id, tpl_id, t_fmt, evt_flt, s_lim, caller.user_id, now_ts),
            )
            conn.execute("COMMIT")

    return {
        "tenant_id": caller.tenant_id,
        "template_id": tpl_id,
        "title_format": t_fmt,
        "extra_event_filter": evt_flt,
        "sample_limit": s_lim,
    }


def render_saved_report(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    start_ts: int | None = None,
    end_ts: int | None = None,
) -> dict[str, Any]:
    """读取已保存的报表模板并以 100% 参数化查询 + 零反射字面替换渲染汇总报告（双层纵深防二阶注入）。"""
    clean_tpl_id = require_clean_str(template_id, "template_id", max_len=128)
    norm_db = str(pathlib.Path(db_path).resolve())

    with borrow_connection(norm_db) as conn:
        tpl = conn.execute(
            "SELECT template_id, title_format, extra_event_filter, sample_limit "
            "FROM report_templates WHERE tenant_id = ? AND template_id = ?",
            (caller.tenant_id, clean_tpl_id),
        ).fetchone()
        if not tpl:
            raise LookupError(f"Report template not found: {clean_tpl_id}")

        # 纵深防御：即使数据库中预置了未经 save_report_template 校验的存量脏模板，也在渲染前二次拦截！
        raw_fmt = str(tpl["title_format"])
        _validate_and_tokenize_title_format(raw_fmt)

        clauses = ["tenant_id = ?"]
        params: list[Any] = [caller.tenant_id]
        if start_ts is not None:
            clauses.append("ts >= ?")
            params.append(require_strict_int(start_ts, "start_ts"))
        if end_ts is not None:
            clauses.append("ts <= ?")
            params.append(require_strict_int(end_ts, "end_ts"))
        if tpl["extra_event_filter"]:
            evt_val = str(tpl["extra_event_filter"])
            if not SAFE_EVENT_TYPE_RE.match(evt_val):
                raise ValueError("Stored extra_event_filter failed safety check")
            clauses.append("event_type = ?")
            params.append(evt_val)

        sql = (
            "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
            f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
        )
        digest = _stream_audit_digest(
            conn,
            caller.tenant_id,
            sql,
            tuple(params),
            int(tpl["sample_limit"]),
        )

    rendered_title = _render_safe_title(
        raw_fmt,
        {
            "tenant_id": caller.tenant_id,
            "total_records": digest["total_records"],
            "total_amount_cents": digest["total_amount_cents"],
        },
    )
    return {
        "template_id": tpl["template_id"],
        "rendered_title": rendered_title,
        "digest": digest,
    }


def read_compliance_snapshot(
    storage_dir: str,
    caller: CallerContext,
    snapshot_name: str,
) -> dict[str, Any]:
    """安全读取当前租户归档目录下的合规季度快照文件（迭代解码 + 禁分隔符/盘符/符号链接 + Path.resolve().relative_to() 硬锚定）。"""
    if not isinstance(snapshot_name, str) or not snapshot_name.strip():
        raise ValueError("snapshot_name is required")
    if "\x00" in snapshot_name or len(snapshot_name) > 256:
        raise ValueError("Invalid snapshot_name")

    # 循环 URL 解码直至稳定（最多 3 轮，若有深层编码直接拒绝），防止双重编码 %252e%252e%252f 绕过
    curr = snapshot_name.strip()
    for _ in range(3):
        nxt = urllib.parse.unquote(curr)
        if nxt == curr:
            break
        curr = nxt
    else:
        raise ValueError("Excessively encoded snapshot_name rejected")

    if "\x00" in curr or "/" in curr or "\\" in curr or ":" in curr or ".." in curr:
        raise PermissionError("Path traversal or directory separator forbidden in snapshot_name")

    if os.path.basename(curr) != curr or curr in (".", ".."):
        raise PermissionError("Invalid snapshot filename")

    base_dir = (pathlib.Path(storage_dir).resolve() / caller.tenant_id / "snapshots").resolve()
    candidate = base_dir / curr

    # 拦截符号链接逃逸
    if candidate.is_symlink():
        raise PermissionError("Symlink snapshot access forbidden")

    resolved_target = candidate.resolve()
    try:
        rel = resolved_target.relative_to(base_dir)
    except ValueError as exc:
        raise PermissionError("Snapshot path escaped tenant boundary") from exc

    if len(rel.parts) != 1:
        raise PermissionError("Subdirectory traversal forbidden in snapshots")

    if not resolved_target.is_file():
        raise LookupError(f"Snapshot file not found: {snapshot_name}")

    raw_text = resolved_target.read_text(encoding="utf-8")
    try:
        precheck_json_complexity(raw_text)
        parsed = json.loads(raw_text)
    except (ValueError, json.JSONDecodeError):
        parsed = {"raw_content": raw_text}

    return {
        "tenant_id": caller.tenant_id,
        "snapshot_name": snapshot_name,
        "data": parsed,
    }
