# -*- coding: utf-8 -*-
"""企业合规文档实时流式入库、正文修订（Upsert）与退役归档（Retire）服务。"""
from __future__ import annotations

import time
from typing import Any

from .auth import CallerContext
from .config import CLEARANCE_LEVELS
from .db import db_conn, immediate_transaction
from .state import state_from_caller
from .validators import (
    MAX_CITATION_REF_LEN,
    MAX_CITATIONS_PER_DOC,
    MAX_DOC_BODY_CHARS,
    MAX_DOC_TITLE_CHARS,
    strict_int,
)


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
    """实时新增或修订本租户下的合规文档，并同步登记可选引用记录。"""
    if not isinstance(payload, dict):
        raise ValueError("Document payload must be an object")
    doc_id = str(payload.get("doc_id") or "").strip()
    category = str(payload.get("category") or "AML").strip().upper()
    regulation_code = str(payload.get("regulation_code") or "").strip()
    clearance_raw = payload.get("clearance_level")
    if clearance_raw == 0:
        clearance_raw = None
    clearance_level = strict_int(clearance_raw, "clearance_level", default=2)
    risk_raw = payload.get("risk_weight")
    if risk_raw == 0:
        risk_raw = None
    risk_weight = strict_int(risk_raw, "risk_weight", default=10)
    custom_tag = str(payload.get("custom_tag") or "tag_default").strip()
    title = str(payload.get("title") or "").strip()
    body = str(payload.get("body") or "").strip()
    updated_raw = payload.get("updated_at")
    if updated_raw is None or updated_raw == 0:
        updated_at = int(caller.request_ts or int(time.time()))
    else:
        updated_at = strict_int(updated_raw, "updated_at")
    citations_raw = payload.get("citations")
    if citations_raw is None:
        citations: list[str] = []
    elif isinstance(citations_raw, list):
        if len(citations_raw) > MAX_CITATIONS_PER_DOC:
            raise ValueError("Too many citations in document payload")
        citations = []
        for ref in citations_raw:
            if not isinstance(ref, str):
                raise ValueError("Each citation reference must be a string")
            if len(ref) > MAX_CITATION_REF_LEN:
                raise ValueError("Citation reference too long")
            citations.append(ref)
    else:
        raise ValueError("citations must be a list")

    if not doc_id or not title or not body:
        raise ValueError("doc_id, title, and body are required")
    if len(doc_id) > 256 or len(category) > 128 or len(regulation_code) > 128 or len(custom_tag) > 256:
        raise ValueError("Document metadata field too long")
    if len(title) > MAX_DOC_TITLE_CHARS or len(body) > MAX_DOC_BODY_CHARS:
        raise ValueError("Document title or body too large")
    if clearance_level not in CLEARANCE_LEVELS.values():
        raise ValueError("clearance_level must be in 1..4")
    if risk_weight < 0 or risk_weight > 200:
        raise ValueError("risk_weight must be between 0 and 200")

    _require_editor_clearance(caller, clearance_level)

    state = state_from_caller(db_path, caller)
    rt = state.runtime(caller.tenant_id)
    with rt.rwlock.write():
        with db_conn(db_path) as conn:
            with immediate_transaction(conn):
                existing = conn.execute(
                    "SELECT tenant_id, clearance_level, quarantined FROM compliance_docs WHERE doc_id = ?",
                    (doc_id,),
                ).fetchone()
                if existing:
                    if existing["tenant_id"] != caller.tenant_id:
                        raise PermissionError("Document ID belongs to another tenant")
                    if int(existing["clearance_level"]) > caller.max_clearance:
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
                    keep_q = 0
                    mode = "created"

                if citations:
                    conn.executemany(
                        "INSERT INTO doc_citations(tenant_id, doc_id, cited_by_ref, cited_at) VALUES (?, ?, ?, ?)",
                        [
                            (caller.tenant_id, doc_id, ref, updated_at)
                            for ref in citations
                        ],
                    )
        if rt.docs_loaded:
            rt.cache_upsert_doc(
                doc_id=doc_id,
                category=category,
                regulation_code=regulation_code,
                clearance_level=clearance_level,
                risk_weight=risk_weight,
                custom_tag=custom_tag,
                title=title,
                body=body,
                updated_at=updated_at,
                quarantined=keep_q,
                citations=citations,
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
    """将指定合规文档置为 RETIRED 退役状态，不再参与常规在线检索。"""
    if "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("COMPLIANCE_ADMIN role required to retire documents")
    now_ts = int(caller.request_ts or int(time.time()))
    state = state_from_caller(db_path, caller)
    rt = state.runtime(caller.tenant_id)
    with rt.rwlock.write():
        with db_conn(db_path) as conn:
            with immediate_transaction(conn):
                cur = conn.execute(
                    "UPDATE compliance_docs SET status = 'RETIRED', updated_at = ? WHERE tenant_id = ? AND doc_id = ?",
                    (now_ts, caller.tenant_id, doc_id),
                )
                if cur.rowcount == 0:
                    raise LookupError(f"Document not found in tenant: {doc_id}")
        rt.cache_set_doc_state(doc_id, new_status="RETIRED", updated_at=now_ts)

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": doc_id,
        "status": "RETIRED",
        "updated_at": now_ts,
    }
