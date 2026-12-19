# -*- coding: utf-8 -*-
"""企业合规文档多维检索、邻近度相关性打分、双轨法规簇折叠与密级管控编排服务。"""
from __future__ import annotations

import sqlite3
import time
from typing import Any

from .acl_wall import get_acl_snapshot
from .auth import CallerContext, require_admin
from .config import DEDUP_JACCARD_THRESHOLD, DEFAULT_PAGE_LIMIT, PROXIMITY_MAX_SPAN
from .db import GatewayRuntime, open_connection
from .delegation import get_auth_snapshot
from .doc_indexer import (
    get_tenant_doc_index,
    jaccard_pair_meets_threshold,
    scan_pair_min_distances,
    tokenize_text,
)
from .middleware import require_strict_bool, require_strict_int, require_strict_str

MAX_QUERY_LEN = 1024
MAX_QUERY_TERMS = 64
MAX_BATCH_GET_IDS = 200
_ALLOWED_SORT_FIELDS = frozenset({"score", "updated_at", "risk_weight"})


def _get_doc_citation_count(
    db_path: str,
    tenant_id: str,
    doc_id: str,
    *,
    runtime: GatewayRuntime | None = None,
) -> int:
    """统计文档当前有效的唯一引用源数量（参数化且严格限定同租户 ACTIVE 且未隔离源文档）。"""
    if runtime is not None:
        idx = get_tenant_doc_index(db_path, tenant_id, runtime=runtime)
        doc_lock = runtime.tenant_doc_lock(tenant_id)
        with doc_lock:
            d_idx = idx.doc_id_to_idx.get(doc_id)
            return idx.docs[d_idx].citation_count if d_idx is not None else 0

    conn = open_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT cited_by_ref FROM doc_citations WHERE tenant_id = ? AND doc_id = ?",
            (tenant_id, doc_id),
        ).fetchall()
        internal_refs: list[str] = []
        valid_cnt = 0
        for r in rows:
            ref = str(r["cited_by_ref"] or "").strip()
            if not ref or ref == doc_id:
                continue
            if ref.startswith("doc_"):
                internal_refs.append(ref)
            else:
                valid_cnt += 1

        if internal_refs:
            placeholders = ",".join("?" for _ in internal_refs)
            ref_rows = conn.execute(
                f"SELECT doc_id FROM compliance_docs "
                f"WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0 "
                f"AND doc_id IN ({placeholders})",
                (tenant_id, *internal_refs),
            ).fetchall()
            valid_cnt += len(ref_rows)
        return valid_cnt
    finally:
        conn.close()


