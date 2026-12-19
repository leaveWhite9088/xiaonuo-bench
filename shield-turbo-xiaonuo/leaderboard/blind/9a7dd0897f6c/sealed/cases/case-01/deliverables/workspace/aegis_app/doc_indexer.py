# -*- coding: utf-8 -*-
"""合规文本分词、O(N) 词距邻近度扫描、紧凑单篇增量倒排与双向引用传导索引模块。"""
from __future__ import annotations

from array import array
from collections import Counter, OrderedDict
import re
import sqlite3
import sys
from typing import Any

from .config import DEDUP_JACCARD_THRESHOLD, PROXIMITY_MAX_SPAN
from .db import GatewayRuntime, open_connection
from .legacy_compat import canonicalize_regulation_code

TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_ASCII_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]{2,}")
MAX_PROX_CACHE_ENTRIES = 8192
MAX_BITMASK_TERM_ID = 2048


def tokenize_text(text: str) -> list[str]:
    if not text:
        return []
    if text.isascii():
        return TOKEN_RE.findall(text.lower())
    return [tok.lower() for tok in _ASCII_TOKEN_RE.findall(text)]


def _count_tokens_stream(text: str) -> Counter[str]:
    if not text:
        return Counter()
    if text.isascii():
        return Counter(TOKEN_RE.findall(text.lower()))
    counts: Counter[str] = Counter()
    for m in _ASCII_TOKEN_RE.finditer(text):
        counts[m.group(0).lower()] += 1
    return counts


def compute_phrase_proximity_bonus(body_tokens: list[str], query_terms: list[str]) -> float:
    """以 O(|body_tokens| + |query_terms|) 单遍扫描计算相邻查询词对最小跨度邻近度加分。"""
    if len(query_terms) < 2 or not body_tokens:
        return 0.0

    pairs_by_term: dict[str, list[tuple[int, str]]] = {}
    pair_count = 0
    for idx in range(len(query_terms) - 1):
        ta = query_terms[idx]
        tb = query_terms[idx + 1]
        if ta == tb:
            continue
        p_idx = pair_count
        pair_count += 1
        pairs_by_term.setdefault(ta, []).append((p_idx, tb))
        pairs_by_term.setdefault(tb, []).append((p_idx, ta))

    if pair_count == 0:
        return 0.0

    limit = PROXIMITY_MAX_SPAN + 1
    min_dists = [limit] * pair_count
    unfinished = pair_count
    last_seen: dict[str, int] = {}
    for pos, tok in enumerate(body_tokens):
        watchers = pairs_by_term.get(tok)
        if watchers is None:
            continue
        last_seen[tok] = pos
        for p_idx, other in watchers:
            prev = last_seen.get(other)
            if prev is not None:
                d = pos - prev
                cur_best = min_dists[p_idx]
                if d < cur_best:
                    min_dists[p_idx] = d
                    if d == 1:
                        unfinished -= 1
                        if unfinished == 0:
                            return 2.4 * pair_count

    bonus = 0.0
    for d in min_dists:
        if 1 <= d <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(d)
    return bonus


