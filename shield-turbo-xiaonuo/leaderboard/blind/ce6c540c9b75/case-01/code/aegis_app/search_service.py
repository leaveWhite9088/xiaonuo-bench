# -*- coding: utf-8 -*-
"""企业合规文档多维检索、邻近度相关性打分、双轨法规簇折叠与密级管控编排服务。"""
from __future__ import annotations

from bisect import bisect_right
import time
from typing import Any

from .auth import CallerContext, _resolve_effective_unlocked, require_admin
from .config import DEDUP_JACCARD_THRESHOLD, DEFAULT_PAGE_LIMIT
from .db import db_conn, immediate_transaction
from .doc_indexer import (
    compute_phrase_proximity_from_postings,
    jaccard_ge_threshold,
    tokenize_text,
)
from .state import DocNode, GatewayState, state_from_caller
from .validators import MAX_BATCH_GET_IDS, MAX_ID_CHARS, MAX_QUERY_CHARS


def _get_doc_citation_count(
    db_path: str,
    tenant_id: str,
    doc_id: str,
    *,
    _state: GatewayState | None = None,
) -> int:
    """统计文档当前有效的唯一引用源数量（同租户 ACTIVE 且未隔离的内部引用源才计入）。"""
    st = _state if isinstance(_state, GatewayState) else state_from_caller(db_path, None)
    rt = st.runtime(tenant_id)
    rt.ensure_docs()
    with rt.rwlock.read():
        return int(rt.citation_count.get(doc_id, 0))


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
    """执行合规文档检索：融合委托有效密级、三级利益冲突墙、词距邻近度加成与历史双轨法规号折叠。"""
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError("query too long")
    if len(category) > 256 or len(tag_filter) > 256:
        raise ValueError("filter value too long")

    state = state_from_caller(db_path, caller)
    rt = state.runtime(caller.tenant_id)
    rt.ensure_core()
    rt.ensure_acl()
    rt.ensure_docs()
    query_terms = list(dict.fromkeys(tokenize_text(query)))

    with rt.rwlock.read():
        _roles, max_clearance = _resolve_effective_unlocked(rt, caller.user_id, caller.request_ts)
        docs = rt.docs
        inverted = rt.inverted
        citation_count = rt.citation_count
        acl_rules = rt.acl_rules

        def doc_allowed(node: DocNode) -> bool:
            if node.status != "ACTIVE" or node.quarantined != 0:
                return False
            if category and node.category != category:
                return False
            if tag_filter and node.custom_tag != tag_filter:
                return False
            if node.clearance_level > max_clearance:
                return False
            if node.doc_id in acl_rules and rt.is_doc_blocked(caller.user_id, node.doc_id):
                return False
            return True

        candidate_ids: list[str]
        if query_terms:
            seen_ids: set[str] = set()
            for term in query_terms:
                postings = inverted.get(term)
                if postings:
                    seen_ids.update(postings.keys())
            candidate_ids = list(seen_ids)
        else:
            candidate_ids = list(docs.keys())

        candidates: list[dict[str, Any]] = []
        for doc_id in candidate_ids:
            node = docs.get(doc_id)
            if node is None or not doc_allowed(node):
                continue
            if query_terms:
                posting_map: dict[str, tuple[int, int, Any]] = {}
                term_score = 0.0
                for term in query_terms:
                    postings = inverted.get(term)
                    post = postings.get(doc_id) if postings else None
                    if post is not None:
                        posting_map[term] = post
                        term_score += 3.5 * min(post[0], 5) + 1.0 * min(post[1], 12)
                if not posting_map:
                    continue
                prox_bonus = compute_phrase_proximity_from_postings(posting_map, query_terms)
            else:
                term_score = 0.0
                prox_bonus = 0.0

            cite_cnt = int(citation_count.get(doc_id, 0))
            risk_w = node.risk_weight
            total_score = round(term_score + prox_bonus + 0.25 * cite_cnt + 0.1 * risk_w, 4)
            candidates.append(
                {
                    "doc_id": node.doc_id,
                    "category": node.category,
                    "regulation_code": node.regulation_code,
                    "_canon_reg": node.canon_reg,
                    "clearance_level": node.clearance_level,
                    "risk_weight": risk_w,
                    "custom_tag": node.custom_tag,
                    "title": node.title,
                    "snippet": node.snippet,
                    "citation_count": cite_cnt,
                    "score": total_score,
                    "updated_at": node.updated_at,
                    "_tokens": node.uniq_tokens,
                }
            )

        # 稳定的候选簇代表初排：与原始候选顺序完全一致
        candidates.sort(key=lambda d: (-d["score"], -d["updated_at"], d["doc_id"]))

        if deduplicate:
            n_cand = len(candidates)
            consumed = [False] * n_cand
            reg_groups: dict[str, list[int]] = {}
            for idx, cand in enumerate(candidates):
                canon = cand["_canon_reg"]
                if canon:
                    reg_groups.setdefault(canon, []).append(idx)
            kept: list[dict[str, Any]] = []
            for i in range(n_cand):
                if consumed[i]:
                    continue
                rep = dict(candidates[i])
                cluster_size = 1
                group = reg_groups.get(rep["_canon_reg"])
                if group:
                    start_pos = bisect_right(group, i)
                    rep_tokens = rep["_tokens"]
                    for pos in range(start_pos, len(group)):
                        j = group[pos]
                        if consumed[j]:
                            continue
                        if jaccard_ge_threshold(
                            rep_tokens,
                            candidates[j]["_tokens"],
                            DEDUP_JACCARD_THRESHOLD,
                        ):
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

        reverse_flag = str(sort_dir).lower() != "asc"
        sort_field = sort_by if sort_by in ("score", "updated_at", "risk_weight") else "score"
        if reverse_flag:
            final_list.sort(key=lambda d: (-d[sort_field], d["doc_id"]))
        else:
            final_list.sort(key=lambda d: (d[sort_field], d["doc_id"]))

        total_matched = len(final_list)
        start = max(0, offset)
        if limit < 0:
            sliced = final_list[start:]
        else:
            sliced = final_list[start: start + max(0, limit)]
        items_out = [
            {k: v for k, v in doc.items() if not k.startswith("_")} for doc in sliced
        ]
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
    """按文档 ID 列表批量获取调用者有权访问的完整合规文档内容。"""
    if not isinstance(doc_ids, list) or not doc_ids:
        raise ValueError("doc_ids must be a non-empty list")
    if len(doc_ids) > MAX_BATCH_GET_IDS:
        raise ValueError("doc_ids list too large")
    for did in doc_ids:
        if not isinstance(did, str) or not did or len(did) > MAX_ID_CHARS:
            raise ValueError("Invalid doc_id in doc_ids")

    state = state_from_caller(db_path, caller)
    rt = state.runtime(caller.tenant_id)
    rt.ensure_core()
    rt.ensure_acl()

    unique_ids = list(dict.fromkeys(doc_ids))
    rows_by_id: dict[str, Any] = {}
    with rt.rwlock.read():
        _roles, max_clearance = _resolve_effective_unlocked(rt, caller.user_id, caller.request_ts)
        with db_conn(db_path) as conn:
            chunk_size = 400
            for i in range(0, len(unique_ids), chunk_size):
                chunk = unique_ids[i: i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    "SELECT doc_id, tenant_id, category, regulation_code, clearance_level, "
                    "risk_weight, custom_tag, title, body, status, quarantined, updated_at "
                    f"FROM compliance_docs WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0 "
                    f"AND clearance_level <= ? AND doc_id IN ({placeholders})",
                    (caller.tenant_id, max_clearance, *chunk),
                ).fetchall()
                for r in rows:
                    rows_by_id[r["doc_id"]] = r

            items = []
            for did in doc_ids:
                r = rows_by_id.get(did)
                if not r:
                    continue
                if did in rt.acl_rules and rt.is_doc_blocked(caller.user_id, did):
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
    now_ts = int(caller.request_ts or time.time())
    q_val = 1 if quarantined else 0
    state = state_from_caller(db_path, caller)
    rt = state.runtime(caller.tenant_id)
    with rt.rwlock.write():
        with db_conn(db_path) as conn:
            with immediate_transaction(conn):
                cur = conn.execute(
                    "UPDATE compliance_docs SET quarantined = ?, updated_at = ? "
                    "WHERE tenant_id = ? AND doc_id = ?",
                    (q_val, now_ts, caller.tenant_id, doc_id),
                )
                if cur.rowcount == 0:
                    raise LookupError(f"Document not found in tenant: {doc_id}")
        rt.cache_set_doc_state(
            doc_id,
            new_quarantined=q_val,
            updated_at=now_ts,
        )

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": doc_id,
        "quarantined": bool(q_val),
        "updated_at": now_ts,
    }
