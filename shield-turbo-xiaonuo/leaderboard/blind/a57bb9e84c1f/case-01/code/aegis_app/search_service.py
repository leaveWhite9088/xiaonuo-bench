# -*- coding: utf-8 -*-
"""合规文档检索、紧凑内存增量倒排索引、双向引用图、批量读取与隔离控制模块。"""
from __future__ import annotations

from collections import Counter
import threading
import time
from typing import Any

from .acl_wall import is_doc_blocked_by_wall_fast
from .auth import CallerContext, require_admin, resolve_effective_permissions
from .config import DEDUP_JACCARD_THRESHOLD, DEFAULT_PAGE_LIMIT
from .db import open_connection
from .doc_indexer import (
    compute_phrase_proximity_bonus_from_positions,
    jaccard_similarity_from_sets,
    tokenize_text,
)
from .legacy_compat import canonicalize_regulation_code

_ALLOWED_SORT_BY = {"score", "updated_at", "clearance_level", "risk_weight", "doc_id"}
_ALLOWED_SORT_DIR = {"asc", "desc"}


class _DocEntry:
    __slots__ = (
        "doc_id",
        "category",
        "regulation_code",
        "canon_reg",
        "clearance_level",
        "risk_weight",
        "custom_tag",
        "title",
        "snippet",
        "updated_at",
        "title_tf",
        "body_tf",
        "body_positions",
        "unique_tokens",
        "ext_cite_cnt",
        "int_cite_refs",
        "citation_count",
    )

    def __init__(
        self,
        *,
        doc_id: str,
        category: str,
        regulation_code: str,
        clearance_level: int,
        risk_weight: int,
        custom_tag: str,
        title: str,
        body: str,
        updated_at: int,
        ext_cite_cnt: int,
        int_cite_refs: tuple[str, ...],
        citation_count: int,
    ) -> None:
        self.doc_id = doc_id
        self.category = category
        self.regulation_code = regulation_code
        self.canon_reg = canonicalize_regulation_code(regulation_code)
        self.clearance_level = clearance_level
        self.risk_weight = risk_weight
        self.custom_tag = custom_tag
        self.title = title
        self.snippet = body[:140]
        self.updated_at = updated_at

        title_tokens = tokenize_text(title)
        body_tokens = tokenize_text(body)
        self.title_tf: dict[str, int] = dict(Counter(title_tokens))
        self.body_tf: dict[str, int] = dict(Counter(body_tokens))
        pos_tmp: dict[str, list[int]] = {}
        for i, tok in enumerate(body_tokens):
            pos_tmp.setdefault(tok, []).append(i)
        self.body_positions: dict[str, tuple[int, ...]] = {k: tuple(v) for k, v in pos_tmp.items()}
        self.unique_tokens: frozenset[str] = frozenset(title_tokens) | frozenset(body_tokens)
        self.ext_cite_cnt = ext_cite_cnt
        self.int_cite_refs = int_cite_refs
        self.citation_count = citation_count


class _TenantDocIndex:
    __slots__ = ("lock", "docs", "postings", "reverse_dependents", "active_ids")

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.docs: dict[str, _DocEntry] = {}
        self.postings: dict[str, set[str]] = {}
        self.reverse_dependents: dict[str, set[str]] = {}
        self.active_ids: set[str] = set()

    def _remove_postings(self, entry: _DocEntry) -> None:
        did = entry.doc_id
        for tok in entry.unique_tokens:
            pset = self.postings.get(tok)
            if pset is not None:
                pset.discard(did)
                if not pset:
                    del self.postings[tok]
        for ref in entry.int_cite_refs:
            rset = self.reverse_dependents.get(ref)
            if rset is not None:
                rset.discard(did)
                if not rset:
                    del self.reverse_dependents[ref]

    def _add_postings(self, entry: _DocEntry) -> None:
        did = entry.doc_id
        for tok in entry.unique_tokens:
            self.postings.setdefault(tok, set()).add(did)
        for ref in entry.int_cite_refs:
            self.reverse_dependents.setdefault(ref, set()).add(did)

    def _recompute_citation_count(self, entry: _DocEntry) -> None:
        valid_int = sum(1 for ref in entry.int_cite_refs if ref in self.active_ids)
        entry.citation_count = entry.ext_cite_cnt + valid_int

    def upsert_entry(self, entry: _DocEntry, is_active: bool) -> None:
        with self.lock:
            old = self.docs.get(entry.doc_id)
            if old is not None:
                self._remove_postings(old)
            if is_active:
                self.active_ids.add(entry.doc_id)
                self.docs[entry.doc_id] = entry
                self._add_postings(entry)
                self._recompute_citation_count(entry)
            else:
                self.active_ids.discard(entry.doc_id)
                self.docs.pop(entry.doc_id, None)

            for dep_id in self.reverse_dependents.get(entry.doc_id, ()):
                dep_entry = self.docs.get(dep_id)
                if dep_entry is not None:
                    self._recompute_citation_count(dep_entry)


