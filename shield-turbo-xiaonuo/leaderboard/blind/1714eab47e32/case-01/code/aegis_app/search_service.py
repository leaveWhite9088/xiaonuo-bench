# -*- coding: utf-8 -*-
"""企业合规文档多维检索、邻近度相关性打分、双轨法规簇折叠与密级管控编排服务。"""
from __future__ import annotations

import time
from typing import Any

from .acl_wall import get_acl_snapshot, is_doc_blocked_fast
from .auth import CallerContext, require_admin, resolve_effective_permissions
from .config import DEDUP_JACCARD_THRESHOLD, DEFAULT_PAGE_LIMIT
from .db import get_db_connection
from .delegation import get_perm_snapshot
from .doc_indexer import (
    CompactDocEntry,
    compute_phrase_proximity_bonus_from_positions,
    get_tenant_doc_index,
    jaccard_similarity_from_id_sets,
    tokenize_text,
)
from .runtime import get_tenant_runtime

_ALLOWED_SORT_FIELDS = frozenset({"score", "updated_at", "risk_weight"})
_ALLOWED_SORT_DIRS = frozenset({"asc", "desc"})
_MAX_BATCH_GET_IDS = 200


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
    """执行合规文档检索：融合委托有效密级、独立隔离墙快照、紧凑增量倒排与双轨法规号折叠。"""
    norm_sort_by = str(sort_by or "score").strip().lower()
    if norm_sort_by not in _ALLOWED_SORT_FIELDS:
        raise ValueError(f"Unsupported sort_by field: {sort_by}")
    norm_sort_dir = str(sort_dir or "desc").strip().lower()
    if norm_sort_dir not in _ALLOWED_SORT_DIRS:
        raise ValueError(f"Unsupported sort_dir: {sort_dir}")

    _, live_clearance = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
    )
    perm_snap = get_perm_snapshot(db_path, caller.tenant_id)
    u_info = perm_snap.users.get(caller.user_id)
    if u_info is None or u_info[2] != 1:
        return {
            "tenant_id": caller.tenant_id,
            "total_matched": 0,
            "returned_count": 0,
            "items": [],
        }
    lineage = perm_snap.org_lineage.get(u_info[0], (u_info[0],))
    acl_snap = get_acl_snapshot(db_path, caller.tenant_id)

    query_terms = list(dict.fromkeys(tokenize_text(query)))
    rt = get_tenant_runtime(db_path, caller.tenant_id)
    doc_index = get_tenant_doc_index(db_path, caller.tenant_id)

    candidates: list[tuple[dict[str, Any], frozenset[int]]] = []
    with rt.doc_lock:
        if query_terms:
            matched_ids: set[str] = set()
            postings = doc_index.postings
            for term in query_terms:
                pset = postings.get(term)
                if pset:
                    matched_ids.update(pset)
        else:
            matched_ids = set(doc_index.active_doc_ids)

        docs_map = doc_index.docs
        for did in matched_ids:
            entry: CompactDocEntry | None = docs_map.get(did)
            if entry is None or not entry.is_live():
                continue
            if category and entry.category != category:
                continue
            if tag_filter and entry.custom_tag != tag_filter:
                continue
            if entry.clearance_level > live_clearance:
                continue
            if is_doc_blocked_fast(acl_snap, caller.user_id, lineage, did):
                continue

            if query_terms:
                t_tf = entry.title_tf
                b_tf = entry.body_tf
                term_score = 0.0
                for t in query_terms:
                    tc = t_tf.get(t, 0)
                    bc = b_tf.get(t, 0)
                    if tc:
                        term_score += 3.5 * (5 if tc > 5 else tc)
                    if bc:
                        term_score += 1.0 * (12 if bc > 12 else bc)
                prox_bonus = compute_phrase_proximity_bonus_from_positions(
                    entry.body_positions,
                    query_terms,
                )
            else:
                term_score = 0.0
                prox_bonus = 0.0

            cite_cnt = entry.citation_count
            risk_w = entry.risk_weight
            total_score = round(term_score + prox_bonus + 0.25 * cite_cnt + 0.1 * risk_w, 4)

            candidates.append(
                (
                    {
                        "doc_id": did,
                        "category": entry.category,
                        "regulation_code": entry.regulation_code,
                        "_canon_reg": entry.canon_reg,
                        "clearance_level": entry.clearance_level,
                        "risk_weight": risk_w,
                        "custom_tag": entry.custom_tag,
                        "title": entry.title,
                        "snippet": entry.snippet,
                        "citation_count": cite_cnt,
                        "score": total_score,
                        "updated_at": entry.updated_at,
                    },
                    entry.uniq_token_ids,
                )
            )

    candidates.sort(key=lambda pair: (-pair[0]["score"], -pair[0]["updated_at"], pair[0]["doc_id"]))

    if deduplicate:
        kept: list[dict[str, Any]] = []
        n = len(candidates)
        consumed = [False] * n
        for i in range(n):
            if consumed[i]:
                continue
            rep_dict, rep_ids = candidates[i]
            rep = dict(rep_dict)
            rep_canon = rep["_canon_reg"]
            cluster_size = 1
            if rep_canon:
                for j in range(i + 1, n):
                    if consumed[j]:
                        continue
                    cand_dict, cand_ids = candidates[j]
                    if cand_dict["_canon_reg"] != rep_canon:
                        continue
                    sim = jaccard_similarity_from_id_sets(
                        rep_ids,
                        cand_ids,
                        threshold=DEDUP_JACCARD_THRESHOLD,
                    )
                    if sim >= DEDUP_JACCARD_THRESHOLD:
                        consumed[j] = True
                        cluster_size += 1
            rep["cluster_size"] = cluster_size
            kept.append(rep)
        final_list = kept
    else:
        final_list = []
        for item_dict, _ in candidates:
            copied = dict(item_dict)
            copied["cluster_size"] = 1
            final_list.append(copied)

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

    items_out = [{k: v for k, v in doc.items() if not k.startswith("_")} for doc in sliced]
    return {
        "tenant_id": caller.tenant_id,
        "total_matched": total_matched,
        "returned_count": len(items_out),
        "items": items_out,
    }


