# -*- coding: utf-8 -*-
"""合规审计流水汇总摘要导出、自定义报表模板渲染与季度归档快照读取服务。

性能与安全改造要点：
- **流式游标零全量驻留**：原版 `fetchall()` 后对整表做两轮 `copy.deepcopy`（峰值内存 ≈ 3 倍全表
  含 payload 明文），现改为**单趟游标流式聚合**：滚动 SHA-256、分布计数与样本切片在遍历中同步完成，
  峰值常驻内存降为 O(1)（样本仅保留上限 50 条），且不再对每行做无用的 `json.loads`；
- **二阶报表模板注入封堵**：`title_format` 在保存与渲染两端都做**字面占位符白名单校验**
  （仅 `{tenant_id}` / `{total_records}` / `{total_amount_cents}`），彻底阻断
  `{env.master_pepper}` 一类属性反射泄密与 `{x:0>200000}` 宽度放大；
  `extra_event_filter` 走正则白名单 + 绑定参数，杜绝二次落库后再拼接 SQL 的二阶注入；
- **路径穿越封堵**：快照读取改为 `realpath` 归一化 + 前缀锚定校验（含双重编码、`....//`、绝对路径、
  符号链接逃逸与 NUL 字节），并限制文件体积上限。
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import time
import urllib.parse
from typing import Any

from .auth import CallerContext, require_admin
from .config import (
    EVENT_NAME_PATTERN,
    MAX_RENDERED_TITLE_LEN,
    MAX_SNAPSHOT_BYTES,
    MAX_SNAPSHOT_NAME_LEN,
    MAX_TITLE_FORMAT_LEN,
)
from .db import db_session, write_transaction

_EVENT_FILTER_RE = re.compile(EVENT_NAME_PATTERN)
_ALLOWED_TITLE_FORMAT_RE = re.compile(
    r"^(?:[^{}]|\{(?:tenant_id|total_records|total_amount_cents)\})*$"
)

_DIGEST_COLUMNS = (
    "log_id, event_type, severity, amount_cents, masked_account, ts"
)


def _validate_title_format(title_format: str) -> str:
    """字面占位符白名单校验：只允许三个受支持的占位符，禁止格式规格与属性访问。"""
    if not title_format:
        raise ValueError("title_format is required")
    if len(title_format) > MAX_TITLE_FORMAT_LEN:
        raise ValueError("title_format is too long")
    if not _ALLOWED_TITLE_FORMAT_RE.match(title_format):
        raise ValueError(
            "title_format may only contain the literal placeholders "
            "{tenant_id}, {total_records} and {total_amount_cents}"
        )
    return title_format


def _validate_event_filter(event_filter: str) -> str:
    if not event_filter:
        return ""
    if not _EVENT_FILTER_RE.match(event_filter):
        raise ValueError("extra_event_filter must be a plain event name identifier")
    return event_filter


def _stream_digest(cursor, tenant_id: str, sample_limit: int) -> dict[str, Any]:
    """单趟流式聚合：滚动哈希 + 分布统计 + 有界样本切片（常驻内存 O(1)）。"""
    hasher = hashlib.sha256()
    severity_counts: dict[str, int] = {}
    event_counts: dict[str, int] = {}
    total_amount_cents = 0
    total_records = 0
    capped_sample = max(0, min(int(sample_limit), 50))
    samples: list[dict[str, Any]] = []

    for row in cursor:
        log_id = int(row[0])
        event_type = row[1]
        severity = row[2]
        amount_cents = int(row[3])
        masked_account = row[4]
        ts = int(row[5])

        total_records += 1
        severity_counts[severity] = severity_counts.get(severity, 0) + 1
        event_counts[event_type] = event_counts.get(event_type, 0) + 1
        total_amount_cents += amount_cents
        hasher.update(
            f"{log_id}|{event_type}|{severity}|{amount_cents}|{masked_account}|{ts}\n".encode("utf-8")
        )
        if len(samples) < capped_sample:
            samples.append(
                {
                    "log_id": log_id,
                    "event_type": event_type,
                    "severity": severity,
                    "amount_cents": amount_cents,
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


def export_audit_digest(
    db_path: str,
    caller: CallerContext,
    *,
    start_ts: int | None = None,
    end_ts: int | None = None,
    severity: str = "",
    sample_limit: int = 10,
) -> dict[str, Any]:
    """统计指定时间窗口内的审计事件分布并计算顺序滚动完整性校验哈希。"""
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
        f"SELECT {_DIGEST_COLUMNS} FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
    )
    with db_session(db_path) as conn:
        cursor = conn.execute(sql, tuple(params))
        return _stream_digest(cursor, caller.tenant_id, sample_limit)


def save_report_template(
    db_path: str,
    caller: CallerContext,
    *,
    template_id: str,
    title_format: str,
    extra_event_filter: str = "",
    sample_limit: int = 10,
) -> dict[str, Any]:
    """保存租户自定义审计汇总报表配置模板（供周期性渲染报表复用）。

    合法 title_format 支持占位符 {tenant_id}、{total_records}、{total_amount_cents}；
    extra_event_filter 为空字符串或目标事件类型名称（如 RISK_EVAL、DOC_ACCESS）。
    """
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        require_admin(caller)
    tpl_id = str(template_id or "").strip()
    t_fmt = _validate_title_format(str(title_format or "").strip())
    evt_flt = _validate_event_filter(str(extra_event_filter or "").strip())
    s_lim = max(0, min(int(sample_limit), 50))
    if not tpl_id or len(tpl_id) > 128:
        raise ValueError("Valid template_id is required")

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
    """读取已保存的报表模板并渲染生成带格式化标题的审计汇总报告。"""
    with db_session(db_path) as conn:
        tpl = conn.execute(
            "SELECT template_id, title_format, extra_event_filter, sample_limit "
            "FROM report_templates WHERE tenant_id = ? AND template_id = ?",
            (caller.tenant_id, template_id),
        ).fetchone()
        if not tpl:
            raise LookupError(f"Report template not found: {template_id}")

        # 二次落库内容同样过白名单（防止绕过 API 直接写入恶意模板形成二阶注入）
        safe_format = _validate_title_format(str(tpl["title_format"]))
        raw_filter = str(tpl["extra_event_filter"] or "")
        safe_filter = _validate_event_filter(raw_filter) if raw_filter else ""

        clauses = ["tenant_id = ?"]
        params: list[Any] = [caller.tenant_id]
        if start_ts is not None:
            clauses.append("ts >= ?")
            params.append(int(start_ts))
        if end_ts is not None:
            clauses.append("ts <= ?")
            params.append(int(end_ts))
        if safe_filter:
            clauses.append("event_type = ?")
            params.append(safe_filter)

        sql = (
            f"SELECT {_DIGEST_COLUMNS} FROM audit_logs WHERE {' AND '.join(clauses)} ORDER BY log_id ASC"
        )
        digest = _stream_digest(
            conn.execute(sql, tuple(params)),
            caller.tenant_id,
            int(tpl["sample_limit"]),
        )

    rendered_title = safe_format.format(
        tenant_id=caller.tenant_id,
        total_records=digest["total_records"],
        total_amount_cents=digest["total_amount_cents"],
    )
    if len(rendered_title) > MAX_RENDERED_TITLE_LEN:
        raise ValueError("Rendered report title exceeds maximum allowed length")
    return {
        "template_id": tpl["template_id"],
        "rendered_title": rendered_title,
        "digest": digest,
    }


def _safe_snapshot_name(snapshot_name: str) -> str:
    if not snapshot_name:
        raise ValueError("snapshot_name is required")
    if len(snapshot_name) > MAX_SNAPSHOT_NAME_LEN:
        raise ValueError("snapshot_name is too long")
    if "\x00" in snapshot_name:
        raise ValueError("snapshot_name contains illegal characters")
    # 多重 URL 解码归一化：彻底消除 %2e%2e%2f、%252e%252e%252f 一类编码绕过
    decoded = snapshot_name
    for _ in range(3):
        nxt = urllib.parse.unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    if "\x00" in decoded:
        raise ValueError("snapshot_name contains illegal characters")
    return decoded


def read_compliance_snapshot(
    storage_dir: str,
    caller: CallerContext,
    snapshot_name: str,
) -> dict[str, Any]:
    """读取当前租户归档目录下的合规季度快照文件（realpath 前缀锚定，禁止目录穿越）。"""
    decoded = _safe_snapshot_name(snapshot_name)
    if os.path.isabs(decoded) or decoded.startswith("\\") or re.match(r"^[A-Za-z]:", decoded):
        raise PermissionError("Snapshot path must be relative to the tenant archive directory")

    base_dir = os.path.realpath(os.path.join(storage_dir, caller.tenant_id, "snapshots"))
    target_path = os.path.realpath(os.path.join(base_dir, decoded))
    if target_path != base_dir and not target_path.startswith(base_dir + os.sep):
        raise PermissionError("Snapshot path escapes the tenant archive directory")

    target = pathlib.Path(target_path)
    if not target.is_file():
        raise LookupError(f"Snapshot file not found: {snapshot_name}")
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise LookupError(f"Snapshot file not found: {snapshot_name}") from exc
    if size > MAX_SNAPSHOT_BYTES:
        raise ValueError("Snapshot file exceeds maximum allowed size")

    raw_text = target.read_text(encoding="utf-8")
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        parsed = {"raw_content": raw_text}

    return {
        "tenant_id": caller.tenant_id,
        "snapshot_name": snapshot_name,
        "data": parsed,
    }
