# -*- coding: utf-8 -*-
"""企业合规文档实时流式入库、正文修订（Upsert）与退役归档（Retire）服务。

性能与安全改造要点：
- 写入路径收敛为**单条连接 + 单次写事务**（原版逐条 `INSERT` 各自独立提交）；
- 引用登记追加**引用条目数上限 + 单引用长度上限**，阻断超长引用洪水把
  `doc_citations` 与后续引用传播打分拖入线性膨胀；
- 状态翻转（upsert / retire / quarantine）**显式失效该文档的紧凑分词缓存条目**，
  保证内部 `doc_` 引用源状态变化对后续检索与引用计数即时精确生效。
"""
from __future__ import annotations

import time
from typing import Any

from .auth import CallerContext
from .config import (
    CLEARANCE_LEVELS,
    MAX_CITATIONS_PER_DOC,
    MAX_REF_LEN,
)
from .db import write_transaction
from .doc_indexer import DOC_TOKEN_CACHE


def _require_editor_clearance(caller: CallerContext, doc_clearance: int) -> None:
    if "SENIOR_AUDITOR" not in caller.effective_roles and "COMPLIANCE_ADMIN" not in caller.effective_roles:
        raise PermissionError("SENIOR_AUDITOR or COMPLIANCE_ADMIN role required to write documents")
    if doc_clearance > caller.max_clearance:
        raise PermissionError("Cannot create or modify document above caller clearance level")


def _normalize_citations(citations: Any) -> list[str]:
    if not isinstance(citations, list) or not citations:
        return []
    if len(citations) > MAX_CITATIONS_PER_DOC:
        raise ValueError("citations list exceeds maximum allowed size")
    normalized: list[str] = []
    for raw_ref in citations:
        ref = str(raw_ref or "").strip()
        if not ref:
            continue
        if len(ref) > MAX_REF_LEN:
            raise ValueError("citation reference exceeds maximum allowed length")
        normalized.append(ref)
    return normalized


def upsert_compliance_document(
    db_path: str,
    caller: CallerContext,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """实时新增或修订本租户下的合规文档，并同步登记可选引用记录。"""
    doc_id = str(payload.get("doc_id") or "").strip()
    category = str(payload.get("category") or "AML").strip().upper()
    regulation_code = str(payload.get("regulation_code") or "").strip()
    clearance_level = int(payload.get("clearance_level") or 2)
    risk_weight = int(payload.get("risk_weight") or 10)
    custom_tag = str(payload.get("custom_tag") or "tag_default").strip()
    title = str(payload.get("title") or "").strip()
    body = str(payload.get("body") or "").strip()
    updated_at = int(payload.get("updated_at") or caller.request_ts or int(time.time()))
    citations = _normalize_citations(payload.get("citations") or [])

    if not doc_id or not title or not body:
        raise ValueError("doc_id, title, and body are required")
    if len(doc_id) > 128:
        raise ValueError("doc_id is too long")
    if clearance_level not in CLEARANCE_LEVELS.values():
        raise ValueError("clearance_level must be in 1..4")
    if risk_weight < 0 or risk_weight > 200:
        raise ValueError("risk_weight must be between 0 and 200")

    _require_editor_clearance(caller, clearance_level)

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
                [(caller.tenant_id, doc_id, ref, updated_at) for ref in citations],
            )

    DOC_TOKEN_CACHE.invalidate(db_path, doc_id)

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
    with write_transaction(db_path) as conn:
        cur = conn.execute(
            "UPDATE compliance_docs SET status = 'RETIRED', updated_at = ? WHERE tenant_id = ? AND doc_id = ?",
            (now_ts, caller.tenant_id, doc_id),
        )
        if cur.rowcount == 0:
            raise LookupError(f"Document not found in tenant: {doc_id}")

    DOC_TOKEN_CACHE.invalidate(db_path, doc_id)

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": doc_id,
        "status": "RETIRED",
        "updated_at": now_ts,
    }
