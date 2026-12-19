# -*- coding: utf-8 -*-
"""企业合规文档多维检索（紧凑增量倒排 + 双向引用 + 词距早停 + 双轨聚类）与密级管控服务。"""
from __future__ import annotations

from collections import Counter
import time
from typing import Any, Callable

from .auth import (
    CallerContext,
    is_doc_blocked_by_acl,
    require_admin,
    resolve_effective_permissions,
)
from .config import DEDUP_JACCARD_THRESHOLD, DEFAULT_PAGE_LIMIT
from .db import open_connection
from .doc_indexer import (
    compute_phrase_proximity_bonus,
    compute_proximity_from_positions,
    extract_term_positions,
    jaccard_similarity_from_texts,
    tokenize_text,
)
from .doc_writer import load_doc_citations_summary
from .legacy_compat import canonicalize_regulation_code
from .validators import (
    MAX_BATCH_GET_IDS,
    MAX_SEARCH_LIMIT,
    MAX_SEARCH_OFFSET,
    MAX_SEARCH_QUERY_LEN,
    MAX_SEARCH_QUERY_TERMS,
    parse_strict_bool,
    parse_strict_str,
)

_ALLOWED_SORT_BY = frozenset({"score", "updated_at", "risk_weight"})
_ALLOWED_SORT_DIR = frozenset({"asc", "desc"})


def _validate_search_params(
    query: str,
    category: str,
    tag_filter: str,
    sort_by: str,
    sort_dir: str,
    limit: int,
    offset: int,
) -> tuple[str, str, str, str, str]:
    clean_q = parse_strict_str(query, "q", default="", allow_empty=True, strip=False, max_len=MAX_SEARCH_QUERY_LEN, allow_whitespace=True)
    clean_cat = parse_strict_str(category, "category", default="", allow_empty=True, max_len=64)
    clean_tag = parse_strict_str(tag_filter, "tag_filter", default="", allow_empty=True, max_len=64)
    clean_sort_by = parse_strict_str(sort_by, "sort_by", default="score", max_len=32).lower()
    clean_sort_dir = parse_strict_str(sort_dir, "sort_dir", default="desc", max_len=8).lower()
    if clean_sort_by not in _ALLOWED_SORT_BY:
        raise ValueError(f"Unsupported sort_by field: {clean_sort_by}")
    if clean_sort_dir not in _ALLOWED_SORT_DIR:
        raise ValueError(f"Unsupported sort_dir: {clean_sort_dir}")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < -1 or limit > MAX_SEARCH_LIMIT:
        raise ValueError("Invalid limit parameter")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 or offset > MAX_SEARCH_OFFSET:
        raise ValueError("Invalid offset parameter")
    return clean_q, clean_cat, clean_tag, clean_sort_by, clean_sort_dir


