# -*- coding: utf-8 -*-
"""企业合规文档实时流式入库、正文修订（Upsert）与退役归档（Retire）服务。"""
from __future__ import annotations

import time
from typing import Any

from .auth import CallerContext
from .config import CLEARANCE_LEVELS
from .db import borrow_connection
from .doc_indexer import notify_doc_state_changed, notify_doc_upserted
from .validation import MAX_CITATION_REF_LEN, MAX_CITATIONS_PER_DOC, parse_strict_int


def _require_editor_clearance(caller: CallerContext, doc_clearance: int) -> None:
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("SENIOR_AUDITOR or COMPLIANCE_ADMIN role required to write documents")
    if doc_clearance > caller.max_clearance:
        raise PermissionError("Cannot create or modify document above caller clearance level")


def upsert_compliance_document(
    db_path: str,
    caller: CallerContext,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """实时新增或修订本租户下的合规文档，同步登记引用并触发单篇增量索引更新。"""
    doc_id = str(payload.get("doc_id") or "").strip()
    category = str(payload.get("category") or "AML").strip().upper()
    regulation_code = str(payload.get("regulation_code") or "").strip()
    clearance_level = parse_strict_int(
        payload.get("clearance_level", 2),
        "clearance_level",
        min_val=1,
        max_val=4,
    )
    risk_weight = parse_strict_int(
        payload.get("risk_weight", 10),
        "risk_weight",
        min_val=0,
        max_val=200,
    )
    custom_tag = str(payload.get("custom_tag") or "tag_default").strip()
    title = str(payload.get("title") or "").strip()
    body = str(payload.get("body") or "").strip()
    raw_upd = payload.get("updated_at")
    updated_at = (
        parse_strict_int(raw_upd, "updated_at", min_val=1)
        if raw_upd is not None
        else int(caller.request_ts or int(time.time()))
    )
    citations = payload.get("citations") or []

    if not doc_id or not title or not body:
        raise ValueError("doc_id, title, and body are required")
    if len(doc_id) > 128 or len(category) > 64 or len(regulation_code) > 64 or len(custom_tag) > 64:
        raise ValueError("Document metadata field exceeds maximum length")
    if clearance_level not in CLEARANCE_LEVELS.values():
        raise ValueError("clearance_level must be in 1..4")

    if not isinstance(citations, list):
        raise ValueError("citations must be a list")
    if len(citations) > MAX_CITATIONS_PER_DOC:
        raise ValueError(f"citations count exceeds limit of {MAX_CITATIONS_PER_DOC}")
    clean_citations: list[str] = []
    for c_ref in citations:
        if not isinstance(c_ref, str):
            raise ValueError("Each citation reference must be a string")
        ref_s = c_ref.strip()
        if not ref_s:
            continue
        if len(ref_s) > MAX_CITATION_REF_LEN:
            raise ValueError(f"Citation reference exceeds {MAX_CITATION_REF_LEN} characters")
        clean_citations.append(ref_s)

    _require_editor_clearance(caller, clearance_level)

    with borrow_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT tenant_id, clearance_level, quarantined FROM compliance_docs WHERE doc_id = ?",
            (doc_id,),
        ).fetchone()
        if existing:
            if existing["tenant_id"] != caller.tenant_id:
                conn.execute("ROLLBACK")
                raise PermissionError("Document ID belongs to another tenant")
            if int(existing["clearance_level"]) > caller.max_clearance:
                conn.execute("ROLLBACK")
                raise PermissionError("Existing document exceeds caller clearance")
            keep_q = int(existing["quarantined"])
            conn.execute(
                "UPDATE compliance_docs SET category = ?, regulation_code = ?, clearance_level = ?, "
                "risk_weight = ?, custom_tag = ?, title = ?, body = ?, status = 'ACTIVE', quarantined = ?, updated_at = ? "
                "WHERE tenant_id = ? AND doc_id = ?",
                (
                    category,
                    regulation_code,
                    clearance_level,
                    risk_weight,
                    custom_tag,
                    title,
                    body,
                    keep_q,
                    updated_at,
                    caller.tenant_id,
                    doc_id,
                ),
            )
            mode = "updated"
        else:
            keep_q = 0
            conn.execute(
                "INSERT INTO compliance_docs("
                "doc_id, tenant_id, category, regulation_code, clearance_level, risk_weight, "
                "custom_tag, title, body, status, quarantined, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', 0, ?)",
                (
                    doc_id,
                    caller.tenant_id,
                    category,
                    regulation_code,
                    clearance_level,
                    risk_weight,
                    custom_tag,
                    title,
                    body,
                    updated_at,
                ),
            )
            mode = "created"

        if clean_citations:
            conn.executemany(
                "INSERT INTO doc_citations(tenant_id, doc_id, cited_by_ref, cited_at) VALUES (?, ?, ?, ?)",
                [(caller.tenant_id, doc_id, ref_s, updated_at) for ref_s in clean_citations],
            )
        conn.execute("COMMIT")

    notify_doc_upserted(
        db_path,
        caller.tenant_id,
        doc_id=doc_id,
        category=category,
        regulation_code=regulation_code,
        clearance_level=clearance_level,
        risk_weight=risk_weight,
        custom_tag=custom_tag,
        title=title,
        body=body,
        updated_at=updated_at,
        status="ACTIVE",
        quarantined=keep_q,
        added_citations=clean_citations,
    )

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
    """将指定合规文档置为 RETIRED 退役状态，单篇增量移除索引并传播反向引用变更。"""
    if "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("COMPLIANCE_ADMIN role required to retire documents")
    did = str(doc_id or "").strip()
    if not did:
        raise ValueError("doc_id is required")
    now_ts = int(caller.request_ts or int(time.time()))
    with borrow_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE compliance_docs SET status = 'RETIRED', updated_at = ? WHERE tenant_id = ? AND doc_id = ?",
            (now_ts, caller.tenant_id, did),
        )
        if cur.rowcount == 0:
            conn.execute("ROLLBACK")
            raise LookupError(f"Document not found in tenant: {did}")
        conn.execute("COMMIT")

    notify_doc_state_changed(
        db_path,
        caller.tenant_id,
        doc_id=did,
        status="RETIRED",
        updated_at=now_ts,
    )

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": did,
        "status": "RETIRED",
        "updated_at": now_ts,
    }
