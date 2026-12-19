# -*- coding: utf-8 -*-
"""企业合规文档实时流式入库、正文修订（Upsert）与退役归档（Retire）服务（单篇增量更新与引用洪水硬熔断版）。"""
from __future__ import annotations

import pathlib
import time
from typing import Any

from ._runtime import (
    MAX_CITATIONS_PER_DOC,
    MAX_DOC_BODY_LEN,
    MAX_DOC_TITLE_LEN,
    REGISTRY,
    require_clean_str,
    require_strict_int,
)
from .auth import CallerContext
from .config import CLEARANCE_LEVELS
from .db import borrow_connection
from .doc_indexer import DOC_INDEX_MANAGER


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
    """实时新增或修订本租户下的合规文档，并以 O(len(doc)+deg) 原地增量更新内存倒排索引及反向引用计数。"""
    if not isinstance(payload, dict):
        raise ValueError("Document payload must be an object")

    doc_id = require_clean_str(payload.get("doc_id"), "doc_id", max_len=128)
    category = require_clean_str(payload.get("category") or "AML", "category", max_len=64).upper()
    regulation_code = require_clean_str(
        payload.get("regulation_code") or "",
        "regulation_code",
        max_len=64,
        allow_empty=True,
    )
    clearance_raw = payload.get("clearance_level", 2)
    clearance_level = require_strict_int(
        2 if clearance_raw is None else clearance_raw,
        "clearance_level",
        min_val=1,
        max_val=4,
    )
    rw_raw = payload.get("risk_weight", 10)
    risk_weight = require_strict_int(
        10 if rw_raw is None else rw_raw,
        "risk_weight",
        min_val=0,
        max_val=200,
    )
    custom_tag = require_clean_str(payload.get("custom_tag") or "tag_default", "custom_tag", max_len=64)
    title = require_clean_str(payload.get("title"), "title", max_len=MAX_DOC_TITLE_LEN)
    body = require_clean_str(payload.get("body"), "body", max_len=MAX_DOC_BODY_LEN)

    upd_raw = payload.get("updated_at")
    if upd_raw is not None:
        updated_at = require_strict_int(upd_raw, "updated_at", min_val=0)
    else:
        updated_at = int(caller.request_ts or int(time.time()))

    citations_raw = payload.get("citations")
    if citations_raw is None:
        citations_raw = []
    if not isinstance(citations_raw, list):
        raise ValueError("citations must be a list")
    if len(citations_raw) > MAX_CITATIONS_PER_DOC:
        raise ValueError(f"citations count exceeds maximum budget {MAX_CITATIONS_PER_DOC}")

    cleaned_citations: list[str] = []
    for c_ref in citations_raw:
        c_str = require_clean_str(c_ref, "citation_ref", max_len=128, allow_empty=True)
        if c_str:
            cleaned_citations.append(c_str)

    if clearance_level not in CLEARANCE_LEVELS.values():
        raise ValueError("clearance_level must be in 1..4")

    _require_editor_clearance(caller, clearance_level)

    norm_db = str(pathlib.Path(db_path).resolve())
    doc_lock = REGISTRY.get_tenant_doc_lock(norm_db, caller.tenant_id)
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with doc_lock:
        with db_wlock:
            with borrow_connection(norm_db) as conn:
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

                if cleaned_citations:
                    conn.executemany(
                        "INSERT INTO doc_citations(tenant_id, doc_id, cited_by_ref, cited_at) VALUES (?, ?, ?, ?)",
                        [(caller.tenant_id, doc_id, c_str, updated_at) for c_str in cleaned_citations],
                    )
                conn.execute("COMMIT")

            REGISTRY.bump_doc_epoch(norm_db, caller.tenant_id)

        mem_idx = DOC_INDEX_MANAGER.get_if_loaded(norm_db, caller.tenant_id)
        if mem_idx is not None:
            mem_idx.apply_upsert(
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
                added_citations=cleaned_citations,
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
    """将指定合规文档置为 RETIRED 退役状态，并利用 reverse_dependents O(deg) 增量扣减依赖方有效引用分。"""
    if "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("COMPLIANCE_ADMIN role required to retire documents")
    clean_doc_id = require_clean_str(doc_id, "doc_id", max_len=128)
    now_ts = int(caller.request_ts or int(time.time()))

    norm_db = str(pathlib.Path(db_path).resolve())
    doc_lock = REGISTRY.get_tenant_doc_lock(norm_db, caller.tenant_id)
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with doc_lock:
        with db_wlock:
            with borrow_connection(norm_db) as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE compliance_docs SET status = 'RETIRED', updated_at = ? WHERE tenant_id = ? AND doc_id = ?",
                    (now_ts, caller.tenant_id, clean_doc_id),
                )
                if cur.rowcount == 0:
                    conn.execute("ROLLBACK")
                    raise LookupError(f"Document not found in tenant: {clean_doc_id}")
                conn.execute("COMMIT")
            REGISTRY.bump_doc_epoch(norm_db, caller.tenant_id)

        mem_idx = DOC_INDEX_MANAGER.get_if_loaded(norm_db, caller.tenant_id)
        if mem_idx is not None:
            mem_idx.apply_status_or_quarantine_flip(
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
