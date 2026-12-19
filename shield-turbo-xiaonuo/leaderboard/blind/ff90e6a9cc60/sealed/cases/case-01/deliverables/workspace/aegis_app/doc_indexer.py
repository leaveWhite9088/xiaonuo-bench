# -*- coding: utf-8 -*-
"""合规文本分词、双指针词距邻近度加分、集合剪枝词袋相似度与紧凑单篇增量倒排/双向引用图引擎。"""
from __future__ import annotations

from collections import OrderedDict
import pathlib
import re
import threading
from typing import Any

from ._runtime import REGISTRY
from .config import DEDUP_JACCARD_THRESHOLD, PROXIMITY_MAX_SPAN
from .db import borrow_connection
from .legacy_compat import canonicalize_regulation_code

TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")


def tokenize_text(text: str) -> list[str]:
    if not text:
        return []
    return TOKEN_RE.findall(text.lower())


def min_span_two_pointers(pos_a: tuple[int, ...] | list[int], pos_b: tuple[int, ...] | list[int]) -> int | None:
    """在两个严格递增的位置数组上以 O(|A| + |B|) 双指针求最小正距离，命中 1 立即早停。"""
    na = len(pos_a)
    nb = len(pos_b)
    if na == 0 or nb == 0:
        return None
    i = 0
    j = 0
    min_dist: int | None = None
    while i < na and j < nb:
        va = pos_a[i]
        vb = pos_b[j]
        dist = va - vb if va >= vb else vb - va
        if dist >= 1:
            if min_dist is None or dist < min_dist:
                min_dist = dist
                if min_dist == 1:
                    return 1
        if va < vb:
            i += 1
        else:
            j += 1
    return min_dist


def compute_phrase_proximity_bonus_from_pos_map(
    body_pos: dict[str, tuple[int, ...]],
    query_terms: list[str],
) -> float:
    """利用预索引的词项位置数组在 O(sum(|pos|)) 双指针下计算相邻查询词最小跨度加分（min_dist==1 早停）。"""
    k = len(query_terms)
    if k < 2 or not body_pos:
        return 0.0
    bonus = 0.0
    for idx in range(k - 1):
        term_a = query_terms[idx]
        term_b = query_terms[idx + 1]
        if term_a == term_b:
            continue
        pa = body_pos.get(term_a)
        if not pa:
            continue
        pb = body_pos.get(term_b)
        if not pb:
            continue
        md = min_span_two_pointers(pa, pb)
        if md is not None and 1 <= md <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(md)
    return bonus


def compute_phrase_proximity_bonus(body_tokens: list[str], query_terms: list[str]) -> float:
    """保持原函数签名兼容：对给定词序列按需收集查询词有序位置并走 O(|A|+|B|) 双指针扫描。"""
    if len(query_terms) < 2 or not body_tokens:
        return 0.0
    needed = set(query_terms)
    pos_lists: dict[str, list[int]] = {}
    for i, tok in enumerate(body_tokens):
        if tok in needed:
            pos_lists.setdefault(tok, []).append(i)
    if len(pos_lists) < 2:
        return 0.0
    bonus = 0.0
    for idx in range(len(query_terms) - 1):
        ta = query_terms[idx]
        tb = query_terms[idx + 1]
        if ta == tb:
            continue
        pa = pos_lists.get(ta)
        pb = pos_lists.get(tb)
        if not pa or not pb:
            continue
        md = min_span_two_pointers(pa, pb)
        if md is not None and 1 <= md <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(md)
    return bonus


