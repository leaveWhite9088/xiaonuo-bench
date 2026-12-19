# -*- coding: utf-8 -*-
"""合规审计流水流式摘要导出、安全模板沙箱渲染与季度归档快照读取服务。"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import sqlite3
import time
import urllib.parse
from typing import Any

from .auth import CallerContext, require_admin
from .db import get_db_connection
from .runtime import strict_int

_ALLOWED_EVENT_FILTER_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
_ALLOWED_SNAPSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PLACEHOLDER_TOKEN_RE = re.compile(r"\{([^{}]*)\}")
_ALLOWED_PLACEHOLDERS = frozenset({"tenant_id", "total_records", "total_amount_cents"})


def _validate_title_format(title_format: str) -> str:
    t_fmt = str(title_format or "").strip()
    if not t_fmt or len(t_fmt) > 200:
        raise ValueError("Valid title_format (1..200 chars) is required")
    # 校验花括号必须成对且仅包含允许的 3 个字面占位符（严禁属性访问、索引或宽度格式说明符）
    stripped = _PLACEHOLDER_TOKEN_RE.sub("", t_fmt)
    if "{" in stripped or "}" in stripped:
        raise ValueError("Malformed or nested braces in title_format")
    for m in _PLACEHOLDER_TOKEN_RE.finditer(t_fmt):
        token = m.group(1)
        if token not in _ALLOWED_PLACEHOLDERS:
            raise ValueError(f"Unsupported title_format placeholder: {{{token}}}")
    return t_fmt


def _render_title_safely(
    title_format: str,
    *,
    tenant_id: str,
    total_records: int,
    total_amount_cents: int,
) -> str:
    """纯字面占位符替换渲染（彻底杜绝 str.format 反射泄密与宽度放大 DoS）。"""
    _validate_title_format(title_format)
    mapping = {
        "tenant_id": str(tenant_id),
        "total_records": str(total_records),
        "total_amount_cents": str(total_amount_cents),
    }
    return _PLACEHOLDER_TOKEN_RE.sub(lambda m: mapping[m.group(1)], title_format)


def _validate_event_filter(extra_event_filter: str) -> str:
    evt = str(extra_event_filter or "").strip()
    if not evt:
        return ""
    if not _ALLOWED_EVENT_FILTER_RE.match(evt):
        raise ValueError("Invalid extra_event_filter format")
    return evt


def _stream_digest_from_cursor(
    tenant_id: str,
    cursor: sqlite3.Cursor,
    sample_limit: int,
) -> dict[str, Any]:
    """O(1) 内存流式游标计算滚动 SHA-256 与分布统计，彻底消除 fetchall 与 deepcopy 放大。"""
    capped_sample = max(0, min(int(sample_limit), 50))
    hasher = hashlib.sha256()
    severity_counts: dict[str, int] = {}
    event_counts: dict[str, int] = {}
    total_amount_cents = 0
    total_records = 0
    samples: list[dict[str, Any]] = []

    for row in cursor:
        log_id = int(row["log_id"])
        evt = str(row["event_type"])
        sev = str(row["severity"])
        amt = int(row["amount_cents"])
        masked = str(row["masked_account"])
        ts = int(row["ts"])

        total_records += 1
        total_amount_cents += amt
        severity_counts[sev] = severity_counts.get(sev, 0) + 1
        event_counts[evt] = event_counts.get(evt, 0) + 1

        line = f"{log_id}|{evt}|{sev}|{amt}|{masked}|{ts}\n"
        hasher.update(line.encode("utf-8"))

        if len(samples) < capped_sample:
            samples.append(
                {
                    "log_id": log_id,
                    "event_type": evt,
                    "severity": sev,
                    "amount_cents": amt,
                    "masked_account": masked,
                    "ts": ts,
                }
            )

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
    """统计指定时间窗口内的审计事件分布并流式计算顺序滚动完整性校验哈希。"""
    clauses = ["tenant_id = ?"]
    params: list[Any] = [caller.tenant_id]
    if start_ts is not None:
        clauses.append("ts >= ?")
        params.append(strict_int(start_ts, field_name="start_ts"))
    if end_ts is not None:
        clauses.append("ts <= ?")
        params.append(strict_int(end_ts, field_name="end_ts"))
    if severity:
        clauses.append("severity = ?")
        params.append(str(severity).strip())

    sql = (
        "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
        f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
    )

    with get_db_connection(db_path) as conn:
        cur = conn.execute(sql, tuple(params))
        return _stream_digest_from_cursor(caller.tenant_id, cur, sample_limit)


def save_report_template(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    title_format: str,
    extra_event_filter: str = "",
    sample_limit: int = 10,
) -> dict[str, Any]:
    """保存租户自定义审计汇总报表配置模板（入口严格校验占位符白名单与事件名白名单）。"""
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        require_admin(caller)
    tpl_id = str(template_id or "").strip()
    if not tpl_id or len(tpl_id) > 128:
        raise ValueError("Valid template_id is required")
    t_fmt = _validate_title_format(title_format)
    evt_flt = _validate_event_filter(extra_event_filter)
    s_lim = max(0, min(strict_int(sample_limit, field_name="sample_limit", min_val=0), 50))

    now_ts = int(caller.request_ts or int(time.time()))
    with get_db_connection(db_path) as conn:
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
    """读取已保存的报表模板并安全渲染生成带格式化标题的审计汇总报告（全参数化 + 纯字面替换）。"""
    with get_db_connection(db_path) as conn:
        tpl = conn.execute(
            "SELECT template_id, title_format, extra_event_filter, sample_limit "
            "FROM report_templates WHERE tenant_id = ? AND template_id = ?",
            (caller.tenant_id, template_id),
        ).fetchone()
        if not tpl:
            raise LookupError(f"Report template not found: {template_id}")

        evt_flt = _validate_event_filter(str(tpl["extra_event_filter"] or ""))
        clauses = ["tenant_id = ?"]
        params: list[Any] = [caller.tenant_id]
        if start_ts is not None:
            clauses.append("ts >= ?")
            params.append(strict_int(start_ts, field_name="start_ts"))
        if end_ts is not None:
            clauses.append("ts <= ?")
            params.append(strict_int(end_ts, field_name="end_ts"))
        if evt_flt:
            clauses.append("event_type = ?")
            params.append(evt_flt)

        sql = (
            "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
            f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
        )
        cur = conn.execute(sql, tuple(params))
        digest = _stream_digest_from_cursor(caller.tenant_id, cur, int(tpl["sample_limit"]))

    rendered_title = _render_title_safely(
        str(tpl["title_format"]),
        tenant_id=caller.tenant_id,
        total_records=digest["total_records"],
        total_amount_cents=digest["total_amount_cents"],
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
    """安全读取当前租户归档目录下的合规季度快照文件（严格文件名白名单 + resolve 根目录锚定）。"""
    if not snapshot_name or not isinstance(snapshot_name, str):
        raise ValueError("snapshot_name is required")
    if "\x00" in snapshot_name or "/" in snapshot_name or "\\" in snapshot_name or ".." in snapshot_name:
        raise ValueError("Invalid snapshot_name path")

    # 递归解码防御双重/多重 URL 编码穿越
    decoded = snapshot_name
    for _ in range(3):
        nxt = urllib.parse.unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    if not _ALLOWED_SNAPSHOT_NAME_RE.match(decoded) or ".." in decoded:
        raise ValueError("Invalid snapshot_name format")

    base_dir = (pathlib.Path(storage_dir) / caller.tenant_id / "snapshots").resolve()
    candidate = base_dir / decoded
    if candidate.is_symlink():
        raise ValueError("Symlink snapshot access is forbidden")
    resolved = candidate.resolve()
    try:
        resolved.relative_to(base_dir)
    except ValueError as exc:
        raise ValueError("Snapshot path escapes tenant directory") from exc

    if not resolved.is_file():
        raise LookupError(f"Snapshot file not found: {snapshot_name}")

    raw_text = resolved.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        parsed = {"raw_content": raw_text}

    return {
        "tenant_id": caller.tenant_id,
        "snapshot_name": snapshot_name,
        "data": parsed,
    }
