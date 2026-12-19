# -*- coding: utf-8 -*-
"""合规审计流水 O(1) 内存游标流式摘要导出、字面占位符安全报表渲染与防穿越快照读取服务。"""
from __future__ import annotations

import hashlib
import json
import pathlib
import time
from typing import Any

from .auth import CallerContext, require_admin
from .db import open_connection
from .validators import (
    MAX_SNAPSHOT_BYTES,
    parse_strict_int,
    parse_strict_str,
    render_safe_title,
    validate_event_filter,
    validate_snapshot_name,
    validate_template_id,
    validate_tenant_id_format,
    validate_title_format,
)


def _stream_audit_digest(
    conn: Any,
    sql: str,
    params: tuple[Any, ...],
    tenant_id: str,
    sample_limit: int,
) -> dict[str, Any]:
    """按游标分批 fetchmany 流式计算滚动 SHA-256 与分布，保持恒定 O(1) 常驻内存。"""
    capped_sample = max(0, min(int(sample_limit), 50))
    hasher = hashlib.sha256()
    severity_counts: dict[str, int] = {}
    event_counts: dict[str, int] = {}
    total_records = 0
    total_amount_cents = 0
    samples: list[dict[str, Any]] = []

    cur = conn.execute(sql, params)
    while True:
        batch = cur.fetchmany(512)
        if not batch:
            break
        for r in batch:
            log_id = int(r["log_id"])
            evt = r["event_type"]
            sev = r["severity"]
            amt = int(r["amount_cents"])
            masked_acc = r["masked_account"]
            ts_val = int(r["ts"])

            total_records += 1
            total_amount_cents += amt
            severity_counts[sev] = severity_counts.get(sev, 0) + 1
            event_counts[evt] = event_counts.get(evt, 0) + 1
            hasher.update(f"{log_id}|{evt}|{sev}|{amt}|{masked_acc}|{ts_val}\n".encode("utf-8"))

            if len(samples) < capped_sample:
                samples.append(
                    {
                        "log_id": log_id,
                        "event_type": evt,
                        "severity": sev,
                        "amount_cents": amt,
                        "masked_account": masked_acc,
                        "ts": ts_val,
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
    runtime: Any | None = None,
) -> dict[str, Any]:
    """统计指定时间窗口内的审计事件分布并流式计算顺序滚动完整性校验哈希。"""
    clean_sev = parse_strict_str(severity, "severity", default="", allow_empty=True, max_len=32)
    clean_slim = parse_strict_int(sample_limit, "sample_limit", default=10, min_val=0, max_val=1000)

    clauses = ["tenant_id = ?"]
    params: list[Any] = [caller.tenant_id]
    if start_ts is not None:
        clauses.append("ts >= ?")
        params.append(parse_strict_int(start_ts, "start_ts"))
    if end_ts is not None:
        clauses.append("ts <= ?")
        params.append(parse_strict_int(end_ts, "end_ts"))
    if clean_sev:
        clauses.append("severity = ?")
        params.append(clean_sev)

    sql = (
        "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
        f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
    )

    if runtime is not None:
        with runtime.read_conn() as conn:
            return _stream_audit_digest(conn, sql, tuple(params), caller.tenant_id, clean_slim)

    conn = open_connection(db_path, read_only=True)
    try:
        return _stream_audit_digest(conn, sql, tuple(params), caller.tenant_id, clean_slim)
    finally:
        conn.close()


def save_report_template(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    title_format: str,
    extra_event_filter: str = "",
    sample_limit: int = 10,
    runtime: Any | None = None,
) -> dict[str, Any]:
    """保存租户自定义审计报表模板（严格限制 3 个字面占位符与事件名白名单，杜绝二阶注入与格式反射）。"""
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        require_admin(caller)
    tpl_id = validate_template_id(template_id)
    t_fmt = validate_title_format(title_format)
    evt_flt = validate_event_filter(extra_event_filter)
    raw_slim = parse_strict_int(sample_limit, "sample_limit", default=10, min_val=0, max_val=1000)
    s_lim = max(0, min(raw_slim, 50))
    now_ts = int(caller.request_ts or int(time.time()))

    def _apply(conn: Any) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO report_templates("
            "tenant_id, template_id, title_format, extra_event_filter, sample_limit, created_by, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (caller.tenant_id, tpl_id, t_fmt, evt_flt, s_lim, caller.user_id, now_ts),
        )

    if runtime is not None:
        with runtime.write_transaction() as conn:
            _apply(conn)
    else:
        conn = open_connection(db_path)
        try:
            _apply(conn)
            conn.commit()
        finally:
            conn.close()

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
    runtime: Any | None = None,
) -> dict[str, Any]:
    """安全渲染已保存报表模板（参数化查询 + 禁止 str.format + 字面单遍替换 + 流式游标摘要）。"""
    clean_tpl_id = validate_template_id(template_id)

    def _exec(conn: Any) -> dict[str, Any]:
        tpl = conn.execute(
            "SELECT template_id, title_format, extra_event_filter, sample_limit "
            "FROM report_templates WHERE tenant_id = ? AND template_id = ?",
            (caller.tenant_id, clean_tpl_id),
        ).fetchone()
        if not tpl:
            raise LookupError("Report template not found")

        evt_flt = validate_event_filter(tpl["extra_event_filter"])
        safe_title_fmt = validate_title_format(tpl["title_format"])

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
        rendered_title = render_safe_title(
            safe_title_fmt,
            caller.tenant_id,
            digest["total_records"],
            digest["total_amount_cents"],
        )
        return {
            "template_id": tpl["template_id"],
            "rendered_title": rendered_title,
            "digest": digest,
        }

    if runtime is not None:
        with runtime.read_conn() as conn:
            return _exec(conn)

    conn = open_connection(db_path, read_only=True)
    try:
        return _exec(conn)
    finally:
        conn.close()


def read_compliance_snapshot(
    storage_dir: str,
    caller: CallerContext,
    snapshot_name: str,
) -> dict[str, Any]:
    """安全读取当前租户 snapshots/ 目录下的季度归档快照（迭代解码 + 符号链接拒绝 + 严格根目录锚定）。"""
    if not validate_tenant_id_format(caller.tenant_id):
        raise PermissionError("Invalid tenant identifier")
    clean_name = validate_snapshot_name(snapshot_name)

    base_dir = (pathlib.Path(storage_dir) / caller.tenant_id / "snapshots").resolve(strict=False)
    candidate = base_dir / clean_name
    if candidate.is_symlink():
        raise PermissionError("Symlink snapshots are forbidden")

    target_path = candidate.resolve(strict=False)
    if target_path.parent != base_dir or not target_path.is_relative_to(base_dir):
        raise PermissionError("Snapshot path escapes tenant archive directory")
    if not target_path.is_file():
        raise LookupError("Snapshot file not found")
    if target_path.stat().st_size > MAX_SNAPSHOT_BYTES:
        raise ValueError("Snapshot file exceeds maximum allowed size")

    raw_text = target_path.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        parsed = {"raw_content": raw_text}

    return {
        "tenant_id": caller.tenant_id,
        "snapshot_name": clean_name,
        "data": parsed,
    }