def _search_with_runtime(
    runtime: Any,
    caller: CallerContext,
    *,
    clean_q: str,
    clean_cat: str,
    clean_tag: str,
    deduplicate: bool,
    clean_sort_by: str,
    clean_sort_dir: str,
    limit: int,
    offset: int,
) -> dict[str, Any]:
    _, live_clearance = resolve_effective_permissions(
        runtime.db_path,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
        runtime=runtime,
    )
    if live_clearance <= 0:
        return {"tenant_id": caller.tenant_id, "total_matched": 0, "returned_count": 0, "items": []}

    perm_state = runtime.get_perm_state(caller.tenant_id)
    org_id = perm_state.active_users_org.get(caller.user_id)
    if org_id is None:
        return {"tenant_id": caller.tenant_id, "total_matched": 0, "returned_count": 0, "items": []}
    org_lineage = perm_state.get_org_lineage(org_id)
    acl_state = runtime.get_acl_state(caller.tenant_id)
    idx = runtime.get_doc_index(caller.tenant_id)

    query_terms = list(dict.fromkeys(tokenize_text(clean_q)))
    if len(query_terms) > MAX_SEARCH_QUERY_TERMS:
        raise ValueError("Too many query terms")
    has_query = bool(query_terms)
    multi_term = len(query_terms) >= 2

    # 在 Rank 4 叶子锁内快速完成倒排召回、ACL/密级过滤与紧凑快照抓取（无任何 I/O）
    staged: list[dict[str, Any]] = []
    adj_term_checks: list[tuple[dict[str, Any], int, int, list[str]]] = []

    with runtime._doc_lock:
        filter_nums: set[int] | None = None
        if clean_cat and clean_tag:
            cs = idx.by_category.get(clean_cat)
            ts = idx.by_tag.get(clean_tag)
            if not cs or not ts:
                return {"tenant_id": caller.tenant_id, "total_matched": 0, "returned_count": 0, "items": []}
            if len(cs) <= len(ts):
                filter_nums = cs & ts
            else:
                filter_nums = ts & cs
            if not filter_nums:
                return {"tenant_id": caller.tenant_id, "total_matched": 0, "returned_count": 0, "items": []}
        elif clean_cat:
            cs = idx.by_category.get(clean_cat)
            if not cs:
                return {"tenant_id": caller.tenant_id, "total_matched": 0, "returned_count": 0, "items": []}
            filter_nums = cs
        elif clean_tag:
            ts = idx.by_tag.get(clean_tag)
            if not ts:
                return {"tenant_id": caller.tenant_id, "total_matched": 0, "returned_count": 0, "items": []}
            filter_nums = ts

        if has_query:
            vocab = idx.vocab
            postings = idx.postings
            score_by_doc: dict[int, float] = {}
            body_hit_mask: dict[int, int] = {}
            for m, term in enumerate(query_terms):
                tid = vocab.get(term)
                if tid is None:
                    continue
                posting = postings.get(tid)
                if not posting:
                    continue
                bit = 1 << m
                for doc_num, packed in posting.items():
                    if filter_nums is not None and doc_num not in filter_nums:
                        continue
                    t_tf = packed >> 4
                    b_tf = packed & 0xF
                    score_by_doc[doc_num] = score_by_doc.get(doc_num, 0.0) + 3.5 * t_tf + b_tf
                    if multi_term and b_tf:
                        body_hit_mask[doc_num] = body_hit_mask.get(doc_num, 0) | bit
            doc_nums_iter = score_by_doc.keys()
        else:
            score_by_doc = {}
            body_hit_mask = {}
            doc_nums_iter = filter_nums if filter_nums is not None else idx.by_num.keys()

        by_num = idx.by_num
        for doc_num in doc_nums_iter:
            meta = by_num.get(doc_num)
            if meta is None or meta.clearance_level > live_clearance:
                continue
            if acl_state.is_blocked(caller.user_id, org_lineage, meta.doc_id):
                continue
            term_score = score_by_doc[doc_num] if has_query else 0.0
            entry = {
                "doc_id": meta.doc_id,
                "category": meta.category,
                "regulation_code": meta.regulation_code,
                "_canon_reg": meta.canon_reg,
                "_term_ids": meta.term_ids,
                "clearance_level": meta.clearance_level,
                "risk_weight": meta.risk_weight,
                "custom_tag": meta.custom_tag,
                "title": meta.title,
                "snippet": meta.snippet,
                "citation_count": meta.valid_cite_count,
                "_base_score": term_score + 0.25 * meta.valid_cite_count + 0.1 * meta.risk_weight,
                "score": 0.0,
                "updated_at": meta.updated_at,
            }
            staged.append(entry)
            if multi_term:
                mask = body_hit_mask.get(doc_num, 0)
                if mask & (mask >> 1):
                    # 仅提取实际参与相邻命中的词项，最大化减少词位查询与缓存占用
                    needed_set: set[str] = set()
                    for m in range(len(query_terms) - 1):
                        if ((mask >> m) & 3) == 3:
                            needed_set.add(query_terms[m])
                            needed_set.add(query_terms[m + 1])
                    if needed_set:
                        adj_term_checks.append((entry, meta.doc_num, meta.ver, list(needed_set)))

        # 仍在同一把 Rank 4 锁内一次性批量查询词位 LRU，避免逐篇加解锁
        need_db: dict[str, tuple[dict[str, Any], int, int, dict[str, tuple[int, ...]], set[str]]] = {}
        if adj_term_checks:
            lru = runtime._pos_lru
            tid_key = caller.tenant_id
            for entry, dnum, dver, needed_terms in adj_term_checks:
                hits: dict[str, tuple[int, ...]] = {}
                misses: list[str] = []
                for t in needed_terms:
                    key = (tid_key, dnum, dver, t)
                    val = lru.get(key)
                    if val is not None:
                        lru.move_to_end(key)
                        hits[t] = val
                    else:
                        misses.append(t)
                if not misses:
                    prox = compute_proximity_from_positions(hits, query_terms)
                    entry["score"] = round(entry["_base_score"] + prox, 4)
                else:
                    need_db[entry["doc_id"]] = (entry, dnum, dver, hits, set(misses))

    # 对存在未命中词位 LRU 的候选文档合并为单次批量 PK/IN 查询
    if need_db:
        doc_ids_batch = list(need_db.keys())
        bodies_by_id: dict[str, str] = {}
        with runtime.read_conn() as conn:
            for start_i in range(0, len(doc_ids_batch), 400):
                chunk = doc_ids_batch[start_i : start_i + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT doc_id, body FROM compliance_docs WHERE tenant_id = ? AND doc_id IN ({placeholders})",
                    (caller.tenant_id, *chunk),
                ).fetchall()
                for r in rows:
                    bodies_by_id[r["doc_id"]] = r["body"]

        for did, (entry, dnum, dver, hits, miss_set) in need_db.items():
            body_text = bodies_by_id.get(did)
            if body_text:
                fresh_pos = extract_term_positions(body_text, miss_set)
                cache_payload = {t: fresh_pos.get(t, ()) for t in miss_set}
                runtime.put_cached_positions(caller.tenant_id, dnum, dver, cache_payload)
                hits.update(cache_payload)
            prox = compute_proximity_from_positions(hits, query_terms)
            entry["score"] = round(entry["_base_score"] + prox, 4)

    for entry in staged:
        if entry["score"] == 0.0 and entry["_base_score"] != 0.0:
            entry["score"] = round(entry["_base_score"], 4)

    staged.sort(key=lambda d: (-d["score"], -d["updated_at"], d["doc_id"]))

    if deduplicate:
        kept_by_reg: dict[str, list[dict[str, Any]]] = {}
        final_list: list[dict[str, Any]] = []
        for cand in staged:
            canon_reg = cand["_canon_reg"]
            if canon_reg:
                group = kept_by_reg.get(canon_reg)
                if group is not None:
                    merged = False
                    c_ids = cand["_term_ids"]
                    c_len = len(c_ids)
                    c_set: set[int] | None = None
                    c_bs: int | None = None
                    c_max = c_ids[-1] if c_len else 0
                    for rep in group:
                        r_ids = rep["_term_ids"]
                        r_len = len(r_ids)
                        if c_len == 0 and r_len == 0:
                            rep["cluster_size"] += 1
                            merged = True
                            break
                        if c_len == 0 or r_len == 0:
                            continue
                        min_l = r_len if r_len <= c_len else c_len
                        max_l = c_len if r_len <= c_len else r_len
                        if (min_l / max_l) < DEDUP_JACCARD_THRESHOLD:
                            continue
                        r_max = r_ids[-1]
                        if c_max <= 4096 and r_max <= 4096:
                            if c_bs is None:
                                bs = 0
                                for tid_v in c_ids:
                                    bs |= 1 << tid_v
                                c_bs = bs
                            r_bs = rep.get("_term_bs")
                            if r_bs is None:
                                bs = 0
                                for tid_v in r_ids:
                                    bs |= 1 << tid_v
                                r_bs = bs
                                rep["_term_bs"] = r_bs
                            inter = (r_bs & c_bs).bit_count()
                        else:
                            if c_set is None:
                                c_set = set(c_ids)
                            r_set = rep.get("_term_set")
                            if r_set is None:
                                r_set = set(r_ids)
                                rep["_term_set"] = r_set
                            inter = len(r_set & c_set) if r_len <= c_len else len(c_set & r_set)
                        if (inter / (r_len + c_len - inter)) >= DEDUP_JACCARD_THRESHOLD:
                            rep["cluster_size"] += 1
                            merged = True
                            break
                    if merged:
                        continue
                    cand["cluster_size"] = 1
                    if c_bs is not None:
                        cand["_term_bs"] = c_bs
                    if c_set is not None:
                        cand["_term_set"] = c_set
                    group.append(cand)
                    final_list.append(cand)
                else:
                    cand["cluster_size"] = 1
                    kept_by_reg[canon_reg] = [cand]
                    final_list.append(cand)
            else:
                cand["cluster_size"] = 1
                final_list.append(cand)
    else:
        for cand in staged:
            cand["cluster_size"] = 1
        final_list = staged

    reverse_flag = clean_sort_dir != "asc"
    if reverse_flag:
        final_list.sort(key=lambda d: (-d[clean_sort_by], d["doc_id"]))
    else:
        final_list.sort(key=lambda d: (d[clean_sort_by], d["doc_id"]))

    total_matched = len(final_list)
    if limit < 0:
        sliced = final_list[offset:]
    else:
        sliced = final_list[offset : offset + limit]

    items_out = [
        {k: v for k, v in doc.items() if not k.startswith("_")}
        for doc in sliced
    ]
    return {
        "tenant_id": caller.tenant_id,
        "total_matched": total_matched,
        "returned_count": len(items_out),
        "items": items_out,
    }