def scan_pair_min_distances(
    body_text: str,
    pairs: list[tuple[str, str]],
) -> list[int]:
    """流式扫描正文计算指定词对的最小下标距离（> PROXIMITY_MAX_SPAN 记为 0），零位置数组驻留。"""
    pair_count = len(pairs)
    if pair_count == 0 or not body_text:
        return [0] * pair_count

    pairs_by_term: dict[str, list[tuple[int, str]]] = {}
    for p_idx, (ta, tb) in enumerate(pairs):
        pairs_by_term.setdefault(ta, []).append((p_idx, tb))
        pairs_by_term.setdefault(tb, []).append((p_idx, ta))

    limit = PROXIMITY_MAX_SPAN + 1
    min_dists = [limit] * pair_count
    unfinished = pair_count
    last_seen: dict[str, int] = {}
    if body_text.isascii():
        for pos, tok in enumerate(TOKEN_RE.findall(body_text.lower())):
            watchers = pairs_by_term.get(tok)
            if watchers is None:
                continue
            last_seen[tok] = pos
            for p_idx, other in watchers:
                prev = last_seen.get(other)
                if prev is not None:
                    d = pos - prev
                    cur_best = min_dists[p_idx]
                    if d < cur_best:
                        min_dists[p_idx] = d
                        if d == 1:
                            unfinished -= 1
                            if unfinished == 0:
                                return [1] * pair_count
    else:
        for pos, m in enumerate(_ASCII_TOKEN_RE.finditer(body_text)):
            tok = m.group(0).lower()
            watchers = pairs_by_term.get(tok)
            if watchers is None:
                continue
            last_seen[tok] = pos
            for p_idx, other in watchers:
                prev = last_seen.get(other)
                if prev is not None:
                    d = pos - prev
                    cur_best = min_dists[p_idx]
                    if d < cur_best:
                        min_dists[p_idx] = d
                        if d == 1:
                            unfinished -= 1
                            if unfinished == 0:
                                return [1] * pair_count

    return [d if (1 <= d <= PROXIMITY_MAX_SPAN) else 0 for d in min_dists]


def jaccard_similarity_from_texts(title_a: str, body_a: str, title_b: str, body_b: str) -> float:
    set_a = set(tokenize_text(title_a))
    set_a.update(tokenize_text(body_a))
    set_b = set(tokenize_text(title_b))
    set_b.update(tokenize_text(body_b))
    if not set_a and not set_b:
        return 1.0
    if len(set_a) > len(set_b):
        set_a, set_b = set_b, set_a
    inter_cnt = len(set_a.intersection(set_b))
    union_cnt = len(set_a) + len(set_b) - inter_cnt
    if union_cnt == 0:
        return 0.0
    return inter_cnt / union_cnt


def jaccard_meets_threshold(
    ua: array,
    ub: array,
    threshold: float = DEDUP_JACCARD_THRESHOLD,
) -> bool:
    """对排序后的 uint32 词元 ID 数组执行集合大小比值剪枝 + 双指针早停精确 Jaccard 判定。"""
    la = len(ua)
    lb = len(ub)
    if la == 0 and lb == 0:
        return True
    if la == 0 or lb == 0:
        return False

    min_l, max_l = (la, lb) if la < lb else (lb, la)
    if (min_l / max_l) < threshold:
        return False

    total_len = la + lb
    abort_threshold = threshold - 1e-9
    pa = 0
    pb = 0
    inter = 0
    while pa < la and pb < lb:
        va = ua[pa]
        vb = ub[pb]
        if va == vb:
            inter += 1
            pa += 1
            pb += 1
        else:
            if va < vb:
                pa += 1
            else:
                pb += 1
            rem_a = la - pa
            rem_b = lb - pb
            max_inter = inter + (rem_a if rem_a < rem_b else rem_b)
            if (max_inter / (total_len - max_inter)) < abort_threshold:
                return False

    return (inter / (total_len - inter)) >= threshold


def jaccard_pair_meets_threshold(
    ua: array,
    la: int,
    ma: int | None,
    ub: array,
    lb: int,
    mb: int | None,
    threshold: float = DEDUP_JACCARD_THRESHOLD,
) -> bool:
    """结合集合大小比值剪枝、C 级 int.bit_count 位图交集与排序数组双指针早停的极速精确 Jaccard 判定。"""
    if la == 0 and lb == 0:
        return True
    if la == 0 or lb == 0:
        return False
    min_l, max_l = (la, lb) if la < lb else (lb, la)
    if (min_l / max_l) < threshold:
        return False
    if ma is not None and mb is not None:
        inter = (ma & mb).bit_count()
        return (inter / (la + lb - inter)) >= threshold
    return jaccard_meets_threshold(ua, ub, threshold)


