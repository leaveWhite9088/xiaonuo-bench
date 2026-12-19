# -*- coding: utf-8 -*-
"""企业合规文档多维检索、邻近度相关性打分、双轨法规簇折叠与密级管控编排服务。"""
from __future__ import annotations

import time
from typing import Any

from .acl_wall import get_acl_snapshot, is_doc_blocked_by_wall_cached
from .auth import CallerContext, require_admin, resolve_effective_permissions
from .config import DEDUP_JACCARD_THRESHOLD, DEFAULT_PAGE_LIMIT
from .db import get_runtime, pooled_connection, write_transaction
from .doc_indexer import (
    apply_doc_status_change,
    ensure_doc_index,
    jaccard_similarity_from_sets,
    tokenize_text,
)
from .middleware import parse_strict_bool, parse_strict_int, validate_safe_id

_ALLOWED_SORT_FIELDS = frozenset({"score", "updated_at", "risk_weight"})
_ALLOWED_SORT_DIRS = frozenset({"asc", "desc"})
_MAX_BATCH_GET_IDS = 200
_MAX_QUERY_LEN = 512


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
    """执行合规文档检索：走紧凑增量倒排索引、解耦 ACL 快照、双指针词距与分桶剪枝聚类。"""
    norm_sort_by = str(sort_by or "score").strip().lower()
    norm_sort_dir = str(sort_dir or "desc").strip().lower()
    if norm_sort_by not in _ALLOWED_SORT_FIELDS:
        raise ValueError(f"Unsupported sort_by field: {sort_by}")
    if norm_sort_dir not in _ALLOWED_SORT_DIRS:
        raise ValueError(f"Unsupported sort_dir: {sort_dir}")

    lim = parse_strict_int(limit, field="limit", default=DEFAULT_PAGE_LIMIT)
    off = parse_strict_int(offset, field="offset", min_val=0, default=0)

    if len(query) > _MAX_QUERY_LEN:
        raise ValueError("Search query exceeds maximum length")
    norm_cat = str(category or "").strip()
    norm_tag = str(tag_filter or "").strip()

    # 每次请求只解析一次实时有效密级与组织链路（消除原版循环内 N+1 查询）
    _, live_clearance = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
    )
    tenant_rt = get_runtime(db_path).tenant(caller.tenant_id)
    idx = ensure_doc_index(db_path, tenant_rt)
    acl_state = get_acl_snapshot(db_path, caller.tenant_id)

    with tenant_rt.acl_lock:
        org_lineage = acl_state.get_lineage(caller.org_node_id)

    query_terms = list(dict.fromkeys(tokenize_text(query)))
    candidates: list[dict[str, Any]] = []
    term_scores_by_doc: dict[str, float] = {}
    prox_needed_doc_ids: list[str] = []
    query_term_ids: list[int] = []

    with tenant_rt.doc_lock:
        with tenant_rt.acl_lock:
            if query_terms:
                query_term_ids = [
                    idx.term_to_id[t]
                    for t in query_terms
                    if t in idx.term_to_id
                ]
                # 倒排索引召回（若有任何查询词不在词表中则直接无命中）
                candidate_ids: set[str] = set()
                for tid in query_term_ids:
                    pset = idx.postings.get(tid)
                    if pset:
                        candidate_ids.update(pset)
                # 保持原有顺序无关性：后续会按 (-score, -updated_at, doc_id) 严格排序
                records_iter = (idx.docs[did] for did in candidate_ids if did in idx.docs)
            else:
                records_iter = idx.docs.values()

            # 为邻近度保留原始去重 query_terms 顺序对应的 id（跳过完全不在词表中的词用 -1 占位以保持相邻关系正确！）
            ordered_q_tids = [idx.term_to_id.get(t, -1) for t in query_terms] if query_terms else []

            for rec in records_iter:
                if not rec.is_valid_source:
                    continue
                if norm_cat and rec.category != norm_cat:
                    continue
                if norm_tag and rec.custom_tag != norm_tag:
                    continue
                if rec.clearance_level > live_clearance:
                    continue
                if is_doc_blocked_by_wall_cached(acl_state, caller.user_id, org_lineage, rec.doc_id):
                    continue

                if query_terms:
                    term_score = 0.0
                    body_hits = 0
                    for tid in ordered_q_tids:
                        if tid < 0:
                            continue
                        tf_t = rec.title_tf_ids.get(tid, 0)
                        tf_b = rec.body_tf_ids.get(tid, 0)
                        if tf_t or tf_b:
                            term_score += 3.5 * tf_t + 1.0 * tf_b
                            if tf_b:
                                body_hits += 1
                    if body_hits >= 2:
                        prox_needed_doc_ids.append(rec.doc_id)
                else:
                    term_score = 0.0

                term_scores_by_doc[rec.doc_id] = term_score
                candidates.append(
                    {
                        "doc_id": rec.doc_id,
                        "category": rec.category,
                        "regulation_code": rec.regulation_code,
                        "_canon_reg": rec.canon_reg,
                        "_term_ids": rec.uniq_term_ids,
                        "clearance_level": rec.clearance_level,
                        "risk_weight": rec.risk_weight,
                        "custom_tag": rec.custom_tag,
                        "title": rec.title,
                        "snippet": rec.snippet,
                        "citation_count": rec.valid_cite_count,
                        "score": 0.0,
                        "updated_at": rec.updated_at,
                    }
                )

    prox_scores: dict[str, float] = {}
    if prox_needed_doc_ids and len(ordered_q_tids) >= 2:
        with tenant_rt.doc_lock:
            prox_scores = idx.compute_proximity_batch(db_path, prox_needed_doc_ids, ordered_q_tids)

    for item in candidates:
        did = item["doc_id"]
        t_score = term_scores_by_doc[did]
        p_bonus = prox_scores.get(did, 0.0)
        item["score"] = round(t_score + p_bonus + 0.25 * item["citation_count"] + 0.1 * item["risk_weight"], 4)

    candidates.sort(key=lambda d: (-d["score"], -d["updated_at"], d["doc_id"]))

    if deduplicate:
        kept: list[dict[str, Any]] = []
        consumed = [False] * len(candidates)
        # 按归一化法规号预分桶保序，只在同法规号候选间做 Jaccard 比对 + 大小比值剪枝
        buckets: dict[str, list[int]] = {}
        for pos, cand in enumerate(candidates):
            creg = cand["_canon_reg"]
            if creg:
                buckets.setdefault(creg, []).append(pos)

        for i, cand_i in enumerate(candidates):
            if consumed[i]:
                continue
            rep = dict(cand_i)
            cluster_size = 1
            creg = cand_i["_canon_reg"]
            if creg:
                set_i = cand_i["_term_ids"]
                for j in buckets.get(creg, ()):
                    if j <= i or consumed[j]:
                        continue
                    sim = jaccard_similarity_from_sets(
                        set_i,
                        candidates[j]["_term_ids"],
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
        for item in candidates:
            copied = dict(item)
            copied["cluster_size"] = 1
            final_list.append(copied)

    reverse_flag = norm_sort_dir != "asc"
    if reverse_flag:
        final_list.sort(key=lambda d: (-d[norm_sort_by], d["doc_id"]))
    else:
        final_list.sort(key=lambda d: (d[norm_sort_by], d["doc_id"]))

    total_matched = len(final_list)
    if lim < 0:
        sliced = final_list[off:]
    else:
        sliced = final_list[off: off + lim]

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
    """按文档 ID 列表批量获取当前调用者有权访问的完整合规文档（强制租户、隔离、密级与利益冲突墙过滤）。"""
    if not isinstance(doc_ids, list) or not doc_ids:
        raise ValueError("doc_ids must be a non-empty list")
    if len(doc_ids) > _MAX_BATCH_GET_IDS:
        raise ValueError(f"doc_ids exceeds maximum batch size ({_MAX_BATCH_GET_IDS})")

    clean_ids: list[str] = []
    for raw_id in doc_ids:
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValueError("doc_ids must contain non-empty strings")
        clean_ids.append(raw_id.strip())

    _, live_clearance = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
    )
    tenant_rt = get_runtime(db_path).tenant(caller.tenant_id)
    acl_state = get_acl_snapshot(db_path, caller.tenant_id)
    with tenant_rt.acl_lock:
        org_lineage = acl_state.get_lineage(caller.org_node_id)

    unique_ids = list(dict.fromkeys(clean_ids))
    placeholders = ",".join("?" for _ in unique_ids)
    with pooled_connection(db_path) as conn:
        rows = conn.execute(
            f"SELECT doc_id, tenant_id, category, regulation_code, clearance_level, "
            f"risk_weight, custom_tag, title, body, status, quarantined, updated_at "
            f"FROM compliance_docs "
            f"WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0 "
            f"AND clearance_level <= ? AND doc_id IN ({placeholders})",
            (caller.tenant_id, live_clearance, *unique_ids),
        ).fetchall()

    by_id = {str(r["doc_id"]): r for r in rows}
    items = []
    with tenant_rt.acl_lock:
        for did in clean_ids:
            r = by_id.get(did)
            if r is None:
                continue
            if is_doc_blocked_by_wall_cached(acl_state, caller.user_id, org_lineage, did):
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
    clean_doc_id = validate_safe_id(doc_id, field="doc_id")
    q_bool = parse_strict_bool(quarantined, field="quarantined", default=True)
    now_ts = int(caller.request_ts or int(time.time()))
    q_val = 1 if q_bool else 0

    tenant_rt = get_runtime(db_path).tenant(caller.tenant_id)
    with tenant_rt.lock:
        with write_transaction(db_path) as conn:
            cur = conn.execute(
                "UPDATE compliance_docs SET quarantined = ?, updated_at = ? "
                "WHERE tenant_id = ? AND doc_id = ?",
                (q_val, now_ts, caller.tenant_id, clean_doc_id),
            )
            if cur.rowcount == 0:
                raise LookupError(f"Document not found in tenant: {clean_doc_id}")

        apply_doc_status_change(
            db_path,
            caller.tenant_id,
            clean_doc_id,
            quarantined=q_val,
            updated_at=now_ts,
        )

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": clean_doc_id,
        "quarantined": q_bool,
        "updated_at": now_ts,
    }
