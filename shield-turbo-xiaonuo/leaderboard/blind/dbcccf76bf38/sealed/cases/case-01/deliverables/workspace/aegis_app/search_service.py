# -*- coding: utf-8 -*-
"""企业合规文档多维增量检索、词距邻近度加分、双轨法规剪枝折叠与密级隔离管控服务。"""
from __future__ import annotations

import time
from typing import Any

from .acl_wall import get_acl_index
from .auth import CallerContext, require_admin
from .config import (
    DEDUP_JACCARD_THRESHOLD,
    DEFAULT_PAGE_LIMIT,
    MAX_BATCH_GET_IDS,
    MAX_QUERY_LENGTH,
    MAX_QUERY_TERMS,
    PROXIMITY_MAX_SPAN,
    ROLE_DEFAULT_CLEARANCE,
)
from .delegation import (
    get_auth_snapshot,
    resolve_active_delegated_roles_from_snapshot,
    resolve_base_and_explicit_roles_from_snapshot,
)
from .doc_indexer import (
    CompactPostingList,
    DocIndexEntry,
    compute_min_position_distance,
    get_doc_index,
    jaccard_meets_threshold,
    tokenize_text,
)
from .middleware import parse_strict_bool, parse_strict_int, parse_strict_str
from .state import EngineContext, get_engine

_ALLOWED_SORT_FIELDS = frozenset({"score", "updated_at", "risk_weight"})
_ALLOWED_SORT_DIRS = frozenset({"asc", "desc"})
_MAX_RESULT_SLICE = 5000


def _get_doc_citation_count(
    db_path: str,
    tenant_id: str,
    doc_id: str,
    *,
    engine: EngineContext | None = None,
) -> int:
    """统计文档当前有效的唯一引用源数量（内部 doc_ 引用严格限定本租户且 ACTIVE 未隔离，参数化防二阶注入）。"""
    eng = engine if engine is not None else get_engine(db_path)
    doc_idx, _ = get_doc_index(db_path, tenant_id, engine=eng)
    tenant = eng.get_tenant(tenant_id)
    with tenant.doc_rwlock.read_lock():
        return doc_idx.get_citation_count(doc_id)


