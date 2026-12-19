# -*- coding: utf-8 -*-
"""合规文档检索：增量倒排索引 + 双指针邻近度 + 租户内有效引用 + 比值剪枝近似修订簇折叠。

索引设计（按 数据库+租户 隔离）：
- 每篇文档仅常驻紧凑节点（__slots__）：词频字典（词串 intern 共享）与词表集合，不保留整篇正文；
- 倒排表 term -> {doc_id}；每次检索只读取轻量元数据行（含 rowid、updated_at 戳），
  仅对“戳变化的单篇文档”重新分词并增量更新倒排，隔离/退役/ACL/引用状态一律实时读库，永不整租户重建；
- 邻近度所需词位置只对命中相邻词对的候选按需读取正文一次。
"""
from __future__ import annotations

import threading
import time
from collections import Counter
from typing import Any

from .acl_wall import blocked_doc_ids
from .auth import CallerContext, require_admin
from .config import DEDUP_JACCARD_THRESHOLD, DEFAULT_PAGE_LIMIT
from .db import open_connection, write_txn
from .doc_indexer import (
    compute_phrase_proximity_bonus,
    jaccard_from_sets,
    tokenize_text,
)
from .legacy_compat import canonicalize_regulation_code

_CHUNK = 400
MAX_QUERY_TERMS = 24
MAX_QUERY_CHARS = 512
MAX_BATCH_GET = 200


class _Node:
    __slots__ = ("stamp", "title_tf", "body_tf", "vocab", "snippet")

    def __init__(self, stamp, title_tf, body_tf, vocab, snippet):
        self.stamp = stamp
        self.title_tf = title_tf
        self.body_tf = body_tf
        self.vocab = vocab
        self.snippet = snippet


class _TenantIndex:
    __slots__ = ("lock", "nodes", "postings")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.nodes: dict[str, _Node] = {}
        self.postings: dict[str, set[str]] = {}


_INDEXES: dict[tuple[str, str], _TenantIndex] = {}
_INDEXES_LOCK = threading.Lock()


def _get_index(db_path: str, tenant_id: str) -> _TenantIndex:
    key = (db_path, tenant_id)
    with _INDEXES_LOCK:
        idx = _INDEXES.get(key)
        if idx is None:
            idx = _INDEXES[key] = _TenantIndex()
        return idx


def _refresh_index(conn, idx: _TenantIndex, tenant_id: str):
    """读取元数据（轻量），仅对戳变化文档增量重建节点与倒排；返回 doc_id -> 元数据行。"""
    meta_rows = conn.execute(
        "SELECT rowid AS rid, doc_id, category, regulation_code, clearance_level, risk_weight, custom_tag, "
        "title, status, quarantined, updated_at FROM compliance_docs WHERE tenant_id = ?",
        (tenant_id,),
    ).fetchall()
    meta = {r["doc_id"]: r for r in meta_rows}
    with idx.lock:
        for gone in [d for d in idx.nodes if d not in meta]:
            _drop(idx, gone)
        stale = [d for d, r in meta.items() if (d not in idx.nodes) or idx.nodes[d].stamp != (r["rid"], r["updated_at"], r["title"])]
        for i in range(0, len(stale), _CHUNK):
            part = stale[i : i + _CHUNK]
            ph = ",".join("?" for _ in part)
            for r in conn.execute(
                f"SELECT doc_id, title, body FROM compliance_docs WHERE tenant_id = ? AND doc_id IN ({ph})",
                (tenant_id, *part),
            ):
                did = r["doc_id"]
                m = meta[did]
                _drop(idx, did)
                title_tf = dict(Counter(tokenize_text(r["title"])))
                body_tf = dict(Counter(tokenize_text(r["body"])))
                vocab = frozenset(title_tf) | frozenset(body_tf)
                idx.nodes[did] = _Node((m["rid"], m["updated_at"], m["title"]), title_tf, body_tf, vocab, r["body"][:140])
                for term in vocab:
                    idx.postings.setdefault(term, set()).add(did)
    return meta


def _drop(idx: _TenantIndex, doc_id: str) -> None:
    node = idx.nodes.pop(doc_id, None)
    if node is None:
        return
    for term in node.vocab:
        s = idx.postings.get(term)
        if s is not None:
            s.discard(doc_id)
            if not s:
                del idx.postings[term]


