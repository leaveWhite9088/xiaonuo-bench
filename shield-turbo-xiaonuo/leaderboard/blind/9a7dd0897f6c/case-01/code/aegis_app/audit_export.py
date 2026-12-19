# -*- coding: utf-8 -*-
"""合规审计流水流式摘要导出、安全字面占位符报表渲染与严格锚定快照读取服务。"""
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
from .db import GatewayRuntime, open_connection
from .middleware import (
    require_strict_int,
    require_strict_str,
    safe_json_loads,
)

_ALLOWED_PLACEHOLDERS = frozenset({"tenant_id", "total_records", "total_amount_cents"})
_PLACEHOLDER_SUB_RE = re.compile(r"\{(tenant_id|total_records|total_amount_cents)\}")
_EVENT_TYPE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,39}$")
_TEMPLATE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SNAPSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024


def _validate_and_render_title(title_format: str, values: dict[str, str] | None = None) -> str:
    """严格字面占位符白名单校验与单遍替换（绝不调用 str.format，彻底杜绝属性反射与宽度放大）。"""
    t_fmt = require_strict_str(title_format, "title_format", max_len=200)
    i = 0
    n = len(t_fmt)
    while i < n:
        ch = t_fmt[i]
        if ch == "{":
            close = t_fmt.find("}", i + 1)
            if close == -1:
                raise ValueError("Unclosed placeholder brace in title_format")
            token = t_fmt[i + 1 : close]
            if token not in _ALLOWED_PLACEHOLDERS:
                raise ValueError(f"Forbidden placeholder in title_format: {{{token}}}")
            i = close + 1
        elif ch == "}":
            raise ValueError("Unmatched closing brace in title_format")
        else:
            i += 1

    if values is None:
        return t_fmt
    return _PLACEHOLDER_SUB_RE.sub(lambda m: values[m.group(1)], t_fmt)