def _get_doc_citation_count_db(conn: Any, tenant_id: str, doc_id: str) -> int:
    ext_cnt, int_refs = load_doc_citations_summary(conn, tenant_id, doc_id)
    if not int_refs:
        return ext_cnt
    int_list = list(int_refs)
    valid_int = 0
    for i in range(0, len(int_list), 400):
        chunk = int_list[i : i + 400]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM compliance_docs "
            f"WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0 AND doc_id IN ({placeholders})",
            (tenant_id, *chunk),
        ).fetchone()
        valid_int += int(rows["cnt"]) if rows else 0
    return ext_cnt + valid_int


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
    runtime: Any | None = None,
) -> dict[str, Any]:
    """执行合规文档检索：融合委托有效密级、三级利益冲突墙、词距邻近度与双轨法规簇折叠。"""
    clean_q, clean_cat, clean_tag, clean_sort_by, clean_sort_dir = _validate_search_params(
        query, category, tag_filter, sort_by, sort_dir, limit, offset
    )
    if runtime is not None:
        return _search_with_runtime(
            runtime,
            caller,
            clean_q=clean_q,
            clean_cat=clean_cat,
            clean_tag=clean_tag,
            deduplicate=bool(deduplicate),
            clean_sort_by=clean_sort_by,
            clean_sort_dir=clean_sort_dir,
            limit=limit,
            offset=offset,
        )

    # 无运行时挂载时的安全参数化回退实现
    _, live_clearance = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
    )
    if live_clearance <= 0:
        return {"tenant_id": caller.tenant_id, "total_matched": 0, "returned_count": 0, "items": []}

    where_clauses = ["tenant_id = ?", "status = 'ACTIVE'", "quarantined = 0", "clearance_level <= ?"]
    params: list[Any] = [caller.tenant_id, live_clearance]
    if clean_cat:
        where_clauses.append("category = ?")
        params.append(clean_cat)
    if clean_tag:
        where_clauses.append("custom_tag = ?")
        params.append(clean_tag)

    sql_sort_col = "updated_at" if clean_sort_by == "score" else clean_sort_by
    sql_sort_dir = "ASC" if clean_sort_dir == "asc" else "DESC"
    sql = (
        "SELECT doc_id, category, regulation_code, clearance_level, risk_weight, custom_tag, title, body, updated_at "
        f"FROM compliance_docs WHERE {' AND '.join(where_clauses)} ORDER BY {sql_sort_col} {sql_sort_dir}"
    )

    conn = open_connection(db_path, read_only=True)
    try:
        raw_rows = conn.execute(sql, tuple(params)).fetchall()
        query_terms = list(dict.fromkeys(tokenize_text(clean_q)))
        if len(query_terms) > MAX_SEARCH_QUERY_TERMS:
            raise ValueError("Too many query terms")

        candidates: list[dict[str, Any]] = []
        for row in raw_rows:
            if is_doc_blocked_by_acl(db_path, caller.tenant_id, caller.user_id, row["doc_id"]):
                continue
            title_tokens = tokenize_text(row["title"])
            body_tokens = tokenize_text(row["body"])
            title_tf = Counter(title_tokens)
            body_tf = Counter(body_tokens)
            if query_terms:
                if not any((t in title_tf or t in body_tf) for t in query_terms):
                    continue
                term_score = sum(
                    3.5 * min(title_tf.get(t, 0), 5) + 1.0 * min(body_tf.get(t, 0), 12)
                    for t in query_terms
                )
                prox_bonus = compute_phrase_proximity_bonus(body_tokens, query_terms)
            else:
                term_score = 0.0
                prox_bonus = 0.0
            cite_cnt = _get_doc_citation_count_db(conn, caller.tenant_id, row["doc_id"])
            risk_w = int(row["risk_weight"])
            candidates.append(
                {
                    "doc_id": row["doc_id"],
                    "category": row["category"],
                    "regulation_code": row["regulation_code"],
                    "_canon_reg": canonicalize_regulation_code(row["regulation_code"]),
                    "clearance_level": int(row["clearance_level"]),
                    "risk_weight": risk_w,
                    "custom_tag": row["custom_tag"],
                    "title": row["title"],
                    "snippet": row["body"][:140],
                    "citation_count": cite_cnt,
                    "score": round(term_score + prox_bonus + 0.25 * cite_cnt + 0.1 * risk_w, 4),
                    "updated_at": int(row["updated_at"]),
                    "_raw_body": row["body"],
                }
            )
    finally:
        conn.close()

    candidates.sort(key=lambda d: (-d["score"], -d["updated_at"], d["doc_id"]))
    if deduplicate:
        kept_by_reg: dict[str, list[dict[str, Any]]] = {}
        final_list: list[dict[str, Any]] = []
        for cand in candidates:
            canon_reg = cand["_canon_reg"]
            if canon_reg:
                grp = kept_by_reg.get(canon_reg)
                if grp is not None:
                    merged = False
                    for rep in grp:
                        sim = jaccard_similarity_from_texts(rep["title"], rep["_raw_body"], cand["title"], cand["_raw_body"])
                        if sim >= DEDUP_JACCARD_THRESHOLD:
                            rep["cluster_size"] += 1
                            merged = True
                            break
                    if merged:
                        continue
                    cand["cluster_size"] = 1
                    grp.append(cand)
                    final_list.append(cand)
                else:
                    cand["cluster_size"] = 1
                    kept_by_reg[canon_reg] = [cand]
                    final_list.append(cand)
            else:
                cand["cluster_size"] = 1
                final_list.append(cand)
    else:
        for cand in candidates:
            cand["cluster_size"] = 1
        final_list = candidates

    reverse_flag = clean_sort_dir != "asc"
    if reverse_flag:
        final_list.sort(key=lambda d: (-d[clean_sort_by], d["doc_id"]))
    else:
        final_list.sort(key=lambda d: (d[clean_sort_by], d["doc_id"]))

    total_matched = len(final_list)
    sliced = final_list[offset:] if limit < 0 else final_list[offset : offset + limit]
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
    *,
    runtime: Any | None = None,
) -> dict[str, Any]:
    """按文档 ID 列表批量获取调用者有权访问的完整合规文档（强制租户、隔离、密级与隔离墙校验）。"""
    if not isinstance(doc_ids, list) or not doc_ids:
        raise ValueError("doc_ids must be a non-empty list")
    if len(doc_ids) > MAX_BATCH_GET_IDS:
        raise ValueError("doc_ids exceeds maximum batch size")
    clean_ids = [parse_strict_str(did, "doc_id", max_len=128) for did in doc_ids]
    uniq_ids = list(dict.fromkeys(clean_ids))

    _, live_clearance = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
        runtime=runtime,
    )
    if live_clearance <= 0:
        return {"requested": len(clean_ids), "found": 0, "items": []}

    placeholders = ",".join("?" for _ in uniq_ids)
    sql = (
        "SELECT doc_id, tenant_id, category, regulation_code, clearance_level, "
        "risk_weight, custom_tag, title, body, updated_at "
        "FROM compliance_docs "
        f"WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0 "
        f"AND clearance_level <= ? AND doc_id IN ({placeholders})"
    )
    params = (caller.tenant_id, live_clearance, *uniq_ids)

    if runtime is not None:
        with runtime.read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        perm_state = runtime.get_perm_state(caller.tenant_id)
        org_id = perm_state.active_users_org.get(caller.user_id)
        if org_id is None:
            return {"requested": len(clean_ids), "found": 0, "items": []}
        org_lineage = perm_state.get_org_lineage(org_id)
        acl_state = runtime.get_acl_state(caller.tenant_id)
        by_id = {
            r["doc_id"]: r
            for r in rows
            if not acl_state.is_blocked(caller.user_id, org_lineage, r["doc_id"])
        }
    else:
        conn = open_connection(db_path, read_only=True)
        try:
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        by_id = {
            r["doc_id"]: r
            for r in rows
            if not is_doc_blocked_by_acl(db_path, caller.tenant_id, caller.user_id, r["doc_id"])
        }

    items = []
    for did in clean_ids:
        r = by_id.get(did)
        if not r:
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
    runtime: Any | None = None,
) -> dict[str, Any]:
    require_admin(caller)
    clean_doc_id = parse_strict_str(doc_id, "doc_id", max_len=128)
    clean_q = parse_strict_bool(quarantined, "quarantined")
    now_ts = int(caller.request_ts or int(time.time()))
    q_val = 1 if clean_q else 0

    now_visible = False
    doc_row: dict[str, Any] | None = None
    ext_cnt: int | None = None
    int_refs: frozenset[str] | None = None

    def _apply(conn: Any) -> None:
        nonlocal now_visible, doc_row, ext_cnt, int_refs
        row = conn.execute(
            "SELECT doc_id, category, regulation_code, clearance_level, risk_weight, "
            "custom_tag, title, body, status, quarantined "
            "FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
            (caller.tenant_id, clean_doc_id),
        ).fetchone()
        if not row:
            raise LookupError("Document not found in tenant")
        conn.execute(
            "UPDATE compliance_docs SET quarantined = ?, updated_at = ? "
            "WHERE tenant_id = ? AND doc_id = ?",
            (q_val, now_ts, caller.tenant_id, clean_doc_id),
        )
        now_visible = row["status"] == "ACTIVE" and q_val == 0
        if now_visible:
            doc_row = dict(row)
            doc_row["updated_at"] = now_ts
            ext_cnt, int_refs = load_doc_citations_summary(conn, caller.tenant_id, clean_doc_id)

    if runtime is not None:
        callbacks: list[Callable[[], None]] = [
            lambda: runtime.on_doc_visibility_changed(
                caller.tenant_id,
                clean_doc_id,
                now_visible=now_visible,
                doc_row=doc_row,
                ext_cite_count=ext_cnt,
                internal_refs=int_refs,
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
        "quarantined": clean_q,
        "updated_at": now_ts,
    }
