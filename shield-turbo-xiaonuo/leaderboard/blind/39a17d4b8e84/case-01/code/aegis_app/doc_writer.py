# -*- coding: utf-8 -*-
"""企业合规文档实时流式入库、单篇增量索引更新与退役归档服务。"""
from __future__ import annotations

import time
from typing import Any, Callable

from .auth import CallerContext
from .config import CLEARANCE_LEVELS
from .db import open_connection
from .validators import (
    MAX_CITATIONS_PER_UPSERT,
    MAX_CITATION_LEN,
    MAX_DOC_BODY_LEN,
    MAX_DOC_TITLE_LEN,
    MAX_TOTAL_CITATIONS_PER_DOC,
    parse_strict_int,
    parse_strict_str,
)


def _require_editor_clearance(caller: CallerContext, doc_clearance: int) -> None:
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("SENIOR_AUDITOR or COMPLIANCE_ADMIN role required to write documents")
    if doc_clearance > caller.max_clearance:
        raise PermissionError("Cannot create or modify document above caller clearance level")


def load_doc_citations_summary(
    conn: Any,
    tenant_id: str,
    doc_id: str,
) -> tuple[int, frozenset[str]]:
    """读取单篇文档去重且剔除自引用后的 (外部引用数, 内部 doc_ 引用源集合)。"""
    rows = conn.execute(
        "SELECT DISTINCT cited_by_ref FROM doc_citations WHERE tenant_id = ? AND doc_id = ?",
        (tenant_id, doc_id),
    ).fetchall()
    ext_cnt = 0
    int_refs: set[str] = set()
    for r in rows:
        ref = str(r["cited_by_ref"] or "").strip()
        if not ref or ref == doc_id:
            continue
        if ref.startswith("doc_"):
            int_refs.add(ref)
        else:
            ext_cnt += 1
    return ext_cnt, frozenset(int_refs)