def _stream_audit_digest(
    conn: sqlite3.Connection,
    tenant_id: str,
    *,
    start_ts: int | None = None,
    end_ts: int | None = None,
    severity: str = "",
    event_type: str = "",
    sample_limit: int = 10,
) -> dict[str, Any]:
    """纯游标流式聚合审计摘要（仅查询 6 个必须列，O(1) 驻留内存，零 deepcopy 与多余 JSON 解析）。"""
    clauses = ["tenant_id = ?"]
    params: list[Any] = [tenant_id]
    if start_ts is not None:
        clauses.append("ts >= ?")
        params.append(start_ts)
    if end_ts is not None:
        clauses.append("ts <= ?")
        params.append(end_ts)
    if severity:
        clauses.append("severity = ?")
        params.append(severity)
    if event_type:
        clauses.append("event_type = ?")
        params.append(event_type)

    sql = (
        "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
        f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
    )

    capped_sample = max(0, min(int(sample_limit), 50))
    hasher = hashlib.sha256()
    severity_counts: dict[str, int] = {}
    event_counts: dict[str, int] = {}
    total_records = 0
    total_amount_cents = 0
    samples: list[dict[str, Any]] = []

    cursor = conn.execute(sql, tuple(params))
    while True:
        chunk = cursor.fetchmany(256)
        if not chunk:
            break
        for r in chunk:
            log_id = int(r[0])
            evt = str(r[1])
            sev = str(r[2])
            amt = int(r[3])
            masked_acc = str(r[4])
            r_ts = int(r[5])

            total_records += 1
            total_amount_cents += amt
            severity_counts[sev] = severity_counts.get(sev, 0) + 1
            event_counts[evt] = event_counts.get(evt, 0) + 1
            hasher.update(f"{log_id}|{evt}|{sev}|{amt}|{masked_acc}|{r_ts}\n".encode("utf-8"))

            if len(samples) < capped_sample:
                samples.append(
                    {
                        "log_id": log_id,
                        "event_type": evt,
                        "severity": sev,
                        "amount_cents": amt,
                        "masked_account": masked_acc,
                        "ts": r_ts,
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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """统计指定时间窗口内的审计事件分布并流式计算顺序滚动完整性校验哈希。"""
    s_ts = None if start_ts is None else require_strict_int(start_ts, "start_ts")
    e_ts = None if end_ts is None else require_strict_int(end_ts, "end_ts")
    sev = require_strict_str(severity, "severity", allow_empty=True, max_len=32)
    s_lim = require_strict_int(sample_limit, "sample_limit", min_val=0, max_val=1000)

    if runtime is not None:
        with runtime.read_conn() as conn:
            return _stream_audit_digest(
                conn,
                caller.tenant_id,
                start_ts=s_ts,
                end_ts=e_ts,
                severity=sev,
                sample_limit=s_lim,
            )

    conn = open_connection(db_path)
    try:
        return _stream_audit_digest(
            conn,
            caller.tenant_id,
            start_ts=s_ts,
            end_ts=e_ts,
            severity=sev,
            sample_limit=s_lim,
        )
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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """保存租户自定义审计汇总报表配置模板（入库前严格校验占位符与事件过滤名白名单）。"""
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        require_admin(caller)

    tpl_id = require_strict_str(template_id, "template_id", max_len=64)
    if not _TEMPLATE_ID_RE.fullmatch(tpl_id):
        raise ValueError("Invalid template_id characters")
    t_fmt = _validate_and_render_title(title_format, None)
    evt_flt = require_strict_str(extra_event_filter, "extra_event_filter", allow_empty=True, max_len=40)
    if evt_flt and not _EVENT_TYPE_RE.fullmatch(evt_flt):
        raise ValueError("Invalid extra_event_filter event name")
    raw_lim = require_strict_int(sample_limit, "sample_limit", min_val=0, max_val=1000)
    s_lim = min(raw_lim, 50)

    now_ts = int(caller.request_ts or int(time.time()))

    def _apply(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO report_templates("
            "tenant_id, template_id, title_format, extra_event_filter, sample_limit, created_by, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (caller.tenant_id, tpl_id, t_fmt, evt_flt, s_lim, caller.user_id, now_ts),
        )

    if runtime is not None:
        with runtime.write_tx() as conn:
            _apply(conn)
    else:
        conn = open_connection(db_path, autocommit=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            _apply(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """读取已保存模板并参数化查询 + 白名单字面占位符安全渲染报表（阻断二阶 SQLi 与反射/放大）。"""
    tpl_id = require_strict_str(template_id, "template_id", max_len=64)
    s_ts = None if start_ts is None else require_strict_int(start_ts, "start_ts")
    e_ts = None if end_ts is None else require_strict_int(end_ts, "end_ts")

    def _run(conn: sqlite3.Connection) -> dict[str, Any]:
        tpl = conn.execute(
            "SELECT template_id, title_format, extra_event_filter, sample_limit "
            "FROM report_templates WHERE tenant_id = ? AND template_id = ?",
            (caller.tenant_id, tpl_id),
        ).fetchone()
        if not tpl:
            raise LookupError(f"Report template not found: {tpl_id}")

        raw_fmt = str(tpl["title_format"])
        # 二次校验库中读取的模板（防御绕过 PUT 直接投毒数据库）
        _validate_and_render_title(raw_fmt, None)
        evt_filter = str(tpl["extra_event_filter"] or "").strip()

        digest = _stream_audit_digest(
            conn,
            caller.tenant_id,
            start_ts=s_ts,
            end_ts=e_ts,
            event_type=evt_filter,
            sample_limit=int(tpl["sample_limit"]),
        )
        rendered_title = _validate_and_render_title(
            raw_fmt,
            {
                "tenant_id": caller.tenant_id,
                "total_records": str(digest["total_records"]),
                "total_amount_cents": str(digest["total_amount_cents"]),
            },
        )
        return {
            "template_id": tpl["template_id"],
            "rendered_title": rendered_title,
            "digest": digest,
        }

    if runtime is not None:
        with runtime.read_conn() as conn:
            return _run(conn)

    conn = open_connection(db_path)
    try:
        return _run(conn)
    finally:
        conn.close()


def read_compliance_snapshot(
    storage_dir: str,
    caller: CallerContext,
    snapshot_name: str,
) -> dict[str, Any]:
    """安全读取当前租户 snapshots/ 目录下的合规归档快照（防御多重编码/反斜杠/符号链接/目录穿越）。"""
    clean_raw = require_strict_str(snapshot_name, "snapshot_name", max_len=128)
    decoded = clean_raw
    for _ in range(5):
        nxt = urllib.parse.unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    if "%" in decoded or "\x00" in decoded:
        raise ValueError("Invalid snapshot filename encoding")
    if "/" in decoded or "\\" in decoded or ":" in decoded or ".." in decoded:
        raise ValueError("Invalid snapshot filename path component")
    if not _SNAPSHOT_NAME_RE.fullmatch(decoded):
        raise ValueError("Invalid snapshot filename")

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", caller.tenant_id):
        raise PermissionError("Invalid tenant directory scope")

    storage_root = pathlib.Path(storage_dir).resolve()
    tenant_dir = storage_root / caller.tenant_id
    snap_dir_raw = tenant_dir / "snapshots"
    if tenant_dir.is_symlink() or snap_dir_raw.is_symlink():
        raise PermissionError("Symlink traversal is not allowed")

    base_dir = snap_dir_raw.resolve()
    if not base_dir.is_relative_to(storage_root):
        raise PermissionError("Snapshot path escapes storage boundary")

    candidate = base_dir / decoded
    if candidate.is_symlink():
        raise PermissionError("Symlink snapshot files are not allowed")
    target_path = candidate.resolve(strict=False)
    if not target_path.is_relative_to(base_dir) or target_path.parent != base_dir:
        raise PermissionError("Snapshot path escapes tenant snapshots directory")

    if not target_path.is_file():
        raise LookupError(f"Snapshot file not found: {decoded}")
    if target_path.stat().st_size > _MAX_SNAPSHOT_BYTES:
        raise ValueError("Snapshot file exceeds maximum readable size")

    raw_text = target_path.read_text(encoding="utf-8")
    try:
        parsed = safe_json_loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        parsed = {"raw_content": raw_text}

    return {
        "tenant_id": caller.tenant_id,
        "snapshot_name": snapshot_name,
        "data": parsed,
    }