_EMPTY_UINT_ARRAY = array("I")
_EMPTY_BYTE_ARRAY = array("B")


class _DocEntry:
    """紧凑文档元数据节点（使用 __slots__，绝不在内存中常驻原始 body 全文）。"""

    __slots__ = (
        "doc_idx",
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
        "active",
        "quarantined",
        "rev",
        "title_tids",
        "title_tfs",
        "body_tids",
        "body_tfs",
        "unique_term_ids",
        "unique_term_len",
        "term_mask",
        "external_citations",
        "internal_in_refs",
        "citation_count",
        "is_indexed",
    )

    def __init__(
        self,
        *,
        doc_idx: int,
        doc_id: str,
        category: str,
        regulation_code: str,
        clearance_level: int,
        risk_weight: int,
        custom_tag: str,
        title: str,
        snippet: str,
        updated_at: int,
        active: bool,
        quarantined: bool,
    ) -> None:
        self.doc_idx = doc_idx
        self.doc_id = doc_id
        self.category = sys.intern(category)
        self.regulation_code = sys.intern(regulation_code)
        self.canon_reg = sys.intern(canonicalize_regulation_code(regulation_code))
        self.clearance_level = clearance_level
        self.risk_weight = risk_weight
        self.custom_tag = sys.intern(custom_tag)
        self.title = title
        self.snippet = snippet
        self.updated_at = updated_at
        self.active = active
        self.quarantined = quarantined
        self.rev = 1
        self.title_tids: array = _EMPTY_UINT_ARRAY
        self.title_tfs: array = _EMPTY_BYTE_ARRAY
        self.body_tids: array = _EMPTY_UINT_ARRAY
        self.body_tfs: array = _EMPTY_BYTE_ARRAY
        self.unique_term_ids: array = _EMPTY_UINT_ARRAY
        self.unique_term_len = 0
        self.term_mask: int | None = 0
        self.external_citations: set[str] = set()
        self.internal_in_refs: set[str] = set()
        self.citation_count = 0
        self.is_indexed = False

    @property
    def is_valid_citation_source(self) -> bool:
        return self.active and not self.quarantined


