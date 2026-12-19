# -*- coding: utf-8 -*-
"""企业合规文档多维检索、双指针邻近度打分、集合比值剪枝双轨法规簇折叠与密级管控编排服务。"""
from __future__ import annotations

import pathlib
import time
from typing import Any

from ._runtime import (
    MAX_BATCH_GET_DOCS,
    MAX_QUERY_LEN,
    MAX_QUERY_TERMS,
    REGISTRY,
    require_clean_str,
    require_strict_bool,
    require_strict_int,
)
from .acl_wall import get_user_blocked_checker
from .auth import (
    CallerContext,
    require_admin,
    resolve_effective_permissions,
)
from .config import DEDUP_JACCARD_THRESHOLD, DEFAULT_PAGE_LIMIT
from .db import borrow_connection
from .doc_indexer import (
    DOC_INDEX_MANAGER,
    CompactDocNode,
    compute_phrase_proximity_bonus_from_pos_map,
    jaccard_meets_threshold,
    tokenize_text,
)

_ALLOWED_SORT_FIELDS = frozenset({"score", "updated_at", "risk_weight"})
_ALLOWED_SORT_DIRS = frozenset({"asc", "desc"})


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
    """执行合规文档检索：基于紧凑增量倒排索引、双指针词距、跨租户零侧信道引用分与集合剪枝聚类。"""
    q_str = require_clean_str(query or "", "q", max_len=MAX_QUERY_LEN, allow_empty=True)
    cat_str = require_clean_str(category or "", "category", max_len=64, allow_empty=True)
    tag_str = require_clean_str(tag_filter or "", "tag_filter", max_len=128, allow_empty=True)
    s_by_raw = require_clean_str(sort_by or "score", "sort_by", max_len=32).lower()
    s_dir_raw = require_clean_str(sort_dir or "desc", "sort_dir", max_len=16).lower()

    if s_by_raw not in _ALLOWED_SORT_FIELDS:
        raise ValueError(f"Unsupported sort_by field: {sort_by}")
    if s_dir_raw not in _ALLOWED_SORT_DIRS:
        raise ValueError(f"Unsupported sort_dir: {sort_dir}")

    lim_val = require_strict_int(limit, "limit", min_val=-1, max_val=200)
    off_val = require_strict_int(offset, "offset", min_val=0, max_val=100000)

    query_terms = list(dict.fromkeys(tokenize_text(q_str)))
    if len(query_terms) > MAX_QUERY_TERMS:
        raise ValueError(f"Query distinct terms exceed budget {MAX_QUERY_TERMS}")

    norm_db = str(pathlib.Path(db_path).resolve())
    _, live_clearance = resolve_effective_permissions(
        norm_db,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
    )
    is_blocked = get_user_blocked_checker(norm_db, caller.tenant_id, caller.user_id)

    doc_lock = REGISTRY.get_tenant_doc_lock(norm_db, caller.tenant_id)
    idx = DOC_INDEX_MANAGER.get_or_load(norm_db, caller.tenant_id)

    candidates: list[tuple[CompactDocNode, float]] = []
    with doc_lock:
        if query_terms:
            hit_doc_ids: set[str] = set()
            postings = idx.postings
            for term in query_terms:
                p_set = postings.get(term)
                if p_set:
                    hit_doc_ids |= p_set
            candidate_ids = hit_doc_ids
        else:
            candidate_ids = set(idx.active_doc_ids)

        docs_map = idx.docs
        for did in candidate_ids:
            node = docs_map.get(did)
            if node is None or not node.is_searchable:
                continue
            if cat_str and node.category != cat_str:
                continue
            if tag_str and node.custom_tag != tag_str:
                continue
            if node.clearance_level > live_clearance:
                continue
            if is_blocked(did):
                continue

            if query_terms:
                t_tf = node.title_tf
                b_tf = node.body_tf
                term_score = 0.0
                for t in query_terms:
                    tc = t_tf.get(t, 0)
                    bc = b_tf.get(t, 0)
                    if tc:
                        term_score += 3.5 * tc  # 已在入库时 min(..., 5) 封顶
                    if bc:
                        term_score += 1.0 * bc  # 已在入库时 min(..., 12) 封顶
                prox_bonus = compute_phrase_proximity_bonus_from_pos_map(node.body_pos, query_terms)
            else:
                term_score = 0.0
                prox_bonus = 0.0

            cite_cnt = node.valid_citation_count
            total_score = round(term_score + prox_bonus + 0.25 * cite_cnt + 0.1 * node.risk_weight, 4)
            candidates.append((node, total_score))

        # 与原版严格一致的去重前确定性排序：(-score, -updated_at, doc_id)
        candidates.sort(key=lambda item: (-item[1], -item[0].updated_at, item[0].doc_id))

        if deduplicate:
            # 按归一化法规号 canon_reg 分桶，仅在同桶代表文档间做带基数比值剪枝的 Jaccard 折叠，复杂度从 O(M^2) 降至 O(M * k_reg) 且结果 100% 等价！
            reps_by_reg: dict[str, list[tuple[frozenset[str], dict[str, Any]]]] = {}
            kept: list[dict[str, Any]] = []

            for node, sc in candidates:
                creg = node.canon_reg
                merged = False
                if creg:
                    reg_reps = reps_by_reg.get(creg)
                    if reg_reps:
                        n_vocab = node.vocab
                        for rep_vocab, rep_dict in reg_reps:
                            if jaccard_meets_threshold(rep_vocab, n_vocab, DEDUP_JACCARD_THRESHOLD):
                                rep_dict["cluster_size"] += 1
                                merged = True
                                break
                if not merged:
                    rep_obj = {
                        "doc_id": node.doc_id,
                        "category": node.category,
                        "regulation_code": node.regulation_code,
                        "clearance_level": node.clearance_level,
                        "risk_weight": node.risk_weight,
                        "custom_tag": node.custom_tag,
                        "title": node.title,
                        "snippet": node.snippet,
                        "citation_count": node.valid_citation_count,
                        "score": sc,
                        "updated_at": node.updated_at,
                        "cluster_size": 1,
                    }
                    kept.append(rep_obj)
                    if creg:
                        reps_by_reg.setdefault(creg, []).append((node.vocab, rep_obj))
            final_list = kept
        else:
            final_list = [
                {
                    "doc_id": node.doc_id,
                    "category": node.category,
                    "regulation_code": node.regulation_code,
                    "clearance_level": node.clearance_level,
                    "risk_weight": node.risk_weight,
                    "custom_tag": node.custom_tag,
                    "title": node.title,
                    "snippet": node.snippet,
                    "citation_count": node.valid_citation_count,
                    "score": sc,
                    "updated_at": node.updated_at,
                    "cluster_size": 1,
                }
                for node, sc in candidates
            ]

    reverse_flag = s_dir_raw != "asc"
    if reverse_flag:
        final_list.sort(key=lambda d: (-d[s_by_raw], d["doc_id"]))
    else:
        final_list.sort(key=lambda d: (d[s_by_raw], d["doc_id"]))

    total_matched = len(final_list)
    if lim_val < 0:
        sliced = final_list[off_val: off_val + 200]
    else:
        sliced = final_list[off_val: off_val + lim_val]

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
    """按文档 ID 列表按需从 SQLite 批量获取完整文档（严格执行租户、状态、隔离、密级与利益冲突墙五重校验）。"""
    if not isinstance(doc_ids, list) or not doc_ids:
        raise ValueError("doc_ids must be a non-empty list")
    if len(doc_ids) > MAX_BATCH_GET_DOCS:
        raise ValueError(f"doc_ids count exceeds maximum budget {MAX_BATCH_GET_DOCS}")

    cleaned_ids: list[str] = []
    for raw_id in doc_ids:
        cleaned_ids.append(require_clean_str(raw_id, "doc_id", max_len=128))

    norm_db = str(pathlib.Path(db_path).resolve())
    _, live_clearance = resolve_effective_permissions(
        norm_db,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
    )
    is_blocked = get_user_blocked_checker(norm_db, caller.tenant_id, caller.user_id)

    unique_ids = list(dict.fromkeys(cleaned_ids))
    placeholders = ",".join("?" for _ in unique_ids)
    params = (caller.tenant_id, *unique_ids)

    with borrow_connection(norm_db) as conn:
        rows = conn.execute(
            f"SELECT doc_id, tenant_id, category, regulation_code, clearance_level, "
            f"risk_weight, custom_tag, title, body, status, quarantined, updated_at "
            f"FROM compliance_docs "
            f"WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0 AND doc_id IN ({placeholders})",
            params,
        ).fetchall()

    by_id = {str(r["doc_id"]): r for r in rows}
    items = []
    for did in cleaned_ids:
        r = by_id.get(did)
        if r is None:
            continue
        if int(r["clearance_level"]) > live_clearance:
            continue
        if is_blocked(did):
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
        "requested": len(cleaned_ids),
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
    """紧急隔离或解封文档：O(deg) 反向引用局部更新被引用文档 citation_count，零整表重建。"""
    require_admin(caller)
    clean_doc_id = require_clean_str(doc_id, "doc_id", max_len=128)
    q_bool = require_strict_bool(quarantined, "quarantined")
    now_ts = int(caller.request_ts or int(time.time()))
    q_val = 1 if q_bool else 0

    norm_db = str(pathlib.Path(db_path).resolve())
    doc_lock = REGISTRY.get_tenant_doc_lock(norm_db, caller.tenant_id)
    db_wlock = REGISTRY.get_db_write_lock(norm_db)

    with doc_lock:
        with db_wlock:
            with borrow_connection(norm_db) as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE compliance_docs SET quarantined = ?, updated_at = ? "
                    "WHERE tenant_id = ? AND doc_id = ?",
                    (q_val, now_ts, caller.tenant_id, clean_doc_id),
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
                quarantined=q_val,
                updated_at=now_ts,
            )

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": clean_doc_id,
        "quarantined": bool(q_val),
        "updated_at": now_ts,
    }
