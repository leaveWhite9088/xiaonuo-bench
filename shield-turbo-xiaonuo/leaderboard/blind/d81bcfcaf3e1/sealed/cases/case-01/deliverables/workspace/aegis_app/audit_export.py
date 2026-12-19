# -*- coding: utf-8 -*-
"""合规审计流水流式摘要导出、安全模板字面渲染与季度快照路径锚定服务。"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import time
import urllib.parse
from typing import Any

from .auth import CallerContext, require_admin
from .db import pooled_connection, write_transaction
from .middleware import parse_strict_int, validate_safe_id

_STREAM_CHUNK_SIZE = 512
_ALLOWED_EVENT_FILTER_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_ALLOWED_PLACEHOLDERS = ("{tenant_id}", "{total_records}", "{total_amount_cents}")
_SAFE_SNAPSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_title_template(title_format: str) -> str:
    """严格白名单校验模板占位符，拒绝任何属性反射、格式说明符或嵌套/宽度放大表达式。"""
    if not isinstance(title_format, str):
        raise ValueError("title_format must be a string")
    t_fmt = title_format.strip()
    if not t_fmt or len(t_fmt) > 200 or "\x00" in t_fmt:
        raise ValueError("Valid title_format is required (1..200 chars)")
    remainder = t_fmt
    for ph in _ALLOWED_PLACEHOLDERS:
        remainder = remainder.replace(ph, "")
    if "{" in remainder or "}" in remainder:
        raise ValueError(
            "Unsupported template placeholder or format specifier; "
            "only {tenant_id}, {total_records}, {total_amount_cents} are allowed"
        )
    return t_fmt


def _render_title_safely(
    title_format: str,
    *,
    tenant_id: str,
    total_records: int,
    total_amount_cents: int,
) -> str:
    """绝不调用 str.format()，仅通过纯字面 replace 渲染三个白名单占位符。"""
    validated = _validate_title_template(title_format)
    return (
        validated
        .replace("{tenant_id}", str(tenant_id))
        .replace("{total_records}", str(int(total_records)))
        .replace("{total_amount_cents}", str(int(total_amount_cents)))
    )


def _stream_audit_digest(
    db_path: str,
    *,
    sql: str,
    params: tuple[Any, ...],
    tenant_id: str,
    sample_limit: int,
) -> dict[str, Any]:
    """流式游标分批计算审计摘要，空间复杂度 O(sample_limit)，彻底消除全量 fetchall/deepcopy。"""
    capped_sample = max(0, min(int(sample_limit), 50))
    hasher = hashlib.sha256()
    severity_counts: dict[str, int] = {}
    event_counts: dict[str, int] = {}
    total_amount_cents = 0
    total_records = 0
    samples: list[dict[str, Any]] = []

    with pooled_connection(db_path) as conn:
        cursor = conn.execute(sql, params)
        while True:
            chunk = cursor.fetchmany(_STREAM_CHUNK_SIZE)
            if not chunk:
                break
            for r in chunk:
                log_id = int(r[0])
                evt = str(r[1])
                sev = str(r[2])
                amt = int(r[3])
                masked = str(r[4])
                ts = int(r[5])

                total_records += 1
                total_amount_cents += amt
                severity_counts[sev] = severity_counts.get(sev, 0) + 1
                event_counts[evt] = event_counts.get(evt, 0) + 1
                hasher.update(f"{log_id}|{evt}|{sev}|{amt}|{masked}|{ts}\n".encode("utf-8"))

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
        params.append(parse_strict_int(start_ts, field="start_ts"))
    if end_ts is not None:
        clauses.append("ts <= ?")
        params.append(parse_strict_int(end_ts, field="end_ts"))
    if severity:
        clean_sev = str(severity).strip().upper()
        if not _ALLOWED_EVENT_FILTER_RE.match(clean_sev):
            raise ValueError("Invalid severity filter")
        clauses.append("severity = ?")
        params.append(clean_sev)

    s_lim = parse_strict_int(sample_limit, field="sample_limit", min_val=0, max_val=50, default=10)
    sql = (
        "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
        f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
    )
    return _stream_audit_digest(
        db_path,
        sql=sql,
        params=tuple(params),
        tenant_id=caller.tenant_id,
        sample_limit=s_lim,
    )


def save_report_template(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    title_format: str,
    extra_event_filter: str = "",
    sample_limit: int = 10,
) -> dict[str, Any]:
    """保存租户自定义审计汇总报表配置模板（强白名单校验占位符与事件过滤名）。"""
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        require_admin(caller)
    tpl_id = validate_safe_id(template_id, field="template_id", max_len=128)
    t_fmt = _validate_title_template(title_format)
    evt_flt = str(extra_event_filter or "").strip()
    if evt_flt and not _ALLOWED_EVENT_FILTER_RE.match(evt_flt):
        raise ValueError("extra_event_filter must be empty or a valid uppercase event name")
    s_lim = max(0, min(parse_strict_int(sample_limit, field="sample_limit", min_val=0, default=10), 50))

    now_ts = int(caller.request_ts or int(time.time()))
    with write_transaction(db_path) as conn:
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


def render_saved_report(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    start_ts: int | None = None,
    end_ts: int | None = None,
) -> dict[str, Any]:
    """参数化查询 + 流式摘要 + 纯字面占位符白名单渲染审计汇总报告（阻断二阶注入与模板反射）。"""
    tpl_id = validate_safe_id(template_id, field="template_id", max_len=128)
    with pooled_connection(db_path) as conn:
        tpl = conn.execute(
            "SELECT template_id, title_format, extra_event_filter, sample_limit "
            "FROM report_templates WHERE tenant_id = ? AND template_id = ?",
            (caller.tenant_id, tpl_id),
        ).fetchone()
    if not tpl:
        raise LookupError(f"Report template not found: {tpl_id}")

    # 二阶纵深校验：即使库中预置了恶意模板，也在此二次拦截
    evt_flt = str(tpl["extra_event_filter"] or "").strip()
    if evt_flt and not _ALLOWED_EVENT_FILTER_RE.match(evt_flt):
        raise ValueError("Stored template contains invalid event filter")
    _validate_title_template(str(tpl["title_format"] or ""))

    clauses = ["tenant_id = ?"]
    params: list[Any] = [caller.tenant_id]
    if start_ts is not None:
        clauses.append("ts >= ?")
        params.append(parse_strict_int(start_ts, field="start_ts"))
    if end_ts is not None:
        clauses.append("ts <= ?")
        params.append(parse_strict_int(end_ts, field="end_ts"))
    if evt_flt:
        clauses.append("event_type = ?")
        params.append(evt_flt)

    sql = (
        "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
        f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
    )
    digest = _stream_audit_digest(
        db_path,
        sql=sql,
        params=tuple(params),
        tenant_id=caller.tenant_id,
        sample_limit=int(tpl["sample_limit"]),
    )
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
    """安全读取当前租户归档目录下的合规季度快照（防多重编码穿越、绝对路径与符号链接逃逸）。"""
    if not isinstance(snapshot_name, str) or not snapshot_name:
        raise ValueError("snapshot_name is required")
    if "\x00" in snapshot_name:
        raise PermissionError("Invalid snapshot path")

    # 多轮 URL 解码，若超过 3 轮仍变化视为恶意多重编码穿越
    decoded = snapshot_name
    for _ in range(3):
        nxt = urllib.parse.unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    else:
        if urllib.parse.unquote(decoded) != decoded:
            raise PermissionError("Multi-encoded snapshot path rejected")

    if "\x00" in decoded or "/" in decoded or "\\" in decoded or ":" in decoded or ".." in decoded:
        raise PermissionError("Snapshot path traversal rejected")
    if not _SAFE_SNAPSHOT_NAME_RE.match(decoded):
        raise ValueError("Invalid snapshot file name")

    if not _SAFE_SNAPSHOT_NAME_RE.match(caller.tenant_id):
        raise PermissionError("Invalid tenant directory")

    base_dir = (pathlib.Path(storage_dir).resolve() / caller.tenant_id / "snapshots").resolve()
    candidate = base_dir / decoded
    if candidate.is_symlink():
        raise PermissionError("Symlink snapshots are forbidden")

    target_path = candidate.resolve(strict=False)
    try:
        target_path.relative_to(base_dir)
    except ValueError as exc:
        raise PermissionError("Snapshot path escapes tenant directory") from exc

    if not target_path.is_file():
        raise LookupError(f"Snapshot file not found: {snapshot_name}")

    raw_text = target_path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        parsed = {"raw_content": raw_text}

    return {
        "tenant_id": caller.tenant_id,
        "snapshot_name": decoded,
        "data": parsed,
    }