def upsert_compliance_document(
    db_path: str,
    caller: CallerContext,
    payload: dict[str, Any],
    *,
    runtime: Any | None = None,
) -> dict[str, Any]:
    """实时新增或修订本租户下的合规文档，单篇增量更新倒排索引与反向引用依赖图。"""
    if not isinstance(payload, dict):
        raise ValueError("Document payload must be an object")

    doc_id = parse_strict_str(payload.get("doc_id"), "doc_id", max_len=128)
    category = parse_strict_str(payload.get("category"), "category", default="AML", max_len=64).upper()
    regulation_code = parse_strict_str(
        payload.get("regulation_code"),
        "regulation_code",
        default="",
        allow_empty=True,
        max_len=64,
    )
    clearance_level = parse_strict_int(
        payload.get("clearance_level"),
        "clearance_level",
        default=2,
        min_val=1,
        max_val=4,
    )
    risk_weight = parse_strict_int(
        payload.get("risk_weight"),
        "risk_weight",
        default=10,
        min_val=0,
        max_val=200,
    )
    custom_tag = parse_strict_str(
        payload.get("custom_tag"),
        "custom_tag",
        default="tag_default",
        max_len=64,
    )
    title = parse_strict_str(
        payload.get("title"),
        "title",
        max_len=MAX_DOC_TITLE_LEN,
        allow_whitespace=True,
    )
    body = parse_strict_str(
        payload.get("body"),
        "body",
        max_len=MAX_DOC_BODY_LEN,
        allow_whitespace=True,
    )
    default_ts = int(caller.request_ts or int(time.time()))
    updated_at = parse_strict_int(
        payload.get("updated_at"),
        "updated_at",
        default=default_ts,
        min_val=1,
    )

    if clearance_level not in CLEARANCE_LEVELS.values():
        raise ValueError("clearance_level must be in 1..4")

    raw_citations = payload.get("citations")
    clean_citations: list[str] = []
    if raw_citations is not None:
        if not isinstance(raw_citations, list):
            raise ValueError("citations must be a list")
        if len(raw_citations) > MAX_CITATIONS_PER_UPSERT:
            raise ValueError("Too many citations in a single upsert request")
        for c_ref in raw_citations:
            clean_c = parse_strict_str(c_ref, "citation", max_len=MAX_CITATION_LEN)
            clean_citations.append(clean_c)

    _require_editor_clearance(caller, clearance_level)

    mode = "created"
    now_visible = True
    ext_cnt: int | None = None
    int_refs: frozenset[str] | None = None

    def _apply(conn: Any) -> None:
        nonlocal mode, now_visible, ext_cnt, int_refs
        existing = conn.execute(
            "SELECT tenant_id, clearance_level, status, quarantined FROM compliance_docs WHERE doc_id = ?",
            (doc_id,),
        ).fetchone()
        was_visible = False
        if existing:
            if existing["tenant_id"] != caller.tenant_id:
                raise PermissionError("Document ID belongs to another tenant")
            if int(existing["clearance_level"]) > caller.max_clearance:
                raise PermissionError("Existing document exceeds caller clearance")
            was_visible = existing["status"] == "ACTIVE" and int(existing["quarantined"]) == 0
            keep_q = int(existing["quarantined"])
            now_visible = keep_q == 0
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
            now_visible = True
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
            cur_cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM doc_citations WHERE tenant_id = ? AND doc_id = ?",
                (caller.tenant_id, doc_id),
            ).fetchone()
            existing_cite_cnt = int(cur_cnt_row["cnt"]) if cur_cnt_row else 0
            if existing_cite_cnt + len(clean_citations) > MAX_TOTAL_CITATIONS_PER_DOC:
                raise ValueError("Document citation limit exceeded")
            conn.executemany(
                "INSERT INTO doc_citations(tenant_id, doc_id, cited_by_ref, cited_at) VALUES (?, ?, ?, ?)",
                [(caller.tenant_id, doc_id, c_ref, updated_at) for c_ref in clean_citations],
            )
            if now_visible:
                ext_cnt, int_refs = load_doc_citations_summary(conn, caller.tenant_id, doc_id)
        elif now_visible and not was_visible:
            ext_cnt, int_refs = load_doc_citations_summary(conn, caller.tenant_id, doc_id)

    if runtime is not None:
        callbacks: list[Callable[[], None]] = []

        def _sync_mem() -> None:
            runtime.on_doc_upserted(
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
                now_visible=now_visible,
                ext_cite_count=ext_cnt,
                internal_refs=int_refs,
            )

        callbacks.append(_sync_mem)
        with runtime.write_transaction(on_commit=callbacks) as conn:
            _apply(conn)
    else:
        conn = open_connection(db_path)
        try:
            _apply(conn)
            conn.commit()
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
    *,
    runtime: Any | None = None,
) -> dict[str, Any]:
    """将指定合规文档置为 RETIRED 退役状态，并 O(deg) 扣减反向引用方计数。"""
    if "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("COMPLIANCE_ADMIN role required to retire documents")
    clean_doc_id = parse_strict_str(doc_id, "doc_id", max_len=128)
    now_ts = int(caller.request_ts or int(time.time()))

    def _apply(conn: Any) -> None:
        cur = conn.execute(
            "UPDATE compliance_docs SET status = 'RETIRED', updated_at = ? WHERE tenant_id = ? AND doc_id = ?",
            (now_ts, caller.tenant_id, clean_doc_id),
        )
        if cur.rowcount == 0:
            raise LookupError("Document not found in tenant")

    if runtime is not None:
        callbacks: list[Callable[[], None]] = [
            lambda: runtime.on_doc_visibility_changed(
                caller.tenant_id,
                clean_doc_id,
                now_visible=False,
            )
        ]
        with runtime.write_transaction(on_commit=callbacks) as conn:
            _apply(conn)
    else:
        conn = open_connection(db_path)
        try:
            _apply(conn)
            conn.commit()
        finally:
            conn.close()

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": clean_doc_id,
        "status": "RETIRED",
        "updated_at": now_ts,
    }