def _resolve_live_caller_acl_context(
    db_path: str,
    caller: CallerContext,
    eng: EngineContext,
) -> tuple[int, tuple[str, ...], int]:
    """在 caller.request_ts 时刻单次解析实时密级（含 1~2 跳借调窗口）、组织谱系链与 auth_epoch。"""
    snap, tenant = get_auth_snapshot(db_path, caller.tenant_id, engine=eng)
    if snap is None or tenant is None:
        return 0, (), 0
    with tenant.auth_rwlock.read_lock():
        auth_ep = tenant.auth_epoch
        u_info = snap.users.get(caller.user_id)
        if not u_info or u_info[4] != 1:
            return 0, (), auth_ep
        base_roles = resolve_base_and_explicit_roles_from_snapshot(snap, caller.user_id)
        if not base_roles:
            return 0, (), auth_ep
        delegated = resolve_active_delegated_roles_from_snapshot(
            snap, caller.user_id, int(caller.request_ts)
        )
        all_roles = base_roles | delegated
        live_cl = max((ROLE_DEFAULT_CLEARANCE.get(r, 1) for r in all_roles), default=1)
        lineage = snap.org_lineage.get(u_info[1], (u_info[1],))
        return live_cl, lineage, auth_ep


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
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """执行合规文档检索：基于位压缩增量倒排索引、解耦 ACL 缓存、词距早停与比值剪枝去重。"""
    if not isinstance(query, str) or len(query) > MAX_QUERY_LENGTH:
        raise ValueError(f"Query length exceeds limit ({MAX_QUERY_LENGTH})")
    if not isinstance(category, str) or len(category) > 64:
        raise ValueError("Invalid category filter")
    if not isinstance(tag_filter, str) or len(tag_filter) > 128:
        raise ValueError("Invalid tag_filter")

    norm_sort_by = (sort_by or "score").strip().lower()
    norm_sort_dir = (sort_dir or "desc").strip().lower()
    if norm_sort_by not in _ALLOWED_SORT_FIELDS:
        raise ValueError(f"Unsupported sort_by field: {sort_by}")
    if norm_sort_dir not in _ALLOWED_SORT_DIRS:
        raise ValueError(f"Unsupported sort_dir: {sort_dir}")

    lim = parse_strict_int(limit, "limit", default=DEFAULT_PAGE_LIMIT)
    off = parse_strict_int(offset, "offset", default=0)

    query_terms = list(dict.fromkeys(tokenize_text(query)))
    if len(query_terms) > MAX_QUERY_TERMS:
        raise ValueError(f"Too many query terms (max {MAX_QUERY_TERMS})")

    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)

    live_clearance, org_lineage, auth_ep = _resolve_live_caller_acl_context(db_path, caller, eng)
    doc_idx, doc_ep = get_doc_index(db_path, caller.tenant_id, engine=eng)
    acl_idx, acl_ep = get_acl_index(db_path, caller.tenant_id, engine=eng)

    cache_key = (
        caller.user_id,
        live_clearance,
        query,
        category,
        tag_filter,
        bool(deduplicate),
        norm_sort_by,
        norm_sort_dir,
        lim,
        off,
        doc_ep,
        acl_ep,
        auth_ep,
    )
    cached = tenant.search_cache_get(cache_key)
    if cached is not None:
        return {
            "tenant_id": cached["tenant_id"],
            "total_matched": cached["total_matched"],
            "returned_count": cached["returned_count"],
            "items": [dict(item) for item in cached["items"]],
        }

    # 固定读锁顺序（acl_rwlock -> doc_rwlock），与写路径完全无死锁且允许并发读
    scored_entries: list[tuple[DocIndexEntry, int, float]] = []
    with tenant.acl_rwlock.read_lock():
        cur_acl_ep = tenant.acl_epoch
        with tenant.doc_rwlock.read_lock():
            cur_doc_ep = tenant.doc_epoch
            docs_by_num = doc_idx.docs_by_num
            postings = doc_idx.postings
            vocab = doc_idx.vocab
            cite_counts = doc_idx.doc_cite_counts

            if query_terms:
                q_len = len(query_terms)
                query_plists: list[CompactPostingList | None] = []
                for term in query_terms:
                    tid = vocab.get(term)
                    query_plists.append(postings.get(tid) if tid is not None else None)

                if q_len == 1:
                    pl0 = query_plists[0]
                    if pl0 is not None:
                        for d_num, pval in zip(pl0.doc_nums, pl0.vals):
                            entry = docs_by_num.get(d_num)
                            if entry is None:
                                continue
                            if entry.clearance_level > live_clearance:
                                continue
                            if category and entry.category != category:
                                continue
                            if tag_filter and entry.custom_tag != tag_filter:
                                continue
                            if acl_idx.is_blocked(entry.doc_id, caller.user_id, org_lineage):
                                continue
                            term_score = 3.5 * ((pval >> 4) & 0x7) + float(pval & 0xF)
                            cite_cnt = cite_counts.get(entry.doc_id, 0)
                            total_score = round(
                                term_score + 0.25 * cite_cnt + 0.1 * entry.risk_weight, 4
                            )
                            scored_entries.append((entry, cite_cnt, total_score))
                else:
                    # 多词查询：单遍倒排累加词频分 + 记录命中槽位 packed 值，邻近度 O(1)/双指针直出
                    doc_scores: dict[int, float] = {}
                    hit_vals: list[dict[int, int] | None] = [None] * q_len
                    for idx_q, pl in enumerate(query_plists):
                        if pl is None:
                            continue
                        slot_map: dict[int, int] = {}
                        hit_vals[idx_q] = slot_map
                        for d_num, pval in zip(pl.doc_nums, pl.vals):
                            entry = docs_by_num.get(d_num)
                            if entry is None:
                                continue
                            if entry.clearance_level > live_clearance:
                                continue
                            if category and entry.category != category:
                                continue
                            if tag_filter and entry.custom_tag != tag_filter:
                                continue
                            slot_map[d_num] = pval
                            doc_scores[d_num] = (
                                doc_scores.get(d_num, 0.0)
                                + 3.5 * ((pval >> 4) & 0x7)
                                + float(pval & 0xF)
                            )

                    adj_pairs: list[tuple[CompactPostingList, CompactPostingList, dict[int, int], dict[int, int]]] = []
                    for idx_q in range(q_len - 1):
                        if query_terms[idx_q] == query_terms[idx_q + 1]:
                            continue
                        pla = query_plists[idx_q]
                        plb = query_plists[idx_q + 1]
                        ma = hit_vals[idx_q]
                        mb = hit_vals[idx_q + 1]
                        if pla is not None and plb is not None and ma and mb:
                            adj_pairs.append((pla, plb, ma, mb))

                    for d_num, term_score in doc_scores.items():
                        entry = docs_by_num[d_num]
                        if acl_idx.is_blocked(entry.doc_id, caller.user_id, org_lineage):
                            continue
                        prox_bonus = 0.0
                        for pla, plb, ma, mb in adj_pairs:
                            va = ma.get(d_num)
                            if va is None or (va & 0xF) == 0:
                                continue
                            vb = mb.get(d_num)
                            if vb is None or (vb & 0xF) == 0:
                                continue
                            if not ((va | vb) & 0x80):
                                # 单次出现极速内联路径：零对象分配、O(1) 整数差
                                d = abs((va >> 8) - (vb >> 8))
                                if 1 <= d <= PROXIMITY_MAX_SPAN:
                                    prox_bonus += 2.4 / float(d)
                            else:
                                pos_a = pla.get_positions(d_num, va)
                                pos_b = plb.get_positions(d_num, vb)
                                if pos_a is not None and pos_b is not None:
                                    min_d = compute_min_position_distance(
                                        pos_a, pos_b, PROXIMITY_MAX_SPAN
                                    )
                                    if min_d <= PROXIMITY_MAX_SPAN:
                                        prox_bonus += 2.4 / float(min_d)
                        cite_cnt = cite_counts.get(entry.doc_id, 0)
                        total_score = round(
                            term_score + prox_bonus + 0.25 * cite_cnt + 0.1 * entry.risk_weight,
                            4,
                        )
                        scored_entries.append((entry, cite_cnt, total_score))
            else:
                for entry in docs_by_num.values():
                    if entry.clearance_level > live_clearance:
                        continue
                    if category and entry.category != category:
                        continue
                    if tag_filter and entry.custom_tag != tag_filter:
                        continue
                    if acl_idx.is_blocked(entry.doc_id, caller.user_id, org_lineage):
                        continue
                    cite_cnt = cite_counts.get(entry.doc_id, 0)
                    total_score = round(0.25 * cite_cnt + 0.1 * entry.risk_weight, 4)
                    scored_entries.append((entry, cite_cnt, total_score))

    # 严格保持与原版一致的聚类前排序键：(-score, -updated_at, doc_id)
    scored_entries.sort(key=lambda t: (-t[2], -t[0].updated_at, t[0].doc_id))

    if deduplicate:
        # 按归一化法规编号 canon_reg 分桶，先执行集合大小比值剪枝（min_l / max_l < 0.70），再按需构造临时集合交集
        buckets: dict[str, list[int]] = {}
        for idx_c, (entry, _, _) in enumerate(scored_entries):
            if entry.canon_reg:
                buckets.setdefault(entry.canon_reg, []).append(idx_c)

        term_set_cache: dict[int, set[int]] = {}
        kept_with_size: list[tuple[DocIndexEntry, int, float, int]] = []
        consumed = [False] * len(scored_entries)
        for i, (rep_entry, rep_cite, rep_score) in enumerate(scored_entries):
            if consumed[i]:
                continue
            cluster_size = 1
            if rep_entry.canon_reg:
                bucket_indices = buckets.get(rep_entry.canon_reg)
                if bucket_indices and len(bucket_indices) > 1:
                    la = len(rep_entry.unique_term_ids)
                    for j in bucket_indices:
                        if j <= i or consumed[j]:
                            continue
                        cand_terms = scored_entries[j][0].unique_term_ids
                        lb = len(cand_terms)
                        if la == 0 and lb == 0:
                            consumed[j] = True
                            cluster_size += 1
                            continue
                        if la == 0 or lb == 0:
                            continue
                        min_l, max_l = (la, lb) if la <= lb else (lb, la)
                        if (min_l / max_l) < DEDUP_JACCARD_THRESHOLD:
                            continue
                        sa = term_set_cache.get(i)
                        if sa is None:
                            sa = set(rep_entry.unique_term_ids)
                            term_set_cache[i] = sa
                        sb = term_set_cache.get(j)
                        if sb is None:
                            sb = set(cand_terms)
                            term_set_cache[j] = sb
                        if jaccard_meets_threshold(sa, sb, DEDUP_JACCARD_THRESHOLD):
                            consumed[j] = True
                            cluster_size += 1
            kept_with_size.append((rep_entry, rep_cite, rep_score, cluster_size))
    else:
        kept_with_size = [(e, c, s, 1) for e, c, s in scored_entries]

    reverse_flag = norm_sort_dir != "asc"
    if norm_sort_by == "score":
        if reverse_flag:
            kept_with_size.sort(key=lambda t: (-t[2], t[0].doc_id))
        else:
            kept_with_size.sort(key=lambda t: (t[2], t[0].doc_id))
    elif norm_sort_by == "updated_at":
        if reverse_flag:
            kept_with_size.sort(key=lambda t: (-t[0].updated_at, t[0].doc_id))
        else:
            kept_with_size.sort(key=lambda t: (t[0].updated_at, t[0].doc_id))
    else:  # risk_weight
        if reverse_flag:
            kept_with_size.sort(key=lambda t: (-t[0].risk_weight, t[0].doc_id))
        else:
            kept_with_size.sort(key=lambda t: (t[0].risk_weight, t[0].doc_id))

    total_matched = len(kept_with_size)
    start_idx = max(0, off)
    if lim < 0:
        sliced = kept_with_size[start_idx: start_idx + _MAX_RESULT_SLICE]
    else:
        sliced = kept_with_size[start_idx: start_idx + min(lim, _MAX_RESULT_SLICE)]

    items_out = [
        {
            "doc_id": e.doc_id,
            "category": e.category,
            "regulation_code": e.regulation_code,
            "clearance_level": e.clearance_level,
            "risk_weight": e.risk_weight,
            "custom_tag": e.custom_tag,
            "title": e.title,
            "snippet": e.snippet,
            "citation_count": cite_cnt,
            "score": score,
            "updated_at": e.updated_at,
            "cluster_size": csize,
        }
        for e, cite_cnt, score, csize in sliced
    ]

    result = {
        "tenant_id": caller.tenant_id,
        "total_matched": total_matched,
        "returned_count": len(items_out),
        "items": items_out,
    }

    if cur_doc_ep == doc_ep and cur_acl_ep == acl_ep:
        tenant.search_cache_put(
            cache_key,
            {
                "tenant_id": result["tenant_id"],
                "total_matched": result["total_matched"],
                "returned_count": result["returned_count"],
                "items": [dict(item) for item in items_out],
            },
        )
    return result