class TenantDocIndex:
    """租户级紧凑增量倒排索引、双向内部引用图与有界词距缓存。"""

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self._next_doc_idx = 0
        self._next_term_id = 0
        self.term_to_id: dict[str, int] = {}

        self.docs: dict[int, _DocEntry] = {}
        self.doc_id_to_idx: dict[str, int] = {}

        self.active_doc_idxs: set[int] = set()
        self.by_category: dict[str, set[int]] = {}
        self.by_tag: dict[str, set[int]] = {}
        self.title_postings: dict[int, dict[int, int]] = {}
        self.body_postings: dict[int, dict[int, int]] = {}

        # source_ref_doc_id -> set[target_doc_id]（用于状态翻转时 O(deg) 增量传播有效引用数）
        self.reverse_dependents: dict[str, set[str]] = {}
        # 有界词距 LRU 缓存: (doc_idx, rev, min_tid, max_tid) -> min_dist (0 或 1..PROXIMITY_MAX_SPAN)
        self.prox_cache: OrderedDict[tuple[int, int, int, int], int] = OrderedDict()

    def _intern_term(self, term: str) -> int:
        tid = self.term_to_id.get(term)
        if tid is None:
            tid = self._next_term_id
            self._next_term_id = tid + 1
            self.term_to_id[term] = tid
        return tid

    def _remove_postings(self, entry: _DocEntry) -> None:
        if not entry.is_indexed:
            return
        d_idx = entry.doc_idx
        self.active_doc_idxs.discard(d_idx)

        cat_set = self.by_category.get(entry.category)
        if cat_set is not None:
            cat_set.discard(d_idx)
            if not cat_set:
                del self.by_category[entry.category]

        tag_set = self.by_tag.get(entry.custom_tag)
        if tag_set is not None:
            tag_set.discard(d_idx)
            if not tag_set:
                del self.by_tag[entry.custom_tag]

        for tid in entry.title_tids:
            posting = self.title_postings.get(tid)
            if posting is not None:
                posting.pop(d_idx, None)
                if not posting:
                    del self.title_postings[tid]

        for tid in entry.body_tids:
            posting = self.body_postings.get(tid)
            if posting is not None:
                posting.pop(d_idx, None)
                if not posting:
                    del self.body_postings[tid]

        entry.title_tids = _EMPTY_UINT_ARRAY
        entry.title_tfs = _EMPTY_BYTE_ARRAY
        entry.body_tids = _EMPTY_UINT_ARRAY
        entry.body_tfs = _EMPTY_BYTE_ARRAY
        entry.unique_term_ids = _EMPTY_UINT_ARRAY
        entry.unique_term_len = 0
        entry.term_mask = 0
        entry.is_indexed = False

    def _index_terms(self, entry: _DocEntry, title_text: str, body_text: str) -> None:
        d_idx = entry.doc_idx
        title_counts = _count_tokens_stream(title_text)
        body_counts = _count_tokens_stream(body_text)

        t_tids = array("I")
        t_tfs = array("B")
        uniq_ids: set[int] = set()
        for tok, cnt in title_counts.items():
            tid = self._intern_term(tok)
            capped = 5 if cnt > 5 else cnt
            t_tids.append(tid)
            t_tfs.append(capped)
            uniq_ids.add(tid)
            posting = self.title_postings.get(tid)
            if posting is None:
                self.title_postings[tid] = {d_idx: capped}
            else:
                posting[d_idx] = capped

        b_tids = array("I")
        b_tfs = array("B")
        for tok, cnt in body_counts.items():
            tid = self._intern_term(tok)
            capped = 12 if cnt > 12 else cnt
            b_tids.append(tid)
            b_tfs.append(capped)
            uniq_ids.add(tid)
            posting = self.body_postings.get(tid)
            if posting is None:
                self.body_postings[tid] = {d_idx: capped}
            else:
                posting[d_idx] = capped

        entry.title_tids = t_tids
        entry.title_tfs = t_tfs
        entry.body_tids = b_tids
        entry.body_tfs = b_tfs
        sorted_uniq = sorted(uniq_ids)
        entry.unique_term_ids = array("I", sorted_uniq) if sorted_uniq else _EMPTY_UINT_ARRAY
        entry.unique_term_len = len(sorted_uniq)
        if sorted_uniq and sorted_uniq[-1] < MAX_BITMASK_TERM_ID:
            mask = 0
            for tid in sorted_uniq:
                mask |= 1 << tid
            entry.term_mask = mask
        elif not sorted_uniq:
            entry.term_mask = 0
        else:
            entry.term_mask = None

        self.active_doc_idxs.add(d_idx)
        self.by_category.setdefault(entry.category, set()).add(d_idx)
        self.by_tag.setdefault(entry.custom_tag, set()).add(d_idx)
        entry.is_indexed = True

    def _propagate_source_validity_change(self, source_doc_id: str, delta: int) -> None:
        if delta == 0:
            return
        dependents = self.reverse_dependents.get(source_doc_id)
        if not dependents:
            return
        for target_doc_id in dependents:
            t_idx = self.doc_id_to_idx.get(target_doc_id)
            if t_idx is not None:
                t_entry = self.docs[t_idx]
                t_entry.citation_count = max(0, t_entry.citation_count + delta)

    def _is_valid_internal_ref(self, ref_doc_id: str) -> bool:
        r_idx = self.doc_id_to_idx.get(ref_doc_id)
        if r_idx is None:
            return False
        return self.docs[r_idx].is_valid_citation_source

    def _add_citations_for_entry(self, entry: _DocEntry, refs: list[str] | tuple[str, ...]) -> None:
        doc_id = entry.doc_id
        for raw_ref in refs:
            ref = raw_ref.strip()
            if not ref or ref == doc_id:
                continue
            if ref.startswith("doc_"):
                if ref not in entry.internal_in_refs:
                    entry.internal_in_refs.add(ref)
                    self.reverse_dependents.setdefault(ref, set()).add(doc_id)
                    if self._is_valid_internal_ref(ref):
                        entry.citation_count += 1
            else:
                if ref not in entry.external_citations:
                    entry.external_citations.add(ref)
                    entry.citation_count += 1

    def apply_upsert(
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
        quarantined: bool,
        updated_at: int,
        new_citations: list[str],
    ) -> None:
        existing_idx = self.doc_id_to_idx.get(doc_id)
        if existing_idx is not None:
            entry = self.docs[existing_idx]
            was_valid_src = entry.is_valid_citation_source
            self._remove_postings(entry)
            entry.category = sys.intern(category)
            entry.regulation_code = sys.intern(regulation_code)
            entry.canon_reg = sys.intern(canonicalize_regulation_code(regulation_code))
            entry.clearance_level = clearance_level
            entry.risk_weight = risk_weight
            entry.custom_tag = sys.intern(custom_tag)
            entry.title = title
            entry.snippet = body[:140]
            entry.updated_at = updated_at
            entry.active = True
            entry.quarantined = quarantined
            entry.rev += 1
            now_valid_src = entry.is_valid_citation_source
            if now_valid_src:
                self._index_terms(entry, title, body)
            if new_citations:
                self._add_citations_for_entry(entry, new_citations)
            if not was_valid_src and now_valid_src:
                self._propagate_source_validity_change(doc_id, +1)
            elif was_valid_src and not now_valid_src:
                self._propagate_source_validity_change(doc_id, -1)
            return

        d_idx = self._next_doc_idx
        self._next_doc_idx = d_idx + 1
        entry = _DocEntry(
            doc_idx=d_idx,
            doc_id=doc_id,
            category=category,
            regulation_code=regulation_code,
            clearance_level=clearance_level,
            risk_weight=risk_weight,
            custom_tag=custom_tag,
            title=title,
            snippet=body[:140],
            updated_at=updated_at,
            active=True,
            quarantined=quarantined,
        )
        self.docs[d_idx] = entry
        self.doc_id_to_idx[doc_id] = d_idx
        if entry.is_valid_citation_source:
            self._index_terms(entry, title, body)
            # 若此前已有其他文档提前引用该新建文档，立即 O(deg) 增量补增其有效引用数
            self._propagate_source_validity_change(doc_id, +1)
        if new_citations:
            self._add_citations_for_entry(entry, new_citations)

    def apply_retire(self, doc_id: str, updated_at: int) -> None:
        d_idx = self.doc_id_to_idx.get(doc_id)
        if d_idx is None:
            return
        entry = self.docs[d_idx]
        was_valid_src = entry.is_valid_citation_source
        self._remove_postings(entry)
        entry.active = False
        entry.updated_at = updated_at
        entry.rev += 1
        if was_valid_src:
            self._propagate_source_validity_change(doc_id, -1)

    def apply_quarantine(
        self,
        doc_id: str,
        quarantined: bool,
        updated_at: int,
        *,
        title: str | None = None,
        body: str | None = None,
    ) -> None:
        d_idx = self.doc_id_to_idx.get(doc_id)
        if d_idx is None:
            return
        entry = self.docs[d_idx]
        was_valid_src = entry.is_valid_citation_source
        entry.quarantined = quarantined
        entry.updated_at = updated_at
        entry.rev += 1
        now_valid_src = entry.is_valid_citation_source

        if was_valid_src and not now_valid_src:
            self._remove_postings(entry)
            self._propagate_source_validity_change(doc_id, -1)
        elif not was_valid_src and now_valid_src:
            if title is not None and body is not None:
                entry.title = title
                entry.snippet = body[:140]
                self._index_terms(entry, title, body)
            self._propagate_source_validity_change(doc_id, +1)

    def get_prox_dist(self, doc_idx: int, rev: int, ta_id: int, tb_id: int) -> int | None:
        key = (doc_idx, rev, ta_id, tb_id) if ta_id < tb_id else (doc_idx, rev, tb_id, ta_id)
        val = self.prox_cache.get(key)
        if val is not None:
            self.prox_cache.move_to_end(key)
        return val

    def put_prox_dist(self, doc_idx: int, rev: int, ta_id: int, tb_id: int, dist: int) -> None:
        key = (doc_idx, rev, ta_id, tb_id) if ta_id < tb_id else (doc_idx, rev, tb_id, ta_id)
        self.prox_cache[key] = dist
        self.prox_cache.move_to_end(key)
        while len(self.prox_cache) > MAX_PROX_CACHE_ENTRIES:
            self.prox_cache.popitem(last=False)


