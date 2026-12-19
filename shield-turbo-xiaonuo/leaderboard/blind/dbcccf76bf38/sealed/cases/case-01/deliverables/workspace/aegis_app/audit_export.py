# -*- coding: utf-8 -*-
"""合规审计流水 O(1) 流式摘要导出、防反射/防放大字面模板渲染与路径锚定季度快照读取服务。"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import time
import urllib.parse
from typing import Any

from .auth import CallerContext, require_admin
from .config import (
    ALLOWED_TITLE_PLACEHOLDERS,
    MAX_SNAPSHOT_BYTES,
    MAX_TITLE_FORMAT_LENGTH,
)
from .middleware import parse_strict_int, parse_strict_str
from .state import EngineContext, get_engine

_TEMPLATE_ID_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")
_EVENT_FILTER_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
_TENANT_ID_SAFE_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_SNAPSHOT_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")


def _validate_and_render_title(
    title_format: str,
    values: dict[str, str] | None = None,
) -> str:
    """严格白名单字面占位符扫描与渲染器（彻底杜绝 str.format 反射泄密与 :0>200000 宽度放大 DoS）。"""
    if not isinstance(title_format, str) or not title_format or len(title_format) > MAX_TITLE_FORMAT_LENGTH:
        raise ValueError(f"title_format must be a non-empty string (<= {MAX_TITLE_FORMAT_LENGTH} chars)")

    out_parts: list[str] = []
    idx = 0
    n = len(title_format)
    while idx < n:
        ch = title_format[idx]
        if ch == "{":
            matched_ph: str | None = None
            for ph in ALLOWED_TITLE_PLACEHOLDERS:
                if title_format.startswith(ph, idx):
                    matched_ph = ph
                    break
            if matched_ph is None:
                raise ValueError(
                    "Invalid title_format placeholder: only literal {tenant_id}, "
                    "{total_records}, {total_amount_cents} are permitted"
                )
            if values is not None:
                out_parts.append(values[matched_ph])
            else:
                out_parts.append(matched_ph)
            idx += len(matched_ph)
        elif ch == "}":
            raise ValueError("Invalid title_format: unmatched closing brace")
        else:
            next_brace = title_format.find("{", idx)
            next_close = title_format.find("}", idx)
            if next_brace == -1 and next_close == -1:
                out_parts.append(title_format[idx:])
                break
            if next_brace == -1:
                stop = next_close
            elif next_close == -1:
                stop = next_brace
            else:
                stop = next_brace if next_brace < next_close else next_close
            out_parts.append(title_format[idx:stop])
            idx = stop
    return "".join(out_parts)


def _stream_audit_digest(
    conn: Any,
    tenant_id: str,
    sql: str,
    params: tuple[Any, ...],
    sample_limit: int,
) -> dict[str, Any]:
    """基于覆盖索引 + fetchmany(1024) 游标流式聚合审计摘要，内存占用严格 O(1) 且零 payload 解析。"""
    capped_sample = max(0, min(int(sample_limit), 50))
    hasher = hashlib.sha256()
    hasher_update = hasher.update
    severity_counts: dict[str, int] = {}
    event_counts: dict[str, int] = {}
    total_records = 0
    total_amount_cents = 0
    samples: list[dict[str, Any]] = []

    cur = conn.execute(sql, params)
    while True:
        chunk = cur.fetchmany(1024)
        if not chunk:
            break
        for r in chunk:
            log_id = int(r[0])
            evt = str(r[1])
            sev = str(r[2])
            amt = int(r[3])
            masked_acc = str(r[4])
            ts_val = int(r[5])

            total_records += 1
            total_amount_cents += amt
            severity_counts[sev] = severity_counts.get(sev, 0) + 1
            event_counts[evt] = event_counts.get(evt, 0) + 1
            hasher_update(f"{log_id}|{evt}|{sev}|{amt}|{masked_acc}|{ts_val}\n".encode("utf-8"))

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
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """流式统计指定时间窗口内的审计事件分布并计算顺序滚动完整性校验哈希。"""
    s_lim = parse_strict_int(sample_limit, "sample_limit", min_val=0, default=10)
    sev = parse_strict_str(severity, "severity", required=False, max_len=32, default="")

    clauses = ["tenant_id = ?"]
    params: list[Any] = [caller.tenant_id]
    if start_ts is not None:
        clauses.append("ts >= ?")
        params.append(parse_strict_int(start_ts, "start_ts"))
    if end_ts is not None:
        clauses.append("ts <= ?")
        params.append(parse_strict_int(end_ts, "end_ts"))
    if sev:
        clauses.append("severity = ?")
        params.append(sev)

    sql = (
        "SELECT log_id, event_type, severity, amount_cents, masked_account, ts "
        f"FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
    )

    eng = engine if engine is not None else get_engine(db_path)
    with eng.pool.borrow() as conn:
        return _stream_audit_digest(conn, caller.tenant_id, sql, tuple(params), s_lim)


def save_report_template(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    title_format: str,
    extra_event_filter: str = "",
    sample_limit: int = 10,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """保存租户自定义审计汇总报表配置模板（入口严检字面占位符白名单与合法事件名）。"""
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        require_admin(caller)

    tpl_id = parse_strict_str(template_id, "template_id", max_len=64)
    if not _TEMPLATE_ID_RE.fullmatch(tpl_id):
        raise ValueError("template_id contains disallowed characters")

    t_fmt = parse_strict_str(title_format, "title_format", max_len=MAX_TITLE_FORMAT_LENGTH)
    _validate_and_render_title(t_fmt)

    evt_flt = parse_strict_str(
        extra_event_filter, "extra_event_filter", required=False, max_len=64, default=""
    )
    if evt_flt and not _EVENT_FILTER_RE.fullmatch(evt_flt):
        raise ValueError("extra_event_filter must be empty or an uppercase event identifier [A-Z0-9_]")

    raw_slim = parse_strict_int(sample_limit, "sample_limit", min_val=0, default=10)
    s_lim = max(0, min(raw_slim, 50))
    now_ts = int(caller.request_ts or int(time.time()))

    eng = engine if engine is not None else get_engine(db_path)
    with eng.pool.borrow() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT OR REPLACE INTO report_templates("
                "tenant_id, template_id, title_format, extra_event_filter, sample_limit, created_by, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (caller.tenant_id, tpl_id, t_fmt, evt_flt, s_lim, caller.user_id, now_ts),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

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
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """读取已保存报表模板并安全流式渲染（100% 参数化防二阶注入，零 str.format 调用）。"""
    tpl_id = parse_strict_str(template_id, "template_id", max_len=64)
    eng = engine if engine is not None else get_engine(db_path)

    with eng.pool.borrow() as conn:
        tpl = conn.execute(
            "SELECT template_id, title_format, extra_event_filter, sample_limit "
            "FROM report_templates WHERE tenant_id = ? AND template_id = ?",
            (caller.tenant_id, tpl_id),
        ).fetchone()
        if not tpl:
            raise LookupError(f"Report template not found: {tpl_id}")

        stored_title = str(tpl["title_format"])
        # 二次纵深防线：即使库内存在存量畸形模板，渲染前同样严格校验占位符白名单
        _validate_and_render_title(stored_title)

        clauses = ["tenant_id = ?"]
        params: list[Any] = [caller.tenant_id]
        if start_ts is not None:
            clauses.append("ts >= ?")
            params.append(parse_strict_int(start_ts, "start_ts"))
        if end_ts is not None:
            clauses.append("ts <= ?")
            params.append(parse_strict_int(end_ts, "end_ts"))

        evt_filter = str(tpl["extra_event_filter"] or "").strip()
        if evt_filter:
            clauses.append("event_type = ?")
            params.append(evt_filter)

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

    rendered_title = _validate_and_render_title(
        stored_title,
        values={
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
    """安全读取当前租户归档目录下的合规季度快照文件（彻底阻断多变体路径穿越、双重编码与符号链接逃逸）。"""
    if not isinstance(snapshot_name, str) or not snapshot_name:
        raise ValueError("snapshot_name is required")
    if len(snapshot_name) > 128 or "\x00" in snapshot_name:
        raise PermissionError("Invalid snapshot_name")
    if not _TENANT_ID_SAFE_RE.fullmatch(caller.tenant_id):
        raise PermissionError("Invalid tenant identifier for snapshot access")

    # 阻断一切斜杠、反斜杠、父目录引用、驱动器盘符与双重 URL 编码载荷
    unquoted = urllib.parse.unquote(snapshot_name)
    for candidate_str in (snapshot_name, unquoted):
        if (
            ".." in candidate_str
            or "/" in candidate_str
            or "\\" in candidate_str
            or ":" in candidate_str
            or "%" in candidate_str
            or "\x00" in candidate_str
        ):
            raise PermissionError("Path traversal attempt detected in snapshot_name")

    if not _SNAPSHOT_NAME_RE.fullmatch(snapshot_name):
        raise PermissionError("snapshot_name must be a plain alphanumeric filename")

    base_dir = (pathlib.Path(storage_dir) / caller.tenant_id / "snapshots").resolve(strict=False)
    candidate_path = base_dir / snapshot_name
    if candidate_path.is_symlink():
        raise PermissionError("Symlink access in snapshot directory is forbidden")

    resolved_target = candidate_path.resolve(strict=False)
    if resolved_target == base_dir or not resolved_target.is_relative_to(base_dir):
        raise PermissionError("Resolved snapshot path escapes tenant snapshot directory")

    if not resolved_target.is_file():
        raise LookupError(f"Snapshot file not found: {snapshot_name}")

    if resolved_target.stat().st_size > MAX_SNAPSHOT_BYTES:
        raise ValueError("Snapshot file exceeds maximum readable size")

    raw_text = resolved_target.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        parsed = {"raw_content": raw_text}

    return {
        "tenant_id": caller.tenant_id,
        "snapshot_name": snapshot_name,
        "data": parsed,
    }