def batch_get_documents(
    db_path: str,
    caller: CallerContext,
    doc_ids: list[str],
    *,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """按文档 ID 列表批量获取完整合规文档（强制校验租户、活跃、非隔离、实时密级与三级隔离墙）。"""
    if not isinstance(doc_ids, list) or not doc_ids:
        raise ValueError("doc_ids must be a non-empty list")
    if len(doc_ids) > MAX_BATCH_GET_IDS:
        raise ValueError(f"doc_ids exceeds maximum batch size ({MAX_BATCH_GET_IDS})")

    validated_ids: list[str] = []
    for raw_id in doc_ids:
        did = parse_strict_str(raw_id, "doc_id", max_len=128)
        validated_ids.append(did)

    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)
    live_clearance, org_lineage, _ = _resolve_live_caller_acl_context(db_path, caller, eng)
    acl_idx, _ = get_acl_index(db_path, caller.tenant_id, engine=eng)

    unique_ids = list(dict.fromkeys(validated_ids))
    placeholders = ",".join("?" for _ in unique_ids)
    with eng.pool.borrow() as conn:
        rows = conn.execute(
            f"SELECT doc_id, tenant_id, category, regulation_code, clearance_level, "
            f"risk_weight, custom_tag, title, body, status, quarantined, updated_at "
            f"FROM compliance_docs "
            f"WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0 "
            f"AND clearance_level <= ? AND doc_id IN ({placeholders})",
            (caller.tenant_id, live_clearance, *unique_ids),
        ).fetchall()

    by_id: dict[str, Any] = {}
    with tenant.acl_rwlock.read_lock():
        for r in rows:
            did = str(r["doc_id"])
            if not acl_idx.is_blocked(did, caller.user_id, org_lineage):
                by_id[did] = r

    items = []
    for did in validated_ids:
        r = by_id.get(did)
        if r is None:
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
        "requested": len(validated_ids),
        "found": len(items),
        "items": items,
    }


