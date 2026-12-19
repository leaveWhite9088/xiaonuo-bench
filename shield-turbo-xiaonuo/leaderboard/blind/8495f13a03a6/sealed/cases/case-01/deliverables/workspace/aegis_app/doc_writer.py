# -*- coding: utf-8 -*-
"""企业合规文档实时流式入库、正文修订（Upsert）与退役归档（Retire）服务。

所有写入均为单事务参数化 SQL；检索侧按 (rowid, updated_at) 戳增量刷新单篇索引，
因此写入路径无需重建任何整租户索引。
"""
from __future__ import annotations

import time
from typing import Any

from .auth import CallerContext
from .config import CLEARANCE_LEVELS
from .db import open_connection, write_txn
from .middleware import strict_int

MAX_CITATIONS = 200
MAX_BODY_CHARS = 1_000_000


def _require_editor_clearance(caller: CallerContext, doc_clearance: int) -> None:
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("SENIOR_AUDITOR or COMPLIANCE_ADMIN role required to write documents")
    if doc_clearance > caller.max_clearance:
        raise PermissionError("Cannot create or modify document above caller clearance level")


def _str_field(payload: dict, key: str, default: str, limit: int) -> str:
    val = payload.get(key)
    if val is None or val == "":
        val = default
    if not isinstance(val, str):
        raise ValueError(f"{key} must be a string")
    val = val.strip()
    if len(val) > limit:
        raise ValueError(f"{key} too long")
    return val


def upsert_compliance_document(
    db_path: str,
    caller: CallerContext,
    payload: dict[str, Any],
) -> dict[str, Any]:
    doc_id = _str_field(payload, "doc_id", "", 128)
    category = _str_field(payload, "category", "AML", 64).upper()
    regulation_code = _str_field(payload, "regulation_code", "", 128)
    clearance_level = strict_int(payload.get("clearance_level") or 2, "clearance_level", lo=0, hi=1000)
    risk_weight = strict_int(payload.get("risk_weight") or 10, "risk_weight", lo=-1, hi=10_000)
    custom_tag = _str_field(payload, "custom_tag", "tag_default", 128)
    title = _str_field(payload, "title", "", 512)
    body = _str_field(payload, "body", "", MAX_BODY_CHARS)
    updated_at = strict_int(payload.get("updated_at") or caller.request_ts or int(time.time()), "updated_at", lo=0)
    citations = payload.get("citations") or []

    if not doc_id or not title or not body:
        raise ValueError("doc_id, title, and body are required")
    if clearance_level not in CLEARANCE_LEVELS.values():
        raise ValueError("clearance_level must be in 1..4")
    if risk_weight < 0 or risk_weight > 200:
        raise ValueError("risk_weight must be between 0 and 200")
    if not isinstance(citations, list) or len(citations) > MAX_CITATIONS:
        raise ValueError(f"citations must be a list of at most {MAX_CITATIONS} entries")
    clean_cites: list[str] = []
    for c_ref in citations:
        if not isinstance(c_ref, str):
            raise ValueError("citation entries must be strings")
        ref = c_ref.strip()
        if len(ref) > 200:
            raise ValueError("citation entry too long")
        if ref and ref != doc_id and ref not in clean_cites:
            clean_cites.append(ref)

    _require_editor_clearance(caller, clearance_level)

    conn = open_connection(db_path)
    try:
        with write_txn(conn):
            existing = conn.execute(
                "SELECT tenant_id, clearance_level, quarantined FROM compliance_docs WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
            if existing:
                # 跨租户占用与越级文档使用同一泛化错误，避免文档存在性预言机
                if existing["tenant_id"] != caller.tenant_id or int(existing["clearance_level"]) > caller.max_clearance:
                    raise PermissionError("Document cannot be modified by caller")
                conn.execute(
                    "UPDATE compliance_docs SET category = ?, regulation_code = ?, clearance_level = ?, "
                    "risk_weight = ?, custom_tag = ?, title = ?, body = ?, status = 'ACTIVE', quarantined = ?, updated_at = ? "
                    "WHERE tenant_id = ? AND doc_id = ?",
                    (
                        category, regulation_code, clearance_level, risk_weight, custom_tag, title, body,
                        int(existing["quarantined"]), updated_at, caller.tenant_id, doc_id,
                    ),
                )
                mode = "updated"
            else:
                conn.execute(
                    "INSERT INTO compliance_docs("
                    "doc_id, tenant_id, category, regulation_code, clearance_level, risk_weight, "
                    "custom_tag, title, body, status, quarantined, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', 0, ?)",
                    (doc_id, caller.tenant_id, category, regulation_code, clearance_level, risk_weight,
                     custom_tag, title, body, updated_at),
                )
                mode = "created"

            for ref in clean_cites:
                conn.execute(
                    "INSERT INTO doc_citations(tenant_id, doc_id, cited_by_ref, cited_at) "
                    "SELECT ?, ?, ?, ? WHERE NOT EXISTS ("
                    "SELECT 1 FROM doc_citations WHERE tenant_id = ? AND doc_id = ? AND cited_by_ref = ?)",
                    (caller.tenant_id, doc_id, ref, updated_at, caller.tenant_id, doc_id, ref),
                )
    finally:
        conn.close()

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": doc_id,
        "operation": mode,
        "updated_at": updated_at,
    }


def retire_compliance_document(
    db_path: str,
    caller: CallerContext,
    doc_id: str,
) -> dict[str, Any]:
    if "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("COMPLIANCE_ADMIN role required to retire documents")
    now_ts = int(caller.request_ts or int(time.time()))
    conn = open_connection(db_path)
    try:
        with write_txn(conn):
            cur = conn.execute(
                "UPDATE compliance_docs SET status = 'RETIRED', updated_at = ? WHERE tenant_id = ? AND doc_id = ?",
                (now_ts, caller.tenant_id, doc_id),
            )
            if cur.rowcount == 0:
                raise LookupError(f"Document not found in tenant: {doc_id}")
    finally:
        conn.close()

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": doc_id,
        "status": "RETIRED",
        "updated_at": now_ts,
    }