def _fetch_bodies_batched(
    db_path: str,
    tenant_id: str,
    doc_ids: list[str],
    *,
    runtime: GatewayRuntime | None = None,
) -> dict[str, str]:
    result: dict[str, str] = {}
    if not doc_ids:
        return result

    def _run(conn: sqlite3.Connection) -> None:
        chunk_size = 400
        for start in range(0, len(doc_ids), chunk_size):
            chunk = doc_ids[start : start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT doc_id, body FROM compliance_docs "
                f"WHERE tenant_id = ? AND doc_id IN ({placeholders})",
                (tenant_id, *chunk),
            ).fetchall()
            for r in rows:
                result[str(r["doc_id"])] = str(r["body"])

    if runtime is not None:
        with runtime.read_conn() as conn:
            _run(conn)
    else:
        conn = open_connection(db_path)
        try:
            _run(conn)
        finally:
            conn.close()
    return result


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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """执行合规文档检索：融合实时 1~2 跳委托密级、三级隔离墙、紧凑倒排、词距缓存与双轨近似去重。"""
    clean_query = require_strict_str(query, "query", allow_empty=True, max_len=MAX_QUERY_LEN, strip=False)
    clean_cat = require_strict_str(category, "category", allow_empty=True, max_len=64)
    clean_tag = require_strict_str(tag_filter, "tag_filter", allow_empty=True, max_len=128)
    clean_sort_by = require_strict_str(sort_by or "score", "sort_by", max_len=32).lower()
    clean_sort_dir = require_strict_str(sort_dir or "desc", "sort_dir", max_len=8).lower()
    clean_limit = require_strict_int(limit, "limit", min_val=-1, max_val=10000)
    clean_offset = require_strict_int(offset, "offset", min_val=0)

    if clean_sort_by not in _ALLOWED_SORT_FIELDS:
        raise ValueError(f"Unsupported sort_by field: {clean_sort_by}")
    if clean_sort_dir not in ("asc", "desc"):
        raise ValueError(f"Unsupported sort_dir value: {clean_sort_dir}")

    query_terms = list(dict.fromkeys(tokenize_text(clean_query)))
    if len(query_terms) > MAX_QUERY_TERMS:
        raise ValueError(f"Query exceeds maximum term limit ({MAX_QUERY_TERMS})")

    # 一次性读取解耦后的权限与隔离墙快照，消除循环内 N+1 查库
    auth_snap = get_auth_snapshot(db_path, caller.tenant_id, runtime=runtime)
    if auth_snap is None:
        return {"tenant_id": caller.tenant_id, "total_matched": 0, "returned_count": 0, "items": []}
    u_info = auth_snap.users.get(caller.user_id)
    if u_info is None or u_info[0] != 1:
        return {"tenant_id": caller.tenant_id, "total_matched": 0, "returned_count": 0, "items": []}
    _, live_clearance = auth_snap.resolve_effective_permissions(caller.user_id, caller.request_ts)
    org_lineage = auth_snap.get_org_lineage(u_info[1])
    acl_snap = get_acl_snapshot(db_path, caller.tenant_id, runtime=runtime)
    acl_by_doc = acl_snap.by_doc

    adj_pairs: list[tuple[str, str]] = [
        (query_terms[i], query_terms[i + 1])
        for i in range(len(query_terms) - 1)
        if query_terms[i] != query_terms[i + 1]
    ]

    idx = get_tenant_doc_index(db_path, caller.tenant_id, runtime=runtime)
    doc_lock = runtime.tenant_doc_lock(caller.tenant_id) if runtime is not None else None

    def _collect_candidates() -> tuple[list[dict[str, Any]], dict[str, tuple[int, int, list[tuple[int, str, str, int, int]]]]]:
        # 第一步：在倒排索引上圈定候选集合（按 category / tag / query terms 交并集剪枝）
        base_set: set[int] | None = None
        if clean_cat:
            cat_set = idx.by_category.get(clean_cat)
            if not cat_set:
                return [], {}
            base_set = cat_set
        if clean_tag:
            tag_set = idx.by_tag.get(clean_tag)
            if not tag_set:
                return [], {}
            base_set = tag_set if base_set is None else (base_set & tag_set)

        term_scores: dict[int, float] | None = None
        q_tids: list[int] = []
        body_posting_list: list[dict[int, int] | None] = []
        if query_terms:
            term_scores = {}
            q_tids = []
            body_posting_list = []
            for t in query_terms:
                tid = idx.term_to_id.get(t)
                if tid is None:
                    q_tids.append(-1)
                    body_posting_list.append(None)
                    continue
                q_tids.append(tid)
                tp = idx.title_postings.get(tid)
                bp = idx.body_postings.get(tid)
                body_posting_list.append(bp)
                if tp:
                    for d_idx, t_tf in tp.items():
                        if base_set is not None and d_idx not in base_set:
                            continue
                        term_scores[d_idx] = term_scores.get(d_idx, 0.0) + 3.5 * t_tf
                if bp:
                    for d_idx, b_tf in bp.items():
                        if base_set is not None and d_idx not in base_set:
                            continue
                        term_scores[d_idx] = term_scores.get(d_idx, 0.0) + 1.0 * b_tf
            if not term_scores:
                return [], {}
            cand_idxs: Any = term_scores.keys()
        else:
            cand_idxs = base_set if base_set is not None else idx.active_doc_idxs

        # 预处理相邻词对的 (pair_idx, term_a, term_b, tid_a, tid_b, bp_a, bp_b)
        pair_defs: list[tuple[int, str, str, int, int, dict[int, int], dict[int, int]]] = []
        if adj_pairs and term_scores is not None:
            for p_i in range(len(query_terms) - 1):
                ta = query_terms[p_i]
                tb = query_terms[p_i + 1]
                if ta == tb:
                    continue
                tid_a = q_tids[p_i]
                tid_b = q_tids[p_i + 1]
                bp_a = body_posting_list[p_i]
                bp_b = body_posting_list[p_i + 1]
                if tid_a >= 0 and tid_b >= 0 and bp_a and bp_b:
                    pair_defs.append((p_i, ta, tb, tid_a, tid_b, bp_a, bp_b))

        raw_cands: list[dict[str, Any]] = []
        missing_by_doc: dict[str, tuple[int, int, list[tuple[int, str, str, int, int]]]] = {}

        for d_idx in cand_idxs:
            entry = idx.docs.get(d_idx)
            if entry is None or not entry.is_valid_citation_source:
                continue
            if entry.clearance_level > live_clearance:
                continue
            acl_entry = acl_by_doc.get(entry.doc_id)
            if acl_entry is not None and acl_entry.is_blocked(caller.user_id, org_lineage):
                continue

            t_score = term_scores[d_idx] if term_scores is not None else 0.0
            prox_bonus = 0.0
            if pair_defs:
                miss_list: list[tuple[int, str, str, int, int]] | None = None
                for p_i, ta, tb, tid_a, tid_b, bp_a, bp_b in pair_defs:
                    if d_idx in bp_a and d_idx in bp_b:
                        cached_d = idx.get_prox_dist(d_idx, entry.rev, tid_a, tid_b)
                        if cached_d is not None:
                            if 1 <= cached_d <= PROXIMITY_MAX_SPAN:
                                prox_bonus += 2.4 / float(cached_d)
                        else:
                            if miss_list is None:
                                miss_list = []
                            miss_list.append((len(raw_cands), ta, tb, tid_a, tid_b))
                if miss_list:
                    missing_by_doc[entry.doc_id] = (d_idx, entry.rev, miss_list)

            cite_cnt = entry.citation_count
            risk_w = entry.risk_weight
            raw_cands.append(
                {
                    "doc_id": entry.doc_id,
                    "category": entry.category,
                    "regulation_code": entry.regulation_code,
                    "_canon_reg": entry.canon_reg,
                    "_uniq_tids": entry.unique_term_ids,
                    "_uniq_len": entry.unique_term_len,
                    "_term_mask": entry.term_mask,
                    "_base_score": t_score + prox_bonus + 0.25 * cite_cnt + 0.1 * risk_w,
                    "clearance_level": entry.clearance_level,
                    "risk_weight": risk_w,
                    "custom_tag": entry.custom_tag,
                    "title": entry.title,
                    "snippet": entry.snippet,
                    "citation_count": cite_cnt,
                    "score": round(t_score + prox_bonus + 0.25 * cite_cnt + 0.1 * risk_w, 4),
                    "updated_at": entry.updated_at,
                }
            )
        return raw_cands, missing_by_doc

    if doc_lock is not None:
        with doc_lock:
            candidates, missing_by_doc = _collect_candidates()
    else:
        candidates, missing_by_doc = _collect_candidates()

    # 若存在词距缓存未命中，释放锁后单批查询正文并用 O(N) 流式扫描计算精确最小跨度
    if missing_by_doc:
        bodies = _fetch_bodies_batched(db_path, caller.tenant_id, list(missing_by_doc.keys()), runtime=runtime)
        cache_updates: list[tuple[int, int, int, int, int]] = []
        for did, (d_idx, rev, miss_list) in missing_by_doc.items():
            body_text = bodies.get(did, "")
            pairs_req = [(ta, tb) for _, ta, tb, _, _ in miss_list]
            dists = scan_pair_min_distances(body_text, pairs_req)
            for (cand_pos, _, _, tid_a, tid_b), min_d in zip(miss_list, dists):
                if 1 <= min_d <= PROXIMITY_MAX_SPAN:
                    candidates[cand_pos]["_base_score"] += 2.4 / float(min_d)
                cache_updates.append((d_idx, rev, tid_a, tid_b, min_d))
            # 重新按精确合计分值四舍五入
            for cand_pos in {m[0] for m in miss_list}:
                candidates[cand_pos]["score"] = round(candidates[cand_pos]["_base_score"], 4)

        if doc_lock is not None and cache_updates:
            with doc_lock:
                for d_idx, rev, tid_a, tid_b, min_d in cache_updates:
                    idx.put_prox_dist(d_idx, rev, tid_a, tid_b, min_d)

    candidates.sort(key=lambda d: (-d["score"], -d["updated_at"], d["doc_id"]))

    if deduplicate:
        # 仅按归一化法规编号分桶执行集合大小比值剪枝 + 双指针早停 Jaccard 聚簇（与原贪心语义 100% 等价）
        by_reg: dict[str, list[int]] = {}
        for pos, cand in enumerate(candidates):
            reg = cand["_canon_reg"]
            if reg:
                by_reg.setdefault(reg, []).append(pos)

        kept: list[dict[str, Any]] = []
        consumed = [False] * len(candidates)
        for i in range(len(candidates)):
            if consumed[i]:
                continue
            rep = candidates[i]
            cluster_size = 1
            reg = rep["_canon_reg"]
            if reg:
                rep_ua = rep["_uniq_tids"]
                rep_la = rep["_uniq_len"]
                rep_ma = rep["_term_mask"]
                peers = by_reg.get(reg)
                if peers and len(peers) > 1:
                    for j in peers:
                        if j <= i or consumed[j]:
                            continue
                        cand_j = candidates[j]
                        if jaccard_pair_meets_threshold(
                            rep_ua,
                            rep_la,
                            rep_ma,
                            cand_j["_uniq_tids"],
                            cand_j["_uniq_len"],
                            cand_j["_term_mask"],
                            DEDUP_JACCARD_THRESHOLD,
                        ):
                            consumed[j] = True
                            cluster_size += 1
            rep["cluster_size"] = cluster_size
            kept.append(rep)
        final_list = kept
    else:
        for item in candidates:
            item["cluster_size"] = 1
        final_list = candidates

    reverse_flag = clean_sort_dir != "asc"
    if reverse_flag:
        final_list.sort(key=lambda d: (-d[clean_sort_by], d["doc_id"]))
    else:
        final_list.sort(key=lambda d: (d[clean_sort_by], d["doc_id"]))

    total_matched = len(final_list)
    if clean_limit < 0:
        sliced = final_list[clean_offset:]
    else:
        sliced = final_list[clean_offset : clean_offset + clean_limit]

    items_out = [
        {
            "doc_id": d["doc_id"],
            "category": d["category"],
            "regulation_code": d["regulation_code"],
            "clearance_level": d["clearance_level"],
            "risk_weight": d["risk_weight"],
            "custom_tag": d["custom_tag"],
            "title": d["title"],
            "snippet": d["snippet"],
            "citation_count": d["citation_count"],
            "score": d["score"],
            "updated_at": d["updated_at"],
            "cluster_size": d["cluster_size"],
        }
        for d in sliced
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
    *,
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    """按文档 ID 列表批量获取调用者有权访问的完整文档（强制租户、状态、隔离、密级与隔离墙全量校验）。"""
    if not isinstance(doc_ids, list) or not doc_ids:
        raise ValueError("doc_ids must be a non-empty list")
    if len(doc_ids) > MAX_BATCH_GET_IDS:
        raise ValueError(f"doc_ids exceeds maximum batch size ({MAX_BATCH_GET_IDS})")

    clean_ids = [require_strict_str(did, "doc_ids[]", max_len=128) for did in doc_ids]
    uniq_ids = list(dict.fromkeys(clean_ids))

    auth_snap = get_auth_snapshot(db_path, caller.tenant_id, runtime=runtime)
    if auth_snap is None:
        return {"requested": len(clean_ids), "found": 0, "items": []}
    u_info = auth_snap.users.get(caller.user_id)
    if u_info is None or u_info[0] != 1:
        return {"requested": len(clean_ids), "found": 0, "items": []}
    _, live_clearance = auth_snap.resolve_effective_permissions(caller.user_id, caller.request_ts)
    org_lineage = auth_snap.get_org_lineage(u_info[1])
    acl_snap = get_acl_snapshot(db_path, caller.tenant_id, runtime=runtime)

    placeholders = ",".join("?" for _ in uniq_ids)
    sql = (
        f"SELECT doc_id, tenant_id, category, regulation_code, clearance_level, "
        f"risk_weight, custom_tag, title, body, status, quarantined, updated_at "
        f"FROM compliance_docs "
        f"WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0 "
        f"AND clearance_level <= ? AND doc_id IN ({placeholders})"
    )
    params = (caller.tenant_id, live_clearance, *uniq_ids)

    if runtime is not None:
        with runtime.read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
    else:
        conn = open_connection(db_path)
        try:
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    by_id = {str(r["doc_id"]): r for r in rows}
    items = []
    for did in clean_ids:
        r = by_id.get(did)
        if r is None:
            continue
        if acl_snap.is_blocked(did, caller.user_id, org_lineage):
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
    runtime: GatewayRuntime | None = None,
) -> dict[str, Any]:
    require_admin(caller)
    clean_doc_id = require_strict_str(doc_id, "doc_id", max_len=128)
    q_bool = require_strict_bool(quarantined, "quarantined")
    now_ts = int(caller.request_ts or int(time.time()))
    q_val = 1 if q_bool else 0

    def _apply(conn: sqlite3.Connection) -> tuple[str | None, str | None]:
        cur = conn.execute(
            "UPDATE compliance_docs SET quarantined = ?, updated_at = ? "
            "WHERE tenant_id = ? AND doc_id = ?",
            (q_val, now_ts, caller.tenant_id, clean_doc_id),
        )
        if cur.rowcount == 0:
            raise LookupError(f"Document not found in tenant: {clean_doc_id}")
        if not q_bool:
            row = conn.execute(
                "SELECT status, title, body FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
                (caller.tenant_id, clean_doc_id),
            ).fetchone()
            if row and str(row["status"]) == "ACTIVE":
                return str(row["title"]), str(row["body"])
        return None, None

    if runtime is not None:
        with runtime.write_tx() as conn:
            title_val, body_val = _apply(conn)
            doc_lock = runtime.tenant_doc_lock(caller.tenant_id)
            with doc_lock:
                doc_idx_obj = runtime.doc_indices.get(caller.tenant_id)
                if doc_idx_obj is not None:
                    doc_idx_obj.apply_quarantine(
                        clean_doc_id,
                        q_bool,
                        now_ts,
                        title=title_val,
                        body=body_val,
                    )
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
        "quarantined": q_bool,
        "updated_at": now_ts,
    }
