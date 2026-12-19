# -*- coding: utf-8 -*-
"""企业合规文档多维检索、邻近度相关性打分、双轨法规簇折叠与密级管控编排服务。"""
from __future__ import annotations

import time
from typing import Any

from .auth import (
    CallerContext,
    is_doc_blocked_by_acl,
    require_admin,
    resolve_effective_permissions,
)
from .config import DEFAULT_PAGE_LIMIT
from .db import borrow_connection
from .doc_indexer import (
    CompactDocEntry,
    compute_phrase_proximity_bonus_positions,
    get_tenant_doc_index,
    jaccard_similarity_from_sets,
    notify_doc_state_changed,
    tokenize_text,
)
from .validation import MAX_BATCH_GET_DOCS

_ALLOWED_SORT_FIELDS = frozenset({"score", "updated_at", "risk_weight"})


def search_documents(
    db_path: str,
    caller: CallerContext,
    *,
    query: str = "",
    category: str = "",
    tag_filter: str = "",
    deduplicate: bool = True,
    sort_by: str = "score",
    sort_dir: str = "desc",
    limit: int = DEFAULT_PAGE_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    """执行合规文档检索：融合委托有效密级、三级利益冲突墙、双指针词距加成与按法规分桶去重。"""
    norm_sort_by = str(sort_by or "score").strip().lower()
    if norm_sort_by not in _ALLOWED_SORT_FIELDS:
        raise ValueError(f"Unsupported sort_by field: {sort_by}")
    norm_sort_dir = str(sort_dir or "desc").strip().lower()
    if norm_sort_dir not in ("asc", "desc"):
        raise ValueError(f"Unsupported sort_dir: {sort_dir}")

    # 认证外仅计算一次实时有效密级（含 1~2 跳自然过期无写降级），绝不在文档循环内反复查库
    _, live_clearance = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
    )

    doc_index = get_tenant_doc_index(db_path, caller.tenant_id)
    query_terms = list(dict.fromkeys(tokenize_text(query)))

    if query_terms:
        q_term_ids: list[int] = []
        candidate_ids: set[str] = set()
        for t in query_terms:
            tid = doc_index.lookup_term_id(t)
            if tid is not None:
                q_term_ids.append(tid)
                posting = doc_index.postings.get(tid)
                if posting:
                    candidate_ids.update(posting)
            else:
                # 保留占位 ID 以准确维持相邻查询词对关系
                q_term_ids.append(-1)
        if not candidate_ids:
            return {
                "tenant_id": caller.tenant_id,
                "total_matched": 0,
                "returned_count": 0,
                "items": [],
            }
    else:
        q_term_ids = []
        candidate_ids = set(doc_index.active_doc_ids)

    norm_cat = str(category or "").strip()
    norm_tag = str(tag_filter or "").strip()
    docs_map = doc_index.docs

    scored: list[tuple[dict[str, Any], CompactDocEntry]] = []
    for doc_id in candidate_ids:
        entry = docs_map.get(doc_id)
        if entry is None or not entry.is_live:
            continue
        if norm_cat and entry.category != norm_cat:
            continue
        if norm_tag and entry.custom_tag != norm_tag:
            continue
        if entry.clearance_level > live_clearance:
            continue
        if is_doc_blocked_by_acl(db_path, caller.tenant_id, caller.user_id, doc_id):
            continue

        if q_term_ids:
            title_tf = entry.title_tf
            body_tf = entry.body_tf
            term_score = 0.0
            for tid in q_term_ids:
                if tid < 0:
                    continue
                t_c = title_tf.get(tid, 0)
                b_c = body_tf.get(tid, 0)
                if t_c or b_c:
                    term_score += 3.5 * t_c + 1.0 * b_c
            prox_bonus = compute_phrase_proximity_bonus_positions(entry.body_positions, q_term_ids)
        else:
            term_score = 0.0
            prox_bonus = 0.0

        cite_cnt = entry.valid_citation_count
        total_score = round(term_score + prox_bonus + 0.25 * cite_cnt + 0.1 * entry.risk_weight, 4)

        item = {
            "doc_id": entry.doc_id,
            "category": entry.category,
            "regulation_code": entry.regulation_code,
            "clearance_level": entry.clearance_level,
            "risk_weight": entry.risk_weight,
            "custom_tag": entry.custom_tag,
            "title": entry.title,
            "snippet": entry.snippet,
            "citation_count": cite_cnt,
            "score": total_score,
            "updated_at": entry.updated_at,
        }
        scored.append((item, entry))

    scored.sort(key=lambda pair: (-pair[0]["score"], -pair[0]["updated_at"], pair[0]["doc_id"]))

    if deduplicate:
        kept: list[dict[str, Any]] = []
        # 按归一化法规号分桶进行同簇贪心折叠，大幅降低成对比较次数
        bucket_reps: dict[str, list[tuple[dict[str, Any], frozenset[int]]]] = {}
        for item, entry in scored:
            canon = entry.canon_reg
            if not canon:
                item["cluster_size"] = 1
                kept.append(item)
                continue
            reps = bucket_reps.get(canon)
            if reps is None:
                item["cluster_size"] = 1
                bucket_reps[canon] = [(item, entry.token_set)]
                kept.append(item)
                continue
            merged = False
            cand_set = entry.token_set
            for rep_item, rep_set in reps:
                if jaccard_similarity_from_sets(rep_set, cand_set) >= 0.70:
                    rep_item["cluster_size"] += 1
                    merged = True
                    break
            if not merged:
                item["cluster_size"] = 1
                reps.append((item, cand_set))
                kept.append(item)
        final_list = kept
    else:
        for item, _ in scored:
            item["cluster_size"] = 1
        final_list = [item for item, _ in scored]

    reverse_flag = norm_sort_dir != "asc"
    if reverse_flag:
        final_list.sort(key=lambda d: (-d[norm_sort_by], d["doc_id"]))
    else:
        final_list.sort(key=lambda d: (d[norm_sort_by], d["doc_id"]))

    total_matched = len(final_list)
    safe_offset = max(0, offset)
    if limit < 0:
        sliced = final_list[safe_offset:]
    else:
        sliced = final_list[safe_offset: safe_offset + limit]

    return {
        "tenant_id": caller.tenant_id,
        "total_matched": total_matched,
        "returned_count": len(sliced),
        "items": sliced,
    }