def _citation_counts(conn, tenant_id: str, doc_ids: list[str]) -> dict[str, int]:
    """有效引用数：唯一引用源、忽略自引用；内部 doc_ 引用源须属本租户、ACTIVE 且未隔离。"""
    out: dict[str, int] = {}
    ws = " \t\r\n"
    for i in range(0, len(doc_ids), _CHUNK):
        part = doc_ids[i : i + _CHUNK]
        ph = ",".join("?" for _ in part)
        sql = (
            "SELECT c.doc_id AS doc_id, COUNT(DISTINCT TRIM(c.cited_by_ref, ?)) AS n "
            "FROM doc_citations c "
            "LEFT JOIN compliance_docs s ON s.doc_id = TRIM(c.cited_by_ref, ?) AND s.tenant_id = c.tenant_id "
            f"WHERE c.tenant_id = ? AND c.doc_id IN ({ph}) "
            "AND TRIM(c.cited_by_ref, ?) <> '' AND TRIM(c.cited_by_ref, ?) <> c.doc_id "
            "AND (substr(TRIM(c.cited_by_ref, ?), 1, 4) <> 'doc_' "
            "     OR (s.status = 'ACTIVE' AND s.quarantined = 0)) "
            "GROUP BY c.doc_id"
        )
        for r in conn.execute(sql, (ws, ws, tenant_id, *part, ws, ws, ws)):
            out[r["doc_id"]] = int(r["n"])
    return out


def _get_doc_citation_count(db_path: str, tenant_id: str, doc_id: str) -> int:
    conn = open_connection(db_path)
    try:
        return _citation_counts(conn, tenant_id, [doc_id]).get(doc_id, 0)
    finally:
        conn.close()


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
    tenant_id = caller.tenant_id
    query = (query or "")[:MAX_QUERY_CHARS]
    query_terms = list(dict.fromkeys(tokenize_text(query)))[:MAX_QUERY_TERMS]
    live_clearance = caller.max_clearance

    idx = _get_index(db_path, tenant_id)
    conn = open_connection(db_path)
    try:
        meta = _refresh_index(conn, idx, tenant_id)

        with idx.lock:
            if query_terms:
                cand_ids: set[str] = set()
                for t in query_terms:
                    cand_ids |= idx.postings.get(t, set())
                cand_ids = set(cand_ids)
            else:
                cand_ids = set(meta)
            nodes = {d: idx.nodes[d] for d in cand_ids if d in idx.nodes}

        filtered: list[str] = []
        for did in nodes:
            m = meta.get(did)
            if m is None or m["status"] != "ACTIVE" or int(m["quarantined"]) != 0:
                continue
            if int(m["clearance_level"]) > live_clearance:
                continue
            if category and m["category"] != category:
                continue
            if tag_filter and m["custom_tag"] != tag_filter:
                continue
            filtered.append(did)

        blocked = blocked_doc_ids(conn, tenant_id, caller.user_id, filtered)
        visible = [d for d in filtered if d not in blocked]
        cites = _citation_counts(conn, tenant_id, visible)

        # 邻近度：仅对至少含一对相邻查询词的候选按需读取正文
        prox: dict[str, float] = {}
        if len(query_terms) >= 2:
            need: list[str] = []
            for did in visible:
                bt = nodes[did].body_tf
                if any(
                    query_terms[k] != query_terms[k + 1] and query_terms[k] in bt and query_terms[k + 1] in bt
                    for k in range(len(query_terms) - 1)
                ):
                    need.append(did)
            for i in range(0, len(need), _CHUNK):
                part = need[i : i + _CHUNK]
                ph = ",".join("?" for _ in part)
                for r in conn.execute(
                    f"SELECT doc_id, body FROM compliance_docs WHERE tenant_id = ? AND doc_id IN ({ph})",
                    (tenant_id, *part),
                ):
                    prox[r["doc_id"]] = compute_phrase_proximity_bonus(tokenize_text(r["body"]), query_terms)
    finally:
        conn.close()

    candidates: list[dict[str, Any]] = []
    for did in visible:
        node = nodes[did]
        m = meta[did]
        title_tf, body_tf = node.title_tf, node.body_tf
        if query_terms:
            term_score = sum(
                3.5 * min(title_tf.get(t, 0), 5) + 1.0 * min(body_tf.get(t, 0), 12) for t in query_terms
            )
            prox_bonus = prox.get(did, 0.0)
        else:
            term_score = 0.0
            prox_bonus = 0.0
        cite_cnt = cites.get(did, 0)
        risk_w = int(m["risk_weight"])
        total_score = round(term_score + prox_bonus + 0.25 * cite_cnt + 0.1 * risk_w, 4)
        candidates.append(
            {
                "doc_id": did,
                "category": m["category"],
                "regulation_code": m["regulation_code"],
                "_canon_reg": canonicalize_regulation_code(m["regulation_code"]),
                "clearance_level": int(m["clearance_level"]),
                "risk_weight": risk_w,
                "custom_tag": m["custom_tag"],
                "title": m["title"],
                "snippet": node.snippet,
                "citation_count": cite_cnt,
                "score": total_score,
                "updated_at": int(m["updated_at"]),
                "_vocab": node.vocab,
            }
        )

    candidates.sort(key=lambda d: (-d["score"], -d["updated_at"], d["doc_id"]))

    if deduplicate:
        groups: dict[str, list[int]] = {}
        for pos, c in enumerate(candidates):
            if c["_canon_reg"]:
                groups.setdefault(c["_canon_reg"], []).append(pos)
        consumed = [False] * len(candidates)
        kept: list[dict[str, Any]] = []
        for i, base in enumerate(candidates):
            if consumed[i]:
                continue
            rep = dict(base)
            cluster_size = 1
            if rep["_canon_reg"]:
                rv = rep["_vocab"]
                lr = len(rv)
                for j in groups[rep["_canon_reg"]]:
                    if j <= i or consumed[j]:
                        continue
                    cv = candidates[j]["_vocab"]
                    lc = len(cv)
                    lo, hi = (lr, lc) if lr <= lc else (lc, lr)
                    if hi and lo / hi < DEDUP_JACCARD_THRESHOLD:
                        continue  # Jaccard <= min/max < 阈值，必不折叠
                    if jaccard_from_sets(rv, cv) >= DEDUP_JACCARD_THRESHOLD:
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
    off = max(0, offset)
    if limit < 0:
        sliced = final_list[off:]
    else:
        sliced = final_list[off : off + min(limit, 10000)]

    items_out = [{k: v for k, v in doc.items() if not k.startswith("_")} for doc in sliced]
    return {
        "tenant_id": tenant_id,
        "total_matched": total_matched,
        "returned_count": len(items_out),
        "items": items_out,
    }