def batch_get_documents(
    db_path: str,
    caller: CallerContext,
    doc_ids: list[str],
) -> dict[str, Any]:
    """按文档 ID 列表批量获取调用者有权访问的完整合规文档（严格校验租户、状态、隔离、密级与隔离墙）。"""
    if not isinstance(doc_ids, list) or not doc_ids:
        raise ValueError("doc_ids must be a non-empty list")
    if len(doc_ids) > _MAX_BATCH_GET_IDS:
        raise ValueError(f"doc_ids exceeds maximum batch size ({_MAX_BATCH_GET_IDS})")

    clean_ids = [str(d or "").strip() for d in doc_ids]
    _, live_clearance = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
    )
    perm_snap = get_perm_snapshot(db_path, caller.tenant_id)
    u_info = perm_snap.users.get(caller.user_id)
    if u_info is None or u_info[2] != 1:
        return {"requested": len(clean_ids), "found": 0, "items": []}
    lineage = perm_snap.org_lineage.get(u_info[0], (u_info[0],))
    acl_snap = get_acl_snapshot(db_path, caller.tenant_id)

    unique_ids = list(dict.fromkeys(did for did in clean_ids if did))
    if not unique_ids:
        return {"requested": len(clean_ids), "found": 0, "items": []}

    placeholders = ",".join("?" for _ in unique_ids)
    with get_db_connection(db_path) as conn:
        rows = conn.execute(
            f"SELECT doc_id, tenant_id, category, regulation_code, clearance_level, "
            f"risk_weight, custom_tag, title, body, status, quarantined, updated_at "
            f"FROM compliance_docs "
            f"WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0 AND doc_id IN ({placeholders})",
            (caller.tenant_id, *unique_ids),
        ).fetchall()

    by_id = {str(r["doc_id"]): r for r in rows}
    items = []
    for did in clean_ids:
        r = by_id.get(did)
        if not r:
            continue
        if int(r["clearance_level"]) > live_clearance:
            continue
        if is_doc_blocked_fast(acl_snap, caller.user_id, lineage, did):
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
        "requested": len(clean_ids),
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
    now_ts = int(caller.request_ts or int(time.time()))
    q_val = 1 if quarantined else 0
    rt = get_tenant_runtime(db_path, caller.tenant_id)
    with rt.doc_lock:
        with get_db_connection(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "UPDATE compliance_docs SET quarantined = ?, updated_at = ? "
                "WHERE tenant_id = ? AND doc_id = ?",
                (q_val, now_ts, caller.tenant_id, doc_id),
            )
            if cur.rowcount == 0:
                raise LookupError(f"Document not found in tenant: {doc_id}")
            conn.execute("COMMIT")

        if rt.doc_index is not None:
            rt.doc_index.apply_quarantine(doc_id, bool(q_val), now_ts)
        rt.doc_epoch += 1

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": doc_id,
        "quarantined": bool(q_val),
        "updated_at": now_ts,
    }