def batch_get_documents(
    db_path: str,
    caller: CallerContext,
    doc_ids: list[str],
) -> dict[str, Any]:
    """按文档 ID 列表批量获取当前租户且调用者有权访问（密级 + 隔离墙 + 状态 + 未隔离）的完整文档。"""
    if not isinstance(doc_ids, list) or not doc_ids:
        raise ValueError("doc_ids must be a non-empty list")
    if len(doc_ids) > MAX_BATCH_GET_DOCS:
        raise ValueError(f"doc_ids exceeds maximum batch size of {MAX_BATCH_GET_DOCS}")

    clean_ids: list[str] = []
    for d in doc_ids:
        if not isinstance(d, str) or not d.strip():
            continue
        clean_ids.append(d.strip())
    if not clean_ids:
        return {"requested": len(doc_ids), "found": 0, "items": []}

    _, live_clearance = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
    )

    placeholders = ",".join("?" for _ in clean_ids)
    with borrow_connection(db_path) as conn:
        rows = conn.execute(
            f"SELECT doc_id, tenant_id, category, regulation_code, clearance_level, "
            f"risk_weight, custom_tag, title, body, status, quarantined, updated_at "
            f"FROM compliance_docs WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0 "
            f"AND doc_id IN ({placeholders})",
            (caller.tenant_id, *clean_ids),
        ).fetchall()

    by_id = {r["doc_id"]: r for r in rows}
    items = []
    for did in clean_ids:
        r = by_id.get(did)
        if not r:
            continue
        if int(r["clearance_level"]) > live_clearance:
            continue
        if is_doc_blocked_by_acl(db_path, caller.tenant_id, caller.user_id, did):
            continue
        items.append(
            {
                "doc_id": r["doc_id"],
                "tenant_id": r["tenant_id"],
                "category": r["category"],
                "regulation_code": r["regulation_code"],
                "clearance_level": int(r["clearance_level"]),
                "risk_weight": int(r["risk_weight"]),
                "custom_tag": r["custom_tag"],
                "title": r["title"],
                "body": r["body"],
                "updated_at": int(r["updated_at"]),
            }
        )
    return {
        "requested": len(doc_ids),
        "found": len(items),
        "items": items,
    }


def set_document_quarantine(
    db_path: str,
    caller: CallerContext,
    *,
    doc_id: str,
    quarantined: bool,
) -> dict[str, Any]:
    require_admin(caller)
    did = str(doc_id or "").strip()
    if not did:
        raise ValueError("doc_id is required")
    now_ts = int(caller.request_ts or int(time.time()))
    q_val = 1 if quarantined else 0
    with borrow_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE compliance_docs SET quarantined = ?, updated_at = ? "
            "WHERE tenant_id = ? AND doc_id = ?",
            (q_val, now_ts, caller.tenant_id, did),
        )
        if cur.rowcount == 0:
            conn.execute("ROLLBACK")
            raise LookupError(f"Document not found in tenant: {did}")
        conn.execute("COMMIT")

    notify_doc_state_changed(
        db_path,
        caller.tenant_id,
        doc_id=did,
        quarantined=q_val,
        updated_at=now_ts,
    )

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": did,
        "quarantined": bool(q_val),
        "updated_at": now_ts,
    }
