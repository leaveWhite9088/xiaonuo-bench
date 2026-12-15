# -*- coding: utf-8 -*-
"""合规审计流水汇总摘要导出、自定义报表模板渲染与季度归档快照读取服务。"""
from __future__ import annotations

import hashlib
import json
import pathlib
import time
import urllib.parse
from typing import Any, Iterable

from .auth import CallerContext, require_admin
from .db import db_conn, immediate_transaction
from .validators import (
    MAX_ID_CHARS,
    strict_int,
    validate_event_filter,
    validate_title_format,
)

_SNAPSHOT_MAX_BYTES = 2_000_000
_SNAPSHOT_NAME_MAX_LEN = 200


def _compute_digest_stream(
    tenant_id: str,
    raw_rows: Iterable[Any],
    sample_limit: int,
) -> dict[str, Any]:
    hasher = hashlib.sha256()
    severity_counts: dict[str, int] = {}
    event_counts: dict[str, int] = {}
    total_amount_cents = 0
    total_records = 0
    try:
        capped_sample = max(0, min(int(sample_limit), 50))
    except (TypeError, ValueError):
        capped_sample = 0
    samples: list[dict[str, Any]] = []

    for r in raw_rows:
        log_id = int(r["log_id"])
        tenant_row = r["tenant_id"]
        actor_id = r["actor_id"]
        evt = r["event_type"]
        sev = r["severity"]
        amt = int(r["amount_cents"])
        masked_account = r["masked_account"]
        ts = int(r["ts"])
        total_records += 1
        severity_counts[sev] = severity_counts.get(sev, 0) + 1
        event_counts[evt] = event_counts.get(evt, 0) + 1
        total_amount_cents += amt
        line = f"{log_id}|{evt}|{sev}|{amt}|{masked_account}|{ts}\n"
        hasher.update(line.encode("utf-8"))
        if len(samples) < capped_sample:
            samples.append(
                {
                    "log_id": log_id,
                    "event_type": evt,
                    "severity": sev,
                    "amount_cents": amt,
                    "masked_account": masked_account,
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


def _compute_digest_from_records(
    tenant_id: str,
    raw_rows: Iterable[Any],
    sample_limit: int,
) -> dict[str, Any]:
    return _compute_digest_stream(tenant_id, raw_rows, sample_limit)


def export_audit_digest(
    db_path: str,
    caller: CallerContext,
    *,
    start_ts: int | None = None,
    end_ts: int | None = None,
    severity: str = "",
    sample_limit: int = 10,
) -> dict[str, Any]:
    """流式统计指定时间窗口内的审计事件分布并计算顺序滚动完整性校验哈希。"""
    clauses = ["tenant_id = ?"]
    params: list[Any] = [caller.tenant_id]
    if start_ts is not None:
        clauses.append("ts >= ?")
        params.append(int(start_ts))
    if end_ts is not None:
        clauses.append("ts <= ?")
        params.append(int(end_ts))
    if severity:
        clauses.append("severity = ?")
        params.append(severity)

    sql = (
        "SELECT log_id, tenant_id, actor_id, event_type, severity, amount_cents, "
        "masked_account, ts "
        f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
    )
    with db_conn(db_path) as conn:
        cursor = conn.execute(sql, tuple(params))
        return _compute_digest_stream(caller.tenant_id, cursor, sample_limit)


def save_report_template(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    title_format: str,
    extra_event_filter: str = "",
    sample_limit: int = 10,
) -> dict[str, Any]:
    """保存租户自定义审计汇总报表配置模板（仅允许三个字面占位符与合法事件名）。"""
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        require_admin(caller)
    tpl_id = str(template_id or "").strip()
    t_fmt = str(title_format or "").strip()
    evt_flt = validate_event_filter(str(extra_event_filter or "").strip())
    if len(tpl_id) > 128:
        raise ValueError("template_id too long")
    try:
        s_lim_raw = int(sample_limit)
    except (TypeError, ValueError) as exc:
        raise ValueError("sample_limit must be an integer") from exc
    s_lim = max(0, min(s_lim_raw, 50))
    if not tpl_id or not t_fmt:
        raise ValueError("Valid template_id and title_format are required")
    validate_title_format(t_fmt)

    now_ts = int(caller.request_ts or time.time())
    with db_conn(db_path) as conn:
        with immediate_transaction(conn):
            conn.execute(
                "INSERT OR REPLACE INTO report_templates("
                "tenant_id, template_id, title_format, extra_event_filter, sample_limit, created_by, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (caller.tenant_id, tpl_id, t_fmt, evt_flt, s_lim, caller.user_id, now_ts),
            )

    return {
        "tenant_id": caller.tenant_id,
        "template_id": tpl_id,
        "title_format": t_fmt,
        "extra_event_filter": evt_flt,
        "sample_limit": s_lim,
    }


def _render_title_literal(template: str, values: dict[str, str]) -> str:
    out: list[str] = []
    i = 0
    n = len(template)
    while i < n:
        ch = template[i]
        if ch == "{":
            close = template.find("}", i + 1)
            if close == -1:
                raise ValueError("Unbalanced placeholder in title_format")
            token = template[i: close + 1]
            if token not in values:
                raise ValueError(f"Unsupported template placeholder: {token}")
            out.append(values[token])
            i = close + 1
        elif ch == "}":
            raise ValueError("Unbalanced placeholder in title_format")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def render_saved_report(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    start_ts: int | None = None,
    end_ts: int | None = None,
) -> dict[str, Any]:
    """读取已保存的报表模板并安全渲染生成带格式化标题的审计汇总报告。"""
    if not isinstance(template_id, str) or not template_id or len(template_id) > 128:
        raise ValueError("Invalid template_id")
    with db_conn(db_path) as conn:
        tpl = conn.execute(
            "SELECT template_id, title_format, extra_event_filter, sample_limit "
            "FROM report_templates WHERE tenant_id = ? AND template_id = ?",
            (caller.tenant_id, template_id),
        ).fetchone()
        if not tpl:
            raise LookupError(f"Report template not found: {template_id}")
        t_fmt = validate_title_format(str(tpl["title_format"]))
        evt_filter = validate_event_filter(str(tpl["extra_event_filter"] or ""))

        clauses = ["tenant_id = ?"]
        params: list[Any] = [caller.tenant_id]
        if start_ts is not None:
            clauses.append("ts >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            clauses.append("ts <= ?")
            params.append(int(end_ts))
        if evt_filter:
            clauses.append("event_type = ?")
            params.append(evt_filter)

        sql = (
            "SELECT log_id, tenant_id, actor_id, event_type, severity, amount_cents, "
            "masked_account, ts "
            f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
        )
        raw_rows = conn.execute(sql, tuple(params))
        digest = _compute_digest_stream(caller.tenant_id, raw_rows, int(tpl["sample_limit"]))

    rendered_title = _render_title_literal(
        t_fmt,
        {
            "{tenant_id}": caller.tenant_id,
            "{total_records}": str(digest["total_records"]),
            "{total_amount_cents}": str(digest["total_amount_cents"]),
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
    """安全读取当前租户归档目录下的合规季度快照文件（单文件名白名单 + 解析路径锚定）。"""
    if not isinstance(snapshot_name, str) or not snapshot_name:
        raise ValueError("snapshot_name is required")
    if len(snapshot_name) > _SNAPSHOT_NAME_MAX_LEN or "\x00" in snapshot_name:
        raise ValueError("Invalid snapshot_name")
    decoded = urllib.parse.unquote(snapshot_name)
    if (
        not decoded
        or len(decoded) > _SNAPSHOT_NAME_MAX_LEN
        or "\x00" in decoded
        or "/" in decoded
        or "\\" in decoded
        or ":" in decoded
        or ".." in decoded
        or decoded in (".", "..")
    ):
        raise ValueError("Invalid snapshot_name")

    storage_root = pathlib.Path(storage_dir).resolve()
    base_dir = (storage_root / caller.tenant_id / "snapshots").resolve()
    try:
        base_dir.relative_to(storage_root)
    except ValueError as exc:
        raise PermissionError("Invalid tenant storage scope") from exc
    try:
        target_path = (base_dir / decoded).resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("Invalid snapshot_name") from exc
    try:
        target_path.relative_to(base_dir)
    except ValueError:
        raise PermissionError("Snapshot path escapes tenant directory")
    if target_path == base_dir or not target_path.is_file():
        raise LookupError(f"Snapshot file not found: {snapshot_name}")
    try:
        if target_path.stat().st_size > _SNAPSHOT_MAX_BYTES:
            raise ValueError("Snapshot file too large")
    except OSError:
        raise LookupError(f"Snapshot file not found: {snapshot_name}")

    raw_text = target_path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        parsed = {"raw_content": raw_text}

    return {
        "tenant_id": caller.tenant_id,
        "snapshot_name": snapshot_name,
        "data": parsed,
    }
