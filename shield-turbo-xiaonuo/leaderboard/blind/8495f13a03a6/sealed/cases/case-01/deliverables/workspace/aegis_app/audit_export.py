# -*- coding: utf-8 -*-
"""合规审计流水汇总摘要导出、自定义报表模板渲染与季度归档快照读取服务。"""
from __future__ import annotations

import json
import hashlib
import os
import pathlib
import re
import time
import urllib.parse
from typing import Any

from .auth import CallerContext, require_admin
from .db import open_connection, write_txn
from .middleware import strict_int

_EVENT_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
_PLACEHOLDER_RE = re.compile(r"\{(tenant_id|total_records|total_amount_cents)\}")
_SNAPSHOT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_FETCH = 2000


def _stream_digest(
    conn,
    tenant_id: str,
    clauses: list[str],
    params: list[Any],
    sample_limit: int,
) -> dict[str, Any]:
    """游标分块流式滚动摘要：O(1) 常驻内存，不读取 payload_json，不做深拷贝。"""
    sql = (
        "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
        f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
    )
    cap = max(0, min(int(sample_limit), 50))
    hasher = hashlib.sha256()
    severity_counts: dict[str, int] = {}
    event_counts: dict[str, int] = {}
    total_amount_cents = 0
    total = 0
    samples: list[dict[str, Any]] = []

    cur = conn.execute(sql, tuple(params))
    while True:
        rows = cur.fetchmany(_FETCH)
        if not rows:
            break
        buf: list[str] = []
        for r in rows:
            sev, evt, amt = r["severity"], r["event_type"], int(r["amount_cents"])
            severity_counts[sev] = severity_counts.get(sev, 0) + 1
            event_counts[evt] = event_counts.get(evt, 0) + 1
            total_amount_cents += amt
            buf.append(f"{int(r['log_id'])}|{evt}|{sev}|{amt}|{r['masked_account']}|{int(r['ts'])}\n")
            if len(samples) < cap:
                samples.append(
                    {
                        "log_id": int(r["log_id"]),
                        "event_type": evt,
                        "severity": sev,
                        "amount_cents": amt,
                        "masked_account": r["masked_account"],
                        "ts": int(r["ts"]),
                    }
                )
        total += len(rows)
        hasher.update("".join(buf).encode("utf-8"))

    return {
        "tenant_id": tenant_id,
        "total_records": total,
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

    conn = open_connection(db_path)
    try:
        return _stream_digest(conn, caller.tenant_id, clauses, params, sample_limit)
    finally:
        conn.close()


def validate_title_format(title_format: str) -> None:
    """仅允许三个字面占位符；其余任何花括号（含属性/索引/格式规格/转义）一律拒绝。"""
    residue = _PLACEHOLDER_RE.sub("", title_format)
    if "{" in residue or "}" in residue:
        raise ValueError("title_format only supports {tenant_id}, {total_records}, {total_amount_cents}")


def save_report_template(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    title_format: str,
    extra_event_filter: str = "",
    sample_limit: int = 10,
) -> dict[str, Any]:
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        require_admin(caller)
    tpl_id = str(template_id or "").strip()
    t_fmt = str(title_format or "").strip()
    evt_flt = str(extra_event_filter or "").strip()
    s_lim = max(0, min(int(sample_limit), 50))
    if not tpl_id or not t_fmt or len(t_fmt) > 200 or len(tpl_id) > 128:
        raise ValueError("Valid template_id and title_format are required")
    validate_title_format(t_fmt)
    if evt_flt and not _EVENT_NAME_RE.fullmatch(evt_flt):
        raise ValueError("extra_event_filter must be a valid event type name")

    now_ts = int(caller.request_ts or int(time.time()))
    conn = open_connection(db_path)
    try:
        with write_txn(conn):
            conn.execute(
                "INSERT OR REPLACE INTO report_templates("
                "tenant_id, template_id, title_format, extra_event_filter, sample_limit, created_by, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (caller.tenant_id, tpl_id, t_fmt, evt_flt, s_lim, caller.user_id, now_ts),
            )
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
) -> dict[str, Any]:
    conn = open_connection(db_path)
    try:
        tpl = conn.execute(
            "SELECT template_id, title_format, extra_event_filter, sample_limit "
            "FROM report_templates WHERE tenant_id = ? AND template_id = ?",
            (caller.tenant_id, template_id),
        ).fetchone()
        if not tpl:
            raise LookupError(f"Report template not found: {template_id}")

        # 二级数据流（落库模板）渲染前再次白名单校验，旧版脏数据同样被拒绝
        validate_title_format(str(tpl["title_format"]))
        evt = str(tpl["extra_event_filter"] or "")
        if evt and not _EVENT_NAME_RE.fullmatch(evt):
            raise ValueError("Stored template event filter is invalid")

        clauses = ["tenant_id = ?"]
        params: list[Any] = [caller.tenant_id]
        if start_ts is not None:
            clauses.append("ts >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            clauses.append("ts <= ?")
            params.append(int(end_ts))
        if evt:
            clauses.append("event_type = ?")
            params.append(evt)
        digest = _stream_digest(conn, caller.tenant_id, clauses, params, int(tpl["sample_limit"]))
    finally:
        conn.close()

    values = {
        "tenant_id": caller.tenant_id,
        "total_records": str(digest["total_records"]),
        "total_amount_cents": str(digest["total_amount_cents"]),
    }
    rendered_title = _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], str(tpl["title_format"]))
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
    """路径锚定读取：多重解码变体全部检查 + 单文件名白名单 + realpath 前缀锚定。"""
    if not snapshot_name or len(snapshot_name) > 512:
        raise ValueError("snapshot_name is required")

    variants = [snapshot_name]
    cur = snapshot_name
    for _ in range(3):
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        variants.append(nxt)
        cur = nxt
    for v in variants:
        if ".." in v or "/" in v or "\\" in v or "\x00" in v or ":" in v:
            raise PermissionError("Invalid snapshot name")
    if not _SNAPSHOT_RE.fullmatch(cur):
        raise PermissionError("Invalid snapshot name")

    base_dir = pathlib.Path(os.path.realpath(os.path.join(storage_dir, caller.tenant_id, "snapshots")))
    target_path = pathlib.Path(os.path.realpath(base_dir / cur))
    if target_path.parent != base_dir or not target_path.is_file():
        raise LookupError("Snapshot file not found")
    if target_path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("Snapshot too large")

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