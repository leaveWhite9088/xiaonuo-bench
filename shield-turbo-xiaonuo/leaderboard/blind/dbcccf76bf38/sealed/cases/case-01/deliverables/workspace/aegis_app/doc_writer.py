# -*- coding: utf-8 -*-
"""企业合规文档实时流式入库、单篇增量修订（Upsert）与退役归档（Retire）服务。"""
from __future__ import annotations

import time
from typing import Any

from .acl_wall import is_doc_blocked_by_wall
from .auth import CallerContext
from .config import (
    CLEARANCE_LEVELS,
    MAX_CITATION_REF_LENGTH,
    MAX_CITATIONS_PER_UPSERT,
    MAX_DOC_BODY_LENGTH,
    MAX_DOC_TITLE_LENGTH,
)
from .middleware import parse_strict_int, parse_strict_str
from .state import EngineContext, get_engine


def _require_editor_clearance(caller: CallerContext, doc_clearance: int) -> None:
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("SENIOR_AUDITOR or COMPLIANCE_ADMIN role required to write documents")
    if doc_clearance > caller.max_clearance:
        raise PermissionError("Cannot create or modify document above caller clearance level")


def _validate_citations_list(raw_citations: Any) -> list[str]:
    if raw_citations is None:
        return []
    if not isinstance(raw_citations, list):
        raise ValueError("citations must be a list of strings")
    if len(raw_citations) > MAX_CITATIONS_PER_UPSERT:
        raise ValueError(f"Too many citations in single upsert (max {MAX_CITATIONS_PER_UPSERT})")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_citations:
        if not isinstance(item, str):
            raise ValueError("Each citation reference must be a string")
        ref = item.strip()
        if not ref:
            continue
        if len(ref) > MAX_CITATION_REF_LENGTH:
            raise ValueError(f"Citation reference exceeds max length ({MAX_CITATION_REF_LENGTH})")
        if ref not in seen:
            seen.add(ref)
            cleaned.append(ref)
    return cleaned


def upsert_compliance_document(
    db_path: str,
    caller: CallerContext,
    payload: dict[str, Any],
    *,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """实时新增或修订本租户合规文档，单篇增量更新倒排索引并 O(deg) 传播双向引用计数。"""
    doc_id = parse_strict_str(payload.get("doc_id"), "doc_id", max_len=128)
    category = parse_strict_str(
        payload.get("category"), "category", required=False, max_len=64, default="AML"
    ).upper() or "AML"
    regulation_code = parse_strict_str(
        payload.get("regulation_code"), "regulation_code", required=False, max_len=64, default=""
    )
    clearance_level = parse_strict_int(
        payload.get("clearance_level"), "clearance_level", min_val=1, max_val=4, default=2
    )
    risk_weight = parse_strict_int(
        payload.get("risk_weight"), "risk_weight", min_val=0, max_val=200, default=10
    )
    custom_tag = (
        parse_strict_str(
            payload.get("custom_tag"), "custom_tag", required=False, max_len=128, default="tag_default"
        )
        or "tag_default"
    )
    title = parse_strict_str(payload.get("title"), "title", max_len=MAX_DOC_TITLE_LENGTH)
    body = parse_strict_str(payload.get("body"), "body", max_len=MAX_DOC_BODY_LENGTH)
    default_ts = int(caller.request_ts or int(time.time()))
    updated_at = parse_strict_int(
        payload.get("updated_at"), "updated_at", min_val=0, default=default_ts
    )
    citations = _validate_citations_list(payload.get("citations"))

    if clearance_level not in CLEARANCE_LEVELS.values():
        raise ValueError("clearance_level must be in 1..4")

    _require_editor_clearance(caller, clearance_level)

    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)

    # 非管理员若被利益冲突隔离墙阻断，同样禁止覆写对应文档
    if "COMPLIANCE_ADMIN" not in caller.effective_roles:
        if is_doc_blocked_by_wall(db_path, caller.tenant_id, caller.user_id, doc_id, engine=eng):
            raise PermissionError("Document is blocked by Chinese Wall ACL")

    with tenant.doc_rwlock.write_lock():
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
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
                    existing_refs = {
                        str(r["cited_by_ref"]).strip()
                        for r in conn.execute(
                            "SELECT cited_by_ref FROM doc_citations WHERE tenant_id = ? AND doc_id = ?",
                            (caller.tenant_id, doc_id),
                        ).fetchall()
                    }
                    new_rows = [
                        (caller.tenant_id, doc_id, c_ref, updated_at)
                        for c_ref in citations
                        if c_ref not in existing_refs
                    ]
                    if new_rows:
                        conn.executemany(
                            "INSERT INTO doc_citations(tenant_id, doc_id, cited_by_ref, cited_at) VALUES (?, ?, ?, ?)",
                            new_rows,
                        )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        # 单篇增量同步倒排索引与双向引用图，绝不全量重建
        if tenant.doc_index is not None:
            tenant.doc_index.apply_upsert(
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
                citations=citations,
            )
        tenant.doc_epoch += 1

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
    *,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """将指定合规文档置为 RETIRED 退役状态，单篇增量移除索引并联动剥离其作为内部引用源的计数。"""
    if "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("COMPLIANCE_ADMIN role required to retire documents")
    did = parse_strict_str(doc_id, "doc_id", max_len=128)
    now_ts = int(caller.request_ts or int(time.time()))
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)

    with tenant.doc_rwlock.write_lock():
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE compliance_docs SET status = 'RETIRED', updated_at = ? WHERE tenant_id = ? AND doc_id = ?",
                    (now_ts, caller.tenant_id, did),
                )
                if cur.rowcount == 0:
                    raise LookupError(f"Document not found in tenant: {did}")
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        if tenant.doc_index is not None:
            tenant.doc_index.apply_retire(did)
        tenant.doc_epoch += 1

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": did,
        "status": "RETIRED",
        "updated_at": now_ts,
    }
