# -*- coding: utf-8 -*-
"""企业合规文档实时流式入库、正文修订（Upsert）与退役归档（Retire）服务。"""
from __future__ import annotations

import sqlite3
import time
from typing import Any

from .acl_wall import is_doc_blocked_on_conn
from .auth import CallerContext
from .config import CLEARANCE_LEVELS
from .db import GatewayRuntime, open_connection
from .middleware import require_strict_int, require_strict_str

MAX_CITATIONS_PER_REQUEST = 200
MAX_DOC_BODY_LEN = 256 * 1024
MAX_DOC_TITLE_LEN = 512


def _require_editor_clearance(caller: CallerContext, doc_clearance: int) -> None:
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("SENIOR_AUDITOR or COMPLIANCE_ADMIN role required to write documents")
    if doc_clearance > caller.max_clearance:
        raise PermissionError("Cannot create or modify document above caller clearance level")


def upsert_compliance_document(
    db_path: str,
    caller: CallerContext,
    payload: dict[str, Any],
    *,
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """实时新增或修订本租户下的合规文档，批量登记引用并 O(deg) 增量刷新倒排与反向引用图。"""
    if not isinstance(payload, dict):
        raise ValueError("Payload must be a JSON object")

    doc_id = require_strict_str(payload.get("doc_id"), "doc_id", max_len=128)
    raw_cat = payload.get("category")
    category = require_strict_str(
        "AML" if raw_cat is None else raw_cat,
        "category",
        allow_empty=False,
        max_len=64,
    ).upper()
    raw_reg = payload.get("regulation_code")
    regulation_code = require_strict_str(
        "" if raw_reg is None else raw_reg,
        "regulation_code",
        allow_empty=True,
        max_len=64,
    )
    raw_cl = payload.get("clearance_level")
    clearance_level = (
        2 if raw_cl is None else require_strict_int(raw_cl, "clearance_level", min_val=1, max_val=4)
    )
    raw_rw = payload.get("risk_weight")
    risk_weight = (
        10 if raw_rw is None else require_strict_int(raw_rw, "risk_weight", min_val=0, max_val=200)
    )
    raw_tag = payload.get("custom_tag")
    custom_tag = require_strict_str(
        "tag_default" if raw_tag is None else raw_tag,
        "custom_tag",
        allow_empty=False,
        max_len=128,
    )
    title = require_strict_str(payload.get("title"), "title", max_len=MAX_DOC_TITLE_LEN)
    body = require_strict_str(payload.get("body"), "body", max_len=MAX_DOC_BODY_LEN)

    raw_upd = payload.get("updated_at")
    if raw_upd is None:
        updated_at = int(caller.request_ts or int(time.time()))
    else:
        upd_cand = require_strict_int(raw_upd, "updated_at", min_val=0)
        updated_at = upd_cand if upd_cand > 0 else int(caller.request_ts or int(time.time()))

    raw_citations = payload.get("citations")
    clean_citations: list[str] = []
    if raw_citations is not None:
        if not isinstance(raw_citations, list):
            raise ValueError("citations must be a list of strings")
        if len(raw_citations) > MAX_CITATIONS_PER_REQUEST:
            raise ValueError(f"citations count exceeds limit ({MAX_CITATIONS_PER_REQUEST})")
        seen_batch: set[str] = set()
        for c_ref in raw_citations:
            ref_s = require_strict_str(c_ref, "citations[]", allow_empty=True, max_len=128)
            if ref_s and ref_s != doc_id and ref_s not in seen_batch:
                seen_batch.add(ref_s)
                clean_citations.append(ref_s)

    if clearance_level not in CLEARANCE_LEVELS.values():
        raise ValueError("clearance_level must be in 1..4")

    _require_editor_clearance(caller, clearance_level)

    def _apply(conn: sqlite3.Connection) -> tuple[str, int]:
        existing = conn.execute(
            "SELECT tenant_id, clearance_level, quarantined FROM compliance_docs WHERE doc_id = ?",
            (doc_id,),
        ).fetchone()
        if existing:
            if existing["tenant_id"] != caller.tenant_id:
                raise PermissionError("Document ID belongs to another tenant")
            if int(existing["clearance_level"]) > caller.max_clearance:
                raise PermissionError("Existing document exceeds caller clearance")
            if "COMPLIANCE_ADMIN" not in caller.effective_roles and is_doc_blocked_on_conn(
                conn, caller.tenant_id, caller.user_id, doc_id
            ):
                raise PermissionError("Caller is blocked from modifying this document by ACL policy")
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
        return mode, keep_q

    if runtime is not None:
        with runtime.write_tx() as conn:
            mode, keep_q = _apply(conn)
            doc_lock = runtime.tenant_doc_lock(caller.tenant_id)
            with doc_lock:
                doc_idx_obj = runtime.doc_indices.get(caller.tenant_id)
                if doc_idx_obj is not None:
                    doc_idx_obj.apply_upsert(
                        doc_id=doc_id,
                        category=category,
                        regulation_code=regulation_code,
                        clearance_level=clearance_level,
                        risk_weight=risk_weight,
                        custom_tag=custom_tag,
                        title=title,
                        body=body,
                        quarantined=(keep_q != 0),
                        updated_at=updated_at,
                        new_citations=clean_citations,
                    )
            runtime.bump_doc_epoch(caller.tenant_id)
    else:
        conn = open_connection(db_path, autocommit=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            mode, _ = _apply(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """将指定合规文档置为 RETIRED 退役状态，并 O(deg) 增量摘除倒排与有效引用源贡献。"""
    if "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("COMPLIANCE_ADMIN role required to retire documents")
    clean_doc_id = require_strict_str(doc_id, "doc_id", max_len=128)
    now_ts = int(caller.request_ts or int(time.time()))

    def _apply(conn: sqlite3.Connection) -> None:
        cur = conn.execute(
            "UPDATE compliance_docs SET status = 'RETIRED', updated_at = ? WHERE tenant_id = ? AND doc_id = ?",
            (now_ts, caller.tenant_id, clean_doc_id),
        )
        if cur.rowcount == 0:
            raise LookupError(f"Document not found in tenant: {clean_doc_id}")

    if runtime is not None:
        with runtime.write_tx() as conn:
            _apply(conn)
            doc_lock = runtime.tenant_doc_lock(caller.tenant_id)
            with doc_lock:
                doc_idx_obj = runtime.doc_indices.get(caller.tenant_id)
                if doc_idx_obj is not None:
                    doc_idx_obj.apply_retire(clean_doc_id, now_ts)
            runtime.bump_doc_epoch(caller.tenant_id)
    else:
        conn = open_connection(db_path, autocommit=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            _apply(conn)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": clean_doc_id,
        "status": "RETIRED",
        "updated_at": now_ts,
    }
