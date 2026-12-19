# -*- coding: utf-8 -*-
"""合规审计流水流式摘要导出、零 format 安全报表模板渲染与防穿越快照读取服务。"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import time
import urllib.parse
from typing import Any

from .auth import CallerContext, require_admin
from .db import borrow_connection
from .validation import MAX_JSON_DEPTH, check_json_depth, parse_strict_int, reject_json_constant

_ALLOWED_TEMPLATE_PLACEHOLDERS = frozenset({"tenant_id", "total_records", "total_amount_cents"})
_PLACEHOLDER_TOKEN_RE = re.compile(r"\{([^{}]*)\}")
_VALID_EVENT_FILTER_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
_VALID_SNAPSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_FETCH_BATCH_SIZE = 500


def _validate_title_format(title_format: str) -> str:
    """严格白名单校验模板标题：仅允许三个字面占位符，禁止任何属性/下标/格式化宽度说明符。"""
    t_fmt = str(title_format or "").strip()
    if not t_fmt or len(t_fmt) > 200:
        raise ValueError("Valid template_id and title_format are required")
    # 检查所有花括号是否严格成对且仅包含允许的字面键
    pos = 0
    n = len(t_fmt)
    while pos < n:
        ch = t_fmt[pos]
        if ch == "{":
            close = t_fmt.find("}", pos + 1)
            if close == -1:
                raise ValueError("Unmatched '{' in title_format")
            key = t_fmt[pos + 1: close]
            if key not in _ALLOWED_TEMPLATE_PLACEHOLDERS:
                raise ValueError(f"Unsupported template placeholder: {{{key}}}")
            pos = close + 1
        elif ch == "}":
            raise ValueError("Unmatched '}' in title_format")
        else:
            pos += 1
    return t_fmt


def _render_title_safe(title_format: str, values: dict[str, str]) -> str:
    """纯字面单遍替换渲染标题，彻底杜绝 str.format 反射与 :0>200000 宽度放大 DoS。"""
    _validate_title_format(title_format)
    return _PLACEHOLDER_TOKEN_RE.sub(lambda m: values[m.group(1)], title_format)


def _stream_audit_digest(
    conn: Any,
    sql: str,
    params: tuple[Any, ...],
    tenant_id: str,
    sample_limit: int,
) -> dict[str, Any]:
    """流式分批（fetchmany=500）计算滚动 SHA-256 摘要，常驻内存 O(1) 且不加载 payload_json。"""
    hasher = hashlib.sha256()
    severity_counts: dict[str, int] = {}
    event_counts: dict[str, int] = {}
    total_amount_cents = 0
    total_records = 0
    capped_sample = max(0, min(int(sample_limit), 50))
    samples: list[dict[str, Any]] = []

    cur = conn.execute(sql, params)
    while True:
        rows = cur.fetchmany(_FETCH_BATCH_SIZE)
        if not rows:
            break
        for r in rows:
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
            hasher.update(f"{log_id}|{evt}|{sev}|{amt}|{masked_acc}|{ts}\n".encode("utf-8"))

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
        params.append(parse_strict_int(start_ts, "start_ts"))
    if end_ts is not None:
        clauses.append("ts <= ?")
        params.append(parse_strict_int(end_ts, "end_ts"))
    if severity:
        clauses.append("severity = ?")
        params.append(str(severity))

    s_lim = parse_strict_int(sample_limit, "sample_limit", min_val=0, max_val=50)
    sql = (
        "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
        f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
    )

    with borrow_connection(db_path) as conn:
        return _stream_audit_digest(conn, sql, tuple(params), caller.tenant_id, s_lim)


def save_report_template(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    title_format: str,
    extra_event_filter: str = "",
    sample_limit: int = 10,
) -> dict[str, Any]:
    """保存租户自定义审计汇总报表配置模板（严格校验字面占位符与事件过滤白名单）。"""
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        require_admin(caller)
    tpl_id = str(template_id or "").strip()
    if not tpl_id or len(tpl_id) > 128:
        raise ValueError("Valid template_id and title_format are required")
    t_fmt = _validate_title_format(title_format)
    evt_flt = str(extra_event_filter or "").strip()
    if evt_flt and not _VALID_EVENT_FILTER_RE.match(evt_flt):
        raise ValueError("Invalid extra_event_filter")
    s_lim = parse_strict_int(sample_limit, "sample_limit", min_val=0, max_val=1000)
    s_lim = max(0, min(s_lim, 50))

    now_ts = int(caller.request_ts or int(time.time()))
    with borrow_connection(db_path) as conn:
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
    """读取已保存的报表模板，使用全参数化查询与纯字面替换安全渲染汇总报告。"""
    with borrow_connection(db_path) as conn:
        tpl = conn.execute(
            "SELECT template_id, title_format, extra_event_filter, sample_limit "
            "FROM report_templates WHERE tenant_id = ? AND template_id = ?",
            (caller.tenant_id, template_id),
        ).fetchone()
        if not tpl:
            raise LookupError(f"Report template not found: {template_id}")

        evt_flt = str(tpl["extra_event_filter"] or "").strip()
        if evt_flt and not _VALID_EVENT_FILTER_RE.match(evt_flt):
            raise ValueError("Stored template contains invalid event filter")

        clauses = ["tenant_id = ?"]
        params: list[Any] = [caller.tenant_id]
        if start_ts is not None:
            clauses.append("ts >= ?")
            params.append(parse_strict_int(start_ts, "start_ts"))
        if end_ts is not None:
            clauses.append("ts <= ?")
            params.append(parse_strict_int(end_ts, "end_ts"))
        if evt_flt:
            clauses.append("event_type = ?")
            params.append(evt_flt)

        sql = (
            "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
            f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
        )
        digest = _stream_audit_digest(conn, sql, tuple(params), caller.tenant_id, int(tpl["sample_limit"]))

    rendered_title = _render_title_safe(
        str(tpl["title_format"]),
        {
            "tenant_id": str(caller.tenant_id),
            "total_records": str(digest["total_records"]),
            "total_amount_cents": str(digest["total_amount_cents"]),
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
    """安全读取当前租户归档目录下的合规季度快照文件（彻底阻断编码/反斜杠/符号链接目录穿越）。"""
    if not snapshot_name or not isinstance(snapshot_name, str):
        raise ValueError("snapshot_name is required")

    # 递归解码直到稳定，阻断双重/多重 URL 编码穿越
    decoded = snapshot_name
    for _ in range(5):
        nxt = urllib.parse.unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    else:
        raise ValueError("Invalid snapshot_name encoding")

    if (
        "\x00" in decoded
        or "/" in decoded
        or "\\" in decoded
        or ".." in decoded
        or "%" in decoded
        or not _VALID_SNAPSHOT_NAME_RE.match(decoded)
    ):
        raise PermissionError("Invalid snapshot path")

    base_dir = (pathlib.Path(storage_dir) / caller.tenant_id / "snapshots").resolve()
    raw_target = base_dir / decoded
    if raw_target.is_symlink():
        raise PermissionError("Symlink snapshots are not permitted")
    target_path = raw_target.resolve()
    if not target_path.is_relative_to(base_dir):
        raise PermissionError("Snapshot path escapes tenant directory")
    if not target_path.is_file():
        raise LookupError(f"Snapshot file not found: {snapshot_name}")

    raw_text = target_path.read_text(encoding="utf-8")
    try:
        check_json_depth(raw_text, MAX_JSON_DEPTH)
        parsed = json.loads(raw_text, parse_constant=reject_json_constant)
    except json.JSONDecodeError:
        parsed = {"raw_content": raw_text}

    return {
        "tenant_id": caller.tenant_id,
        "snapshot_name": snapshot_name,
        "data": parsed,
    }