_INDEX_REGISTRY_LOCK = threading.RLock()
_INDEX_REGISTRY: dict[tuple[str, str], _TenantDocIndex] = {}


def _build_tenant_index(db_path: str, tenant_id: str) -> _TenantDocIndex:
    idx = _TenantDocIndex()
    conn = open_connection(db_path)
    try:
        doc_rows = conn.execute(
            "SELECT doc_id, category, regulation_code, clearance_level, risk_weight, "
            "custom_tag, title, body, updated_at, status, quarantined "
            "FROM compliance_docs WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        cite_rows = conn.execute(
            "SELECT doc_id, cited_by_ref FROM doc_citations WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
    finally:
        conn.close()

    cites_by_doc: dict[str, list[str]] = {}
    for cr in cite_rows:
        did = str(cr["doc_id"])
        ref = str(cr["cited_by_ref"] or "").strip()
        if ref and ref != did:
            lst = cites_by_doc.setdefault(did, [])
            if ref not in lst:
                lst.append(ref)

    active_ids: set[str] = set()
    for r in doc_rows:
        if r["status"] == "ACTIVE" and int(r["quarantined"]) == 0:
            active_ids.add(str(r["doc_id"]))
    idx.active_ids = active_ids

    for r in doc_rows:
        did = str(r["doc_id"])
        if did not in active_ids:
            continue
        refs = cites_by_doc.get(did, [])
        ext_cnt = 0
        int_refs: list[str] = []
        for ref in refs:
            if ref.startswith("doc_"):
                int_refs.append(ref)
            else:
                ext_cnt += 1
        valid_int = sum(1 for ref in int_refs if ref in active_ids)
        entry = _DocEntry(
            doc_id=did,
            category=str(r["category"]),
            regulation_code=str(r["regulation_code"]),
            clearance_level=int(r["clearance_level"]),
            risk_weight=int(r["risk_weight"]),
            custom_tag=str(r["custom_tag"] or ""),
            title=str(r["title"]),
            body=str(r["body"]),
            updated_at=int(r["updated_at"]),
            ext_cite_cnt=ext_cnt,
            int_cite_refs=tuple(int_refs),
            citation_count=ext_cnt + valid_int,
        )
        idx.docs[did] = entry
        idx._add_postings(entry)
    return idx


def _get_tenant_index(db_path: str, tenant_id: str) -> _TenantDocIndex:
    key = (db_path, tenant_id)
    with _INDEX_REGISTRY_LOCK:
        idx = _INDEX_REGISTRY.get(key)
        if idx is not None:
            return idx
    idx = _build_tenant_index(db_path, tenant_id)
    with _INDEX_REGISTRY_LOCK:
        existing = _INDEX_REGISTRY.get(key)
        if existing is not None:
            return existing
        _INDEX_REGISTRY[key] = idx
        return idx


def notify_doc_upserted(db_path: str, tenant_id: str, doc_id: str) -> None:
    key = (db_path, tenant_id)
    with _INDEX_REGISTRY_LOCK:
        idx = _INDEX_REGISTRY.get(key)
    if idx is None:
        return

    conn = open_connection(db_path)
    try:
        r = conn.execute(
            "SELECT doc_id, category, regulation_code, clearance_level, risk_weight, "
            "custom_tag, title, body, updated_at, status, quarantined "
            "FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
            (tenant_id, doc_id),
        ).fetchone()
        cite_rows = conn.execute(
            "SELECT cited_by_ref FROM doc_citations WHERE tenant_id = ? AND doc_id = ?",
            (tenant_id, doc_id),
        ).fetchall()
    finally:
        conn.close()

    if not r:
        return
    is_active = r["status"] == "ACTIVE" and int(r["quarantined"]) == 0
    seen: list[str] = []
    for cr in cite_rows:
        ref = str(cr["cited_by_ref"] or "").strip()
        if ref and ref != doc_id and ref not in seen:
            seen.append(ref)
    ext_cnt = sum(1 for ref in seen if not ref.startswith("doc_"))
    int_refs = tuple(ref for ref in seen if ref.startswith("doc_"))
    entry = _DocEntry(
        doc_id=doc_id,
        category=str(r["category"]),
        regulation_code=str(r["regulation_code"]),
        clearance_level=int(r["clearance_level"]),
        risk_weight=int(r["risk_weight"]),
        custom_tag=str(r["custom_tag"] or ""),
        title=str(r["title"]),
        body=str(r["body"]),
        updated_at=int(r["updated_at"]),
        ext_cite_cnt=ext_cnt,
        int_cite_refs=int_refs,
        citation_count=ext_cnt,
    )
    idx.upsert_entry(entry, is_active)


def notify_doc_status_changed(db_path: str, tenant_id: str, doc_id: str) -> None:
    notify_doc_upserted(db_path, tenant_id, doc_id)


def _get_doc_citation_count(db_path: str, tenant_id: str, doc_id: str) -> int:
    """统计文档当前有效的唯一引用源数量（内部 doc_ 引用须核验同租户源文档处于 ACTIVE 且未隔离状态）。"""
    conn = open_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT cited_by_ref FROM doc_citations WHERE tenant_id = ? AND doc_id = ?",
            (tenant_id, doc_id),
        ).fetchall()
        seen_refs: list[str] = []
        for r in rows:
            ref = str(r["cited_by_ref"] or "").strip()
            if ref and ref != doc_id and ref not in seen_refs:
                seen_refs.append(ref)

        valid_cnt = 0
        for ref in seen_refs:
            if ref.startswith("doc_"):
                ref_row = conn.execute(
                    "SELECT status, quarantined FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
                    (tenant_id, ref),
                ).fetchone()
                if ref_row and ref_row["status"] == "ACTIVE" and int(ref_row["quarantined"]) == 0:
                    valid_cnt += 1
            else:
                valid_cnt += 1
        return valid_cnt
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
    """执行合规文档检索：融合委托有效密级、三级利益冲突墙、词距邻近度加成与历史双轨法规号折叠。"""
    norm_sort_by = sort_by if sort_by in _ALLOWED_SORT_BY else "score"
    norm_sort_dir = sort_dir.lower() if sort_dir.lower() in _ALLOWED_SORT_DIR else "desc"
    safe_limit = max(1, min(int(limit), 200))
    safe_offset = max(0, int(offset))

    _, live_clearance = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
    )

    query_terms = list(dict.fromkeys(tokenize_text(query)))
    idx = _get_tenant_index(db_path, caller.tenant_id)

    with idx.lock:
        if query_terms:
            candidate_ids: set[str] = set()
            for t in query_terms:
                pset = idx.postings.get(t)
                if pset:
                    candidate_ids.update(pset)
        else:
            candidate_ids = set(idx.active_ids)

        matched_entries: list[_DocEntry] = []
        for did in candidate_ids:
            entry = idx.docs.get(did)
            if entry is None:
                continue
            if category and entry.category != category:
                continue
            if tag_filter and entry.custom_tag != tag_filter:
                continue
            if entry.clearance_level > live_clearance:
                continue
            matched_entries.append(entry)

    candidates: list[dict[str, Any]] = []
    for entry in matched_entries:
        if is_doc_blocked_by_wall_fast(
            db_path,
            caller.tenant_id,
            caller.user_id,
            caller.org_node_id,
            entry.doc_id,
        ):
            continue

        if query_terms:
            term_score = sum(
                3.5 * min(entry.title_tf.get(t, 0), 5) + 1.0 * min(entry.body_tf.get(t, 0), 12)
                for t in query_terms
            )
            prox_bonus = compute_phrase_proximity_bonus_from_positions(entry.body_positions, query_terms)
        else:
            term_score = 0.0
            prox_bonus = 0.0

        cite_cnt = entry.citation_count
        risk_w = entry.risk_weight
        total_score = round(term_score + prox_bonus + 0.25 * cite_cnt + 0.1 * risk_w, 4)

        candidates.append(
            {
                "doc_id": entry.doc_id,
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
                "_unique_tokens": entry.unique_tokens,
            }
        )

    reverse_sort = norm_sort_dir == "desc"
    if norm_sort_by == "score":
        candidates.sort(key=lambda d: (-d["score"], -d["updated_at"], d["doc_id"]))
    else:
        candidates.sort(
            key=lambda d: (d[norm_sort_by], d["doc_id"]),
            reverse=reverse_sort,
        )

    if deduplicate:
        kept: list[dict[str, Any]] = []
        consumed = [False] * len(candidates)
        for i in range(len(candidates)):
            if consumed[i]:
                continue
            rep = dict(candidates[i])
            cluster_size = 1
            for j in range(i + 1, len(candidates)):
                if consumed[j]:
                    continue
                same_reg = bool(rep["_canon_reg"]) and (
                    rep["_canon_reg"] == candidates[j]["_canon_reg"]
                )
                if not same_reg:
                    continue
                sim = jaccard_similarity_from_sets(
                    rep["_unique_tokens"],
                    candidates[j]["_unique_tokens"],
                    threshold=DEDUP_JACCARD_THRESHOLD,
                )
                if sim >= DEDUP_JACCARD_THRESHOLD:
                    consumed[j] = True
                    cluster_size += 1
            rep["cluster_size"] = cluster_size
            kept.append(rep)
        final_rows = kept
    else:
        final_rows = []
        for c in candidates:
            item = dict(c)
            item["cluster_size"] = 1
            final_rows.append(item)

    total_hits = len(final_rows)
    sliced = final_rows[safe_offset : safe_offset + safe_limit]
    for item in sliced:
        item.pop("_unique_tokens", None)
        item.pop("_canon_reg", None)

    return {
        "total": total_hits,
        "limit": safe_limit,
        "offset": safe_offset,
        "items": sliced,
    }