def jaccard_meets_threshold(
    vocab_a: frozenset[str],
    vocab_b: frozenset[str],
    threshold: float = DEDUP_JACCARD_THRESHOLD,
) -> bool:
    """带集合基数比值上界剪枝 (min_l / max_l < threshold) 的 O(min(|A|, |B|)) 精确 Jaccard 阈值判定。"""
    la = len(vocab_a)
    lb = len(vocab_b)
    if la == 0 and lb == 0:
        return 1.0 >= threshold
    if la == 0 or lb == 0:
        return False
    if la <= lb:
        min_l, max_l = la, lb
        smaller, larger = vocab_a, vocab_b
    else:
        min_l, max_l = lb, la
        smaller, larger = vocab_b, vocab_a

    # 数学上界：|A ∩ B| / |A ∪ B| <= min_l / max_l
    if (min_l / max_l) + 1e-12 < threshold:
        return False

    inter = sum(1 for tok in smaller if tok in larger)
    union = la + lb - inter
    if union == 0:
        return False
    return (inter / union) >= threshold


def jaccard_similarity_from_texts(title_a: str, body_a: str, title_b: str, body_b: str) -> float:
    set_a = frozenset(tokenize_text(title_a)) | frozenset(tokenize_text(body_a))
    set_b = frozenset(tokenize_text(title_b)) | frozenset(tokenize_text(body_b))
    if not set_a and not set_b:
        return 1.0
    if not set_a or not set_b:
        return 0.0
    if len(set_a) <= len(set_b):
        inter = sum(1 for t in set_a if t in set_b)
    else:
        inter = sum(1 for t in set_b if t in set_a)
    union = len(set_a) + len(set_b) - inter
    return inter / union if union else 0.0


class CompactDocNode:
    """紧凑内存文档索引节点：使用 __slots__ 且仅存前 140 字符 snippet，绝不常驻大体积原始全文 body！"""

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
        "status",
        "quarantined",
        "updated_at",
        "title_tf",
        "body_tf",
        "body_pos",
        "vocab",
        "all_terms",
        "external_refs",
        "internal_refs",
        "valid_citation_count",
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
        status: str,
        quarantined: int,
        updated_at: int,
        raw_citations: set[str] | None = None,
    ) -> None:
        self.doc_id = doc_id
        self.category = category
        self.regulation_code = regulation_code
        self.canon_reg = canonicalize_regulation_code(regulation_code)
        self.clearance_level = int(clearance_level)
        self.risk_weight = int(risk_weight)
        self.custom_tag = custom_tag
        self.title = title
        self.snippet = body[:140]
        self.status = status
        self.quarantined = int(quarantined)
        self.updated_at = int(updated_at)

        t_tokens = tokenize_text(title)
        b_tokens = tokenize_text(body)

        t_tf: dict[str, int] = {}
        for tok in t_tokens:
            c = t_tf.get(tok, 0)
            if c < 5:
                t_tf[tok] = c + 1
        self.title_tf = t_tf

        b_tf: dict[str, int] = {}
        b_pos_tmp: dict[str, list[int]] = {}
        for idx, tok in enumerate(b_tokens):
            c = b_tf.get(tok, 0)
            if c < 12:
                b_tf[tok] = c + 1
            b_pos_tmp.setdefault(tok, []).append(idx)
        self.body_tf = b_tf
        self.body_pos: dict[str, tuple[int, ...]] = {
            tok: tuple(plist) for tok, plist in b_pos_tmp.items()
        }

        v_set = frozenset(t_tf.keys()) | frozenset(b_tf.keys())
        self.vocab = v_set
        self.all_terms = v_set

        ext_refs: set[str] = set()
        int_refs: set[str] = set()
        if raw_citations:
            for ref in raw_citations:
                r = ref.strip()
                if not r or r == doc_id:
                    continue
                if r.startswith("doc_"):
                    int_refs.add(r)
                else:
                    ext_refs.add(r)
        self.external_refs = ext_refs
        self.internal_refs = int_refs
        self.valid_citation_count = len(ext_refs)

    @property
    def is_searchable(self) -> bool:
        return self.status == "ACTIVE" and self.quarantined == 0