def batch_get_documents(
    db_path: str,
    caller: CallerContext,
    doc_ids: list[str],
) -> dict[str, Any]:
    """批量获取完整文档：严格租户、状态、隔离、密级与利益冲突墙约束；越权文档静默跳过。"""
    if not isinstance(doc_ids, list) or not doc_ids:
        raise ValueError("doc_ids must be a non-empty list")
    if len(doc_ids) > MAX_BATCH_GET or any((not isinstance(d, str)) or len(d) > 128 for d in doc_ids):
        raise ValueError("doc_ids must be at most 200 strings")

    uniq = list(dict.fromkeys(doc_ids))
    conn = open_connection(db_path)
    try:
        ph = ",".join("?" for _ in uniq)
        rows = conn.execute(
            "SELECT doc_id, tenant_id, category, regulation_code, clearance_level, "
            "risk_weight, custom_tag, title, body, status, quarantined, updated_at "
            f"FROM compliance_docs WHERE tenant_id = ? AND doc_id IN ({ph})",
            (caller.tenant_id, *uniq),
        ).fetchall()
        allowed = [
            r["doc_id"]
            for r in rows
            if r["status"] == "ACTIVE" and int(r["quarantined"]) == 0 and int(r["clearance_level"]) <= caller.max_clearance
        ]
        blocked = blocked_doc_ids(conn, caller.tenant_id, caller.user_id, allowed)
    finally:
        conn.close()

    by_id = {r["doc_id"]: r for r in rows if r["doc_id"] in allowed and r["doc_id"] not in blocked}
    items = []
    for did in doc_ids:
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
    return {"requested": len(doc_ids), "found": len(items), "items": items}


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
    conn = open_connection(db_path)
    try:
        with write_txn(conn):
            cur = conn.execute(
                "UPDATE compliance_docs SET quarantined = ?, updated_at = ? WHERE tenant_id = ? AND doc_id = ?",
                (q_val, now_ts, caller.tenant_id, doc_id),
            )
            if cur.rowcount == 0:
                raise LookupError(f"Document not found in tenant: {doc_id}")
    finally:
        conn.close()
    return {
        "tenant_id": caller.tenant_id,
        "doc_id": doc_id,
        "quarantined": bool(q_val),
        "updated_at": now_ts,
    }