def set_document_quarantine(
    db_path: str,
    caller: CallerContext,
    *,
    doc_id: str,
    quarantined: bool,
    engine: EngineContext | None = None,
) -> dict[str, Any]:
    """紧急隔离或解封合规文档：单篇增量同步索引，并 O(deg) 联动更新所有引用方文档的 citation_count。"""
    require_admin(caller)
    did = parse_strict_str(doc_id, "doc_id", max_len=128)
    q_flag = parse_strict_bool(quarantined, "quarantined")
    now_ts = int(caller.request_ts or int(time.time()))
    q_val = 1 if q_flag else 0

    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(caller.tenant_id)

    restored_row: dict[str, Any] | None = None
    with tenant.doc_rwlock.write_lock():
        with eng.pool.borrow() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE compliance_docs SET quarantined = ?, updated_at = ? "
                    "WHERE tenant_id = ? AND doc_id = ?",
                    (q_val, now_ts, caller.tenant_id, did),
                )
                if cur.rowcount == 0:
                    raise LookupError(f"Document not found in tenant: {did}")
                if not q_flag and tenant.doc_index is not None:
                    row = conn.execute(
                        "SELECT doc_id, category, regulation_code, clearance_level, risk_weight, "
                        "custom_tag, title, body, status, quarantined, updated_at "
                        "FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
                        (caller.tenant_id, did),
                    ).fetchone()
                    if row is not None:
                        restored_row = dict(row)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        if tenant.doc_index is not None:
            tenant.doc_index.apply_quarantine(did, q_flag, restored_row=restored_row)
        tenant.doc_epoch += 1

    return {
        "tenant_id": caller.tenant_id,
        "doc_id": did,
        "quarantined": q_flag,
        "updated_at": now_ts,
    }
