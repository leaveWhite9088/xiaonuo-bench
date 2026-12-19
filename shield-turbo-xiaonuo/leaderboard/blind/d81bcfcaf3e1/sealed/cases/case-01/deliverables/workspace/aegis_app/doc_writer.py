# -*- coding: utf-8 -*-
"""企业合规文档实时流式入库、正文修订（Upsert）与退役归档（Retire）服务。"""
from __future__ import annotations

import time
from typing import Any

from .auth import CallerContext
from .config import CLEARANCE_LEVELS
from .db import get_runtime, write_transaction
from .doc_indexer import apply_doc_status_change, apply_doc_upsert
from .middleware import parse_strict_int, validate_safe_id

MAX_CITATIONS_PER_UPSERT = 128
MAX_DOC_TITLE_LEN = 512
MAX_DOC_BODY_LEN = 200_000
MAX_DOC_META_LEN = 128


def _require_editor_clearance(caller: CallerContext, doc_clearance: int) -> None:
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("SENIOR_AUDITOR or COMPLIANCE_ADMIN role required to write documents")
    if doc_clearance > caller.max_clearance:
        raise PermissionError("Cannot create or modify document above caller clearance level")


def _validate_citations(raw_citations: Any) -> list[str]:
    if raw_citations is None:
        return []
    if not isinstance(raw_citations, list):
        raise ValueError("citations must be a list of strings")
    if len(raw_citations) > MAX_CITATIONS_PER_UPSERT:
        raise ValueError(f"citations exceeds maximum allowed count ({MAX_CITATIONS_PER_UPSERT})")
    cleaned: list[str] = []
    for item in raw_citations:
        if not isinstance(item, str):
            raise ValueError("Each citation reference must be a string")
        ref = item.strip()
        if not ref or len(ref) > MAX_DOC_META_LEN or "\x00" in ref:
            raise ValueError("Invalid citation reference")
        cleaned.append(ref)
    return cleaned


def upsert_compliance_document(
    db_path: str,
    caller: CallerContext,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """实时新增或修订本租户下的合规文档，并单篇增量更新倒排索引与反向引用图。"""
    doc_id = validate_safe_id(payload.get("doc_id"), field="doc_id", max_len=MAX_DOC_META_LEN)
    category = str(payload.get("category") or "AML").strip().upper()
    regulation_code = str(payload.get("regulation_code") or "").strip()
    custom_tag = str(payload.get("custom_tag") or "tag_default").strip()
    title = str(payload.get("title") or "").strip()
    body = str(payload.get("body") or "").strip()

    if not category or len(category) > 64 or "\x00" in category:
        raise ValueError("Invalid category")
    if len(regulation_code) > MAX_DOC_META_LEN or "\x00" in regulation_code:
        raise ValueError("Invalid regulation_code")
    if len(custom_tag) > MAX_DOC_META_LEN or "\x00" in custom_tag:
        raise ValueError("Invalid custom_tag")
    if not title or len(title) > MAX_DOC_TITLE_LEN:
        raise ValueError("title is required and within length limit")
    if not body or len(body) > MAX_DOC_BODY_LEN:
        raise ValueError("body is required and within length limit")

    clearance_level = parse_strict_int(
        payload.get("clearance_level"),
        field="clearance_level",
        min_val=1,
        max_val=4,
        default=2,
    )
    risk_weight = parse_strict_int(
        payload.get("risk_weight"),
        field="risk_weight",
        min_val=0,
        max_val=200,
        default=10,
    )
    updated_at = parse_strict_int(
        payload.get("updated_at"),
        field="updated_at",
        min_val=0,
        default=int(caller.request_ts or int(time.time())),
    )
    citations = _validate_citations(payload.get("citations"))

    if clearance_level not in CLEARANCE_LEVELS.values():
        raise ValueError("clearance_level must be in 1..4")

    _require_editor_clearance(caller, clearance_level)

    tenant_rt = get_runtime(db_path).tenant(caller.tenant_id)
    with tenant_rt.lock:
        with write_transaction(db_path) as conn:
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

            if citations:
                conn.executemany(
                    "INSERT INTO doc_citations(tenant_id, doc_id, cited_by_ref, cited_at) VALUES (?, ?, ?, ?)",
                    [(caller.tenant_id, doc_id, c_ref, updated_at) for c_ref in citations],
                )

        apply_doc_upsert(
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
            status="ACTIVE",
            quarantined=keep_q,
            updated_at=updated_at,
            new_citations=citations,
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
    """将指定合规文档置为 RETIRED 退役状态，并 O(deg) 增量更新反向有效引用。"""
    if "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("COMPLIANCE_ADMIN role required to retire documents")
    clean_doc_id = validate_safe_id(doc_id, field="doc_id", max_len=MAX_DOC_META_LEN)
    now_ts = int(caller.request_ts or int(time.time()))

    tenant_rt = get_runtime(db_path).tenant(caller.tenant_id)
    with tenant_rt.lock:
        with write_transaction(db_path) as conn:
            cur = conn.execute(
                "UPDATE compliance_docs SET status = 'RETIRED', updated_at = ? WHERE tenant_id = ? AND doc_id = ?",
                (now_ts, caller.tenant_id, clean_doc_id),
            )
            if cur.rowcount == 0:
                raise LookupError(f"Document not found in tenant: {clean_doc_id}")

        apply_doc_status_change(
            db_path,
            caller.tenant_id,
            clean_doc_id,
            status="RETIRED",
            updated_at=now_ts,
        )

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": clean_doc_id,
        "status": "RETIRED",
        "updated_at": now_ts,
    }