class TenantDocIndex:
    """单租户增量内存倒排索引 + 双向引用图 reverse_dependents 局部传播器。"""

    __slots__ = ("tenant_id", "docs", "postings", "active_doc_ids", "reverse_dependents")

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.docs: dict[str, CompactDocNode] = {}
        # term -> set of searchable doc_ids
        self.postings: dict[str, set[str]] = {}
        # searchable doc_ids (ACTIVE and quarantined == 0)
        self.active_doc_ids: set[str] = set()
        # ref_doc_id (doc_*) -> set of citing doc_ids whose internal_refs contains ref_doc_id
        self.reverse_dependents: dict[str, set[str]] = {}

    def _is_ref_valid_source(self, ref_doc_id: str) -> bool:
        node = self.docs.get(ref_doc_id)
        return node is not None and node.status == "ACTIVE" and node.quarantined == 0

    def _recompute_node_citations(self, node: CompactDocNode) -> None:
        cnt = len(node.external_refs)
        for iref in node.internal_refs:
            if self._is_ref_valid_source(iref):
                cnt += 1
        node.valid_citation_count = cnt

    def _attach_postings(self, node: CompactDocNode) -> None:
        if node.is_searchable:
            did = node.doc_id
            self.active_doc_ids.add(did)
            for term in node.all_terms:
                bucket = self.postings.get(term)
                if bucket is None:
                    self.postings[term] = {did}
                else:
                    bucket.add(did)

    def _detach_postings(self, node: CompactDocNode) -> None:
        did = node.doc_id
        if did in self.active_doc_ids:
            self.active_doc_ids.discard(did)
            for term in node.all_terms:
                bucket = self.postings.get(term)
                if bucket is not None:
                    bucket.discard(did)
                    if not bucket:
                        del self.postings[term]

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
        status: str,
        quarantined: int,
        updated_at: int,
        added_citations: list[str] | set[str],
    ) -> None:
        """O(len(doc) + deg) 单篇原地增量更新倒排表与双向引用图，绝不重扫整租户表！"""
        old_node = self.docs.get(doc_id)
        was_valid_src = old_node is not None and old_node.is_searchable

        merged_citations: set[str] = set()
        if old_node is not None:
            self._detach_postings(old_node)
            merged_citations.update(old_node.external_refs)
            merged_citations.update(old_node.internal_refs)
            for old_iref in old_node.internal_refs:
                dep_set = self.reverse_dependents.get(old_iref)
                if dep_set is not None:
                    dep_set.discard(doc_id)
                    if not dep_set:
                        del self.reverse_dependents[old_iref]

        for c in added_citations:
            cs = str(c or "").strip()
            if cs and cs != doc_id:
                merged_citations.add(cs)

        new_node = CompactDocNode(
            doc_id=doc_id,
            category=category,
            regulation_code=regulation_code,
            clearance_level=clearance_level,
            risk_weight=risk_weight,
            custom_tag=custom_tag,
            title=title,
            body=body,
            status=status,
            quarantined=quarantined,
            updated_at=updated_at,
            raw_citations=merged_citations,
        )
        self.docs[doc_id] = new_node
        for iref in new_node.internal_refs:
            self.reverse_dependents.setdefault(iref, set()).add(doc_id)

        self._recompute_node_citations(new_node)
        self._attach_postings(new_node)

        now_valid_src = new_node.is_searchable
        if was_valid_src != now_valid_src:
            self._propagate_source_flip(doc_id, delta=1 if now_valid_src else -1)

    def apply_status_or_quarantine_flip(
        self,
        doc_id: str,
        *,
        status: str | None = None,
        quarantined: int | None = None,
        updated_at: int,
    ) -> None:
        """O(|terms_in_doc| + deg(reverse_dependents)) 单篇状态翻转与反向引用计数增量传播。"""
        node = self.docs.get(doc_id)
        if node is None:
            return
        was_valid_src = node.is_searchable
        self._detach_postings(node)

        if status is not None:
            node.status = status
        if quarantined is not None:
            node.quarantined = int(quarantined)
        node.updated_at = int(updated_at)

        self._attach_postings(node)
        now_valid_src = node.is_searchable
        if was_valid_src != now_valid_src:
            self._propagate_source_flip(doc_id, delta=1 if now_valid_src else -1)

    def _propagate_source_flip(self, src_doc_id: str, delta: int) -> None:
        """利用 reverse_dependents 在 O(deg) 内精确增减所有依赖该内部源文档的 citation_count。"""
        dependents = self.reverse_dependents.get(src_doc_id)
        if not dependents:
            return
        for dep_doc_id in dependents:
            dep_node = self.docs.get(dep_doc_id)
            if dep_node is not None:
                dep_node.valid_citation_count = max(0, dep_node.valid_citation_count + delta)