def _build_tenant_doc_index(conn: sqlite3.Connection, tenant_id: str) -> TenantDocIndex:
    idx = TenantDocIndex(tenant_id)
    cur = conn.execute(
        "SELECT doc_id, category, regulation_code, clearance_level, risk_weight, "
        "custom_tag, title, body, status, quarantined, updated_at "
        "FROM compliance_docs WHERE tenant_id = ?",
        (tenant_id,),
    )
    for row in cur:
        doc_id = str(row["doc_id"])
        active = str(row["status"]) == "ACTIVE"
        quarantined = int(row["quarantined"]) != 0
        title = str(row["title"])
        body = str(row["body"])
        d_idx = idx._next_doc_idx
        idx._next_doc_idx = d_idx + 1
        entry = _DocEntry(
            doc_idx=d_idx,
            doc_id=doc_id,
            category=str(row["category"]),
            regulation_code=str(row["regulation_code"]),
            clearance_level=int(row["clearance_level"]),
            risk_weight=int(row["risk_weight"]),
            custom_tag=str(row["custom_tag"]),
            title=title,
            snippet=body[:140],
            updated_at=int(row["updated_at"]),
            active=active,
            quarantined=quarantined,
        )
        idx.docs[d_idx] = entry
        idx.doc_id_to_idx[doc_id] = d_idx
        if entry.is_valid_citation_source:
            idx._index_terms(entry, title, body)

    # 流式加载仅属于本租户的引用边并构建反向依赖图
    c_cur = conn.execute(
        "SELECT doc_id, cited_by_ref FROM doc_citations WHERE tenant_id = ?",
        (tenant_id,),
    )
    for r in c_cur:
        target_id = str(r["doc_id"])
        t_idx = idx.doc_id_to_idx.get(target_id)
        if t_idx is None:
            continue
        ref = str(r["cited_by_ref"] or "").strip()
        if not ref or ref == target_id:
            continue
        t_entry = idx.docs[t_idx]
        if ref.startswith("doc_"):
            if ref not in t_entry.internal_in_refs:
                t_entry.internal_in_refs.add(ref)
                idx.reverse_dependents.setdefault(ref, set()).add(target_id)
                if idx._is_valid_internal_ref(ref):
                    t_entry.citation_count += 1
        else:
            if ref not in t_entry.external_citations:
                t_entry.external_citations.add(ref)
                t_entry.citation_count += 1

    return idx


def get_tenant_doc_index(
    db_path: str,
    tenant_id: str,
    *,
    runtime: GatewayRuntime | None = None,
) -> TenantDocIndex:
    if runtime is None:
        conn = open_connection(db_path)
        try:
            return _build_tenant_doc_index(conn, tenant_id)
        finally:
            conn.close()

    runtime.check_external_updates()
    doc_lock = runtime.tenant_doc_lock(tenant_id)
    with doc_lock:
        existing = runtime.doc_indices.get(tenant_id)
        if existing is not None:
            return existing
        with runtime.read_conn() as conn:
            built = _build_tenant_doc_index(conn, tenant_id)
        runtime.doc_indices[tenant_id] = built
        return built