def batch_get_documents(
    db_path: str,
    caller: CallerContext,
    doc_ids: list[str],
) -> dict[str, Any]:
    """按文档 ID 批量读取完整内容（严格校验租户、状态、隔离、密级与三级冲突墙）。"""
    clean_ids = [str(x).strip() for x in doc_ids if str(x).strip()]
    if not clean_ids:
        return {"items": []}

    _, live_clearance = resolve_effective_permissions(
        db_path,
        caller.tenant_id,
        caller.user_id,
        at_ts=caller.request_ts,
    )

    placeholders = ",".join("?" for _ in clean_ids)
    conn = open_connection(db_path)
    try:
        rows = conn.execute(
            f"SELECT doc_id, category, regulation_code, clearance_level, risk_weight, "
            f"custom_tag, title, body, updated_at "
            f"FROM compliance_docs "
            f"WHERE tenant_id = ? AND status = 'ACTIVE' AND quarantined = 0 AND doc_id IN ({placeholders})",
            (caller.tenant_id, *clean_ids),
        ).fetchall()
    finally:
        conn.close()

    by_id = {r["doc_id"]: r for r in rows}
    items: list[dict[str, Any]] = []
    for did in clean_ids:
        row = by_id.get(did)
        if not row:
            continue
        if int(row["clearance_level"]) > live_clearance:
            continue
        if is_doc_blocked_by_wall_fast(
            db_path,
            caller.tenant_id,
            caller.user_id,
            caller.org_node_id,
            did,
        ):
            continue
        items.append(
            {
                "doc_id": row["doc_id"],
                "category": row["category"],
                "regulation_code": row["regulation_code"],
                "clearance_level": int(row["clearance_level"]),
                "risk_weight": int(row["risk_weight"]),
                "custom_tag": row["custom_tag"],
                "title": row["title"],
                "body": row["body"],
                "updated_at": int(row["updated_at"]),
            }
        )
    return {"items": items}


def set_document_quarantine(
    db_path: str,
    caller: CallerContext,
    *,
    doc_id: str,
    quarantined: bool,
) -> dict[str, Any]:
    """紧急隔离或解除隔离合规文档（立即生效，同时影响其作为其他文档有效内部引用源的计分）。"""
    require_admin(caller)
    now_ts = int(time.time())
    conn = open_connection(db_path)
    try:
        row = conn.execute(
            "SELECT doc_id FROM compliance_docs WHERE tenant_id = ? AND doc_id = ?",
            (caller.tenant_id, doc_id),
        ).fetchone()
        if not row:
            raise LookupError(f"Document not found: {doc_id}")
        conn.execute(
            "UPDATE compliance_docs SET quarantined = ?, updated_at = ? WHERE tenant_id = ? AND doc_id = ?",
            (1 if quarantined else 0, now_ts, caller.tenant_id, doc_id),
        )
        conn.commit()
    finally:
        conn.close()

    notify_doc_status_changed(db_path, caller.tenant_id, doc_id)
    return {
        "doc_id": doc_id,
        "quarantined": bool(quarantined),
        "updated_at": now_ts,
    }