class _DocIndexManager:
    """有界 LRU 多租户增量文档索引注册表。"""

    def __init__(self, max_tenants: int = 64) -> None:
        self._max_tenants = max_tenants
        self._lock = threading.Lock()
        self._store: OrderedDict[tuple[str, str], TenantDocIndex] = OrderedDict()

    def get_if_loaded(self, norm_db: str, tenant_id: str) -> TenantDocIndex | None:
        key = (norm_db, tenant_id)
        with self._lock:
            idx = self._store.get(key)
            if idx is not None:
                self._store.move_to_end(key)
            return idx

    def get_or_load(self, db_path: str, tenant_id: str) -> TenantDocIndex:
        norm_db = str(pathlib.Path(db_path).resolve())
        key = (norm_db, tenant_id)
        idx = self.get_if_loaded(norm_db, tenant_id)
        if idx is not None:
            return idx

        doc_lock = REGISTRY.get_tenant_doc_lock(norm_db, tenant_id)
        with doc_lock:
            idx = self.get_if_loaded(norm_db, tenant_id)
            if idx is not None:
                return idx
            built = self._load_tenant_index_from_db(norm_db, tenant_id)
            with self._lock:
                self._store[key] = built
                self._store.move_to_end(key)
                while len(self._store) > self._max_tenants:
                    self._store.popitem(last=False)
            return built

    def _load_tenant_index_from_db(self, norm_db: str, tenant_id: str) -> TenantDocIndex:
        idx = TenantDocIndex(tenant_id)
        with borrow_connection(norm_db) as conn:
            c_rows = conn.execute(
                "SELECT doc_id, cited_by_ref FROM doc_citations WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchall()
            cites_by_doc: dict[str, set[str]] = {}
            for cr in c_rows:
                did = str(cr["doc_id"])
                ref = str(cr["cited_by_ref"] or "").strip()
                if ref and ref != did:
                    cites_by_doc.setdefault(did, set()).add(ref)

            cur = conn.execute(
                "SELECT doc_id, category, regulation_code, clearance_level, risk_weight, "
                "custom_tag, title, body, status, quarantined, updated_at "
                "FROM compliance_docs WHERE tenant_id = ?",
                (tenant_id,),
            )
            while True:
                batch = cur.fetchmany(256)
                if not batch:
                    break
                for r in batch:
                    did = str(r["doc_id"])
                    node = CompactDocNode(
                        doc_id=did,
                        category=str(r["category"]),
                        regulation_code=str(r["regulation_code"]),
                        clearance_level=int(r["clearance_level"]),
                        risk_weight=int(r["risk_weight"]),
                        custom_tag=str(r["custom_tag"]),
                        title=str(r["title"]),
                        body=str(r["body"]),
                        status=str(r["status"]),
                        quarantined=int(r["quarantined"]),
                        updated_at=int(r["updated_at"]),
                        raw_citations=cites_by_doc.get(did),
                    )
                    idx.docs[did] = node
                    for iref in node.internal_refs:
                        idx.reverse_dependents.setdefault(iref, set()).add(did)
                    idx._attach_postings(node)

        for node in idx.docs.values():
            idx._recompute_node_citations(node)

        return idx


DOC_INDEX_MANAGER = _DocIndexManager(max_tenants=64)
