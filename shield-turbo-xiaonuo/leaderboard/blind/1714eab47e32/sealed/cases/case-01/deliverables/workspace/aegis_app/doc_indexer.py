# -*- coding: utf-8 -*-
"""合规文本分词、双指针词距邻近度、紧凑增量倒排索引与双向引用图模块。"""
from __future__ import annotations

from collections import Counter
import re
from typing import Any

from .config import DEDUP_JACCARD_THRESHOLD, PROXIMITY_MAX_SPAN
from .db import get_db_connection
from .legacy_compat import canonicalize_regulation_code
from .runtime import get_tenant_runtime

TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")


def tokenize_text(text: str) -> list[str]:
    if not text:
        return []
    return TOKEN_RE.findall(text.lower())


def _build_positions(tokens: list[str]) -> dict[str, tuple[int, ...]]:
    pos_lists: dict[str, list[int]] = {}
    for idx, tok in enumerate(tokens):
        lst = pos_lists.get(tok)
        if lst is None:
            pos_lists[tok] = [idx]
        else:
            lst.append(idx)
    return {k: tuple(v) for k, v in pos_lists.items()}


def compute_phrase_proximity_bonus_from_positions(
    body_positions: dict[str, tuple[int, ...]],
    query_terms: list[str],
) -> float:
    """基于有序词位元组的双指针 O(Pa + Pb) 邻近度加分（min_dist == 1 立即早停）。"""
    if len(query_terms) < 2 or not body_positions:
        return 0.0

    bonus = 0.0
    for idx in range(len(query_terms) - 1):
        term_a = query_terms[idx]
        term_b = query_terms[idx + 1]
        if term_a == term_b:
            continue
        pos_a = body_positions.get(term_a)
        pos_b = body_positions.get(term_b)
        if not pos_a or not pos_b:
            continue

        i = 0
        j = 0
        la = len(pos_a)
        lb = len(pos_b)
        min_dist = PROXIMITY_MAX_SPAN + 1

        while i < la and j < lb:
            pa = pos_a[i]
            pb = pos_b[j]
            if pa < pb:
                dist = pb - pa
                i += 1
            elif pb < pa:
                dist = pa - pb
                j += 1
            else:
                i += 1
                j += 1
                continue
            if dist < min_dist:
                min_dist = dist
                if min_dist == 1:
                    break

        if 1 <= min_dist <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(min_dist)
    return bonus


def compute_phrase_proximity_bonus(body_tokens: list[str], query_terms: list[str]) -> float:
    """兼容接口：计算相邻查询词对在正文词序列中的最小距离邻近度加分。"""
    if len(query_terms) < 2 or not body_tokens:
        return 0.0
    return compute_phrase_proximity_bonus_from_positions(_build_positions(body_tokens), query_terms)


def jaccard_similarity_from_id_sets(
    set_a: frozenset[int],
    set_b: frozenset[int],
    *,
    threshold: float = DEDUP_JACCARD_THRESHOLD,
) -> float:
    """带集合大小比值 O(1) 剪枝的整数词项集合 Jaccard 相似度计算。"""
    la = len(set_a)
    lb = len(set_b)
    if la == 0 and lb == 0:
        return 1.0
    if la == 0 or lb == 0:
        return 0.0
    min_l = la if la < lb else lb
    max_l = lb if la < lb else la
    if (min_l / max_l) < threshold:
        return 0.0
    small, large = (set_a, set_b) if la <= lb else (set_b, set_a)
    inter = 0
    for tid in small:
        if tid in large:
            inter += 1
    union = la + lb - inter
    return (inter / union) if union > 0 else 0.0


def jaccard_similarity_from_texts(title_a: str, body_a: str, title_b: str, body_b: str) -> float:
    set_a = set(tokenize_text(title_a))
    set_a.update(tokenize_text(body_a))
    set_b = set(tokenize_text(title_b))
    set_b.update(tokenize_text(body_b))
    if not set_a and not set_b:
        return 1.0
    la, lb = len(set_a), len(set_b)
    if la == 0 or lb == 0:
        return 0.0
    inter = len(set_a & set_b)
    union = la + lb - inter
    return inter / union if union > 0 else 0.0


class CompactDocEntry:
    """紧凑文档索引节点（__slots__，绝不常驻大体积原始正文 body）。"""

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
        "body_positions",
        "uniq_token_ids",
        "raw_citations",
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
        snippet: str,
        status: str,
        quarantined: int,
        updated_at: int,
        title_tf: dict[str, int],
        body_tf: dict[str, int],
        body_positions: dict[str, tuple[int, ...]],
        uniq_token_ids: frozenset[int],
        raw_citations: frozenset[str],
        citation_count: int = 0,
    ) -> None:
        self.doc_id = doc_id
        self.category = category
        self.regulation_code = regulation_code
        self.canon_reg = canonicalize_regulation_code(regulation_code)
        self.clearance_level = clearance_level
        self.risk_weight = risk_weight
        self.custom_tag = custom_tag
        self.title = title
        self.snippet = snippet
        self.status = status
        self.quarantined = quarantined
        self.updated_at = updated_at
        self.title_tf = title_tf
        self.body_tf = body_tf
        self.body_positions = body_positions
        self.uniq_token_ids = uniq_token_ids
        self.raw_citations = raw_citations
        self.citation_count = citation_count

    def is_live(self) -> bool:
        return self.status == "ACTIVE" and self.quarantined == 0


class TenantDocIndex:
    """单租户增量倒排索引与双向内部引用传播图。"""

    __slots__ = (
        "tenant_id",
        "vocab",
        "docs",
        "active_doc_ids",
        "postings",
        "reverse_dependents",
    )

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.vocab: dict[str, int] = {}
        self.docs: dict[str, CompactDocEntry] = {}
        self.active_doc_ids: set[str] = set()
        self.postings: dict[str, set[str]] = {}
        self.reverse_dependents: dict[str, set[str]] = {}

    def _intern_tokens(self, tokens: set[str]) -> frozenset[int]:
        vocab = self.vocab
        ids: list[int] = []
        for t in tokens:
            tid = vocab.get(t)
            if tid is None:
                tid = len(vocab) + 1
                vocab[t] = tid
            ids.append(tid)
        return frozenset(ids)

    def _is_ref_valid(self, ref: str) -> bool:
        if ref.startswith("doc_"):
            src = self.docs.get(ref)
            return src is not None and src.is_live()
        return True

    def _compute_citation_count(self, raw_citations: frozenset[str]) -> int:
        cnt = 0
        for ref in raw_citations:
            if self._is_ref_valid(ref):
                cnt += 1
        return cnt

    def _add_to_postings(self, entry: CompactDocEntry) -> None:
        if not entry.is_live():
            return
        did = entry.doc_id
        self.active_doc_ids.add(did)
        postings = self.postings
        for tok in entry.title_tf:
            s = postings.get(tok)
            if s is None:
                postings[tok] = {did}
            else:
                s.add(did)
        for tok in entry.body_tf:
            if tok not in entry.title_tf:
                s = postings.get(tok)
                if s is None:
                    postings[tok] = {did}
                else:
                    s.add(did)

    def _remove_from_postings(self, entry: CompactDocEntry) -> None:
        did = entry.doc_id
        self.active_doc_ids.discard(did)
        postings = self.postings
        for tok in entry.title_tf:
            s = postings.get(tok)
            if s is not None:
                s.discard(did)
                if not s:
                    postings.pop(tok, None)
        for tok in entry.body_tf:
            if tok not in entry.title_tf:
                s = postings.get(tok)
                if s is not None:
                    s.discard(did)
                    if not s:
                        postings.pop(tok, None)

    def _register_reverse_refs(self, doc_id: str, raw_citations: frozenset[str]) -> None:
        rev = self.reverse_dependents
        for ref in raw_citations:
            if ref.startswith("doc_"):
                deps = rev.get(ref)
                if deps is None:
                    rev[ref] = {doc_id}
                else:
                    deps.add(doc_id)

    def _unregister_reverse_refs(self, doc_id: str, raw_citations: frozenset[str]) -> None:
        rev = self.reverse_dependents
        for ref in raw_citations:
            if ref.startswith("doc_"):
                deps = rev.get(ref)
                if deps is not None:
                    deps.discard(doc_id)
                    if not deps:
                        rev.pop(ref, None)

    def _propagate_source_status_change(self, source_doc_id: str, delta: int) -> None:
        """O(deg) 增量传播内部引用源状态翻转对被引用方 citation_count 的影响。"""
        if delta == 0:
            return
        deps = self.reverse_dependents.get(source_doc_id)
        if not deps:
            return
        docs = self.docs
        for dep_id in deps:
            dep_entry = docs.get(dep_id)
            if dep_entry is not None:
                dep_entry.citation_count = max(0, dep_entry.citation_count + delta)

    def build_entry(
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
        raw_citations: frozenset[str],
    ) -> CompactDocEntry:
        t_toks = tokenize_text(title)
        b_toks = tokenize_text(body)
        t_tf = dict(Counter(t_toks))
        b_tf = dict(Counter(b_toks))
        b_pos = _build_positions(b_toks)
        all_toks = set(t_tf.keys())
        all_toks.update(b_tf.keys())
        uniq_ids = self._intern_tokens(all_toks)
        return CompactDocEntry(
            doc_id=doc_id,
            category=category,
            regulation_code=regulation_code,
            clearance_level=clearance_level,
            risk_weight=risk_weight,
            custom_tag=custom_tag,
            title=title,
            snippet=body[:140],
            status=status,
            quarantined=quarantined,
            updated_at=updated_at,
            title_tf=t_tf,
            body_tf=b_tf,
            body_positions=b_pos,
            uniq_token_ids=uniq_ids,
            raw_citations=raw_citations,
            citation_count=0,
        )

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
        added_citations: list[str] | None = None,
    ) -> None:
        old_entry = self.docs.get(doc_id)
        was_live = old_entry.is_live() if old_entry is not None else False

        merged_cites = set(old_entry.raw_citations) if old_entry is not None else set()
        if added_citations:
            for c in added_citations:
                ref = str(c or "").strip()
                if ref and ref != doc_id:
                    merged_cites.add(ref)
        new_cites = frozenset(merged_cites)

        if old_entry is not None:
            if was_live:
                self._remove_from_postings(old_entry)
            self._unregister_reverse_refs(doc_id, old_entry.raw_citations)

        new_entry = self.build_entry(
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
            raw_citations=new_cites,
        )
        self.docs[doc_id] = new_entry
        self._register_reverse_refs(doc_id, new_cites)
        new_entry.citation_count = self._compute_citation_count(new_cites)
        if new_entry.is_live():
            self._add_to_postings(new_entry)

        now_live = new_entry.is_live()
        if not was_live and now_live:
            self._propagate_source_status_change(doc_id, +1)
        elif was_live and not now_live:
            self._propagate_source_status_change(doc_id, -1)

    def apply_retire(self, doc_id: str, updated_at: int) -> None:
        entry = self.docs.get(doc_id)
        if entry is None:
            return
        was_live = entry.is_live()
        entry.status = "RETIRED"
        entry.updated_at = updated_at
        if was_live:
            self._remove_from_postings(entry)
            self._propagate_source_status_change(doc_id, -1)

    def apply_quarantine(self, doc_id: str, quarantined: bool, updated_at: int) -> None:
        entry = self.docs.get(doc_id)
        if entry is None:
            return
        was_live = entry.is_live()
        entry.quarantined = 1 if quarantined else 0
        entry.updated_at = updated_at
        now_live = entry.is_live()
        if was_live and not now_live:
            self._remove_from_postings(entry)
            self._propagate_source_status_change(doc_id, -1)
        elif not was_live and now_live:
            self._add_to_postings(entry)
            self._propagate_source_status_change(doc_id, +1)


def get_tenant_doc_index(db_path: str, tenant_id: str) -> TenantDocIndex:
    """获取或惰性初始化租户紧凑增量倒排索引（单次流式建库，后续永久增量维护）。"""
    rt = get_tenant_runtime(db_path, tenant_id)
    idx: TenantDocIndex | None = rt.doc_index
    if idx is not None:
        return idx

    with rt.doc_lock:
        idx = rt.doc_index
        if idx is not None:
            return idx

        idx = TenantDocIndex(tenant_id)
        with get_db_connection(db_path) as conn:
            cites_by_doc: dict[str, set[str]] = {}
            for cr in conn.execute(
                "SELECT doc_id, cited_by_ref FROM doc_citations WHERE tenant_id = ?",
                (tenant_id,),
            ):
                did = str(cr["doc_id"])
                ref = str(cr["cited_by_ref"] or "").strip()
                if ref and ref != did:
                    cites_by_doc.setdefault(did, set()).add(ref)

            for r in conn.execute(
                "SELECT doc_id, category, regulation_code, clearance_level, risk_weight, "
                "custom_tag, title, body, status, quarantined, updated_at "
                "FROM compliance_docs WHERE tenant_id = ?",
                (tenant_id,),
            ):
                did = str(r["doc_id"])
                raw_cites = frozenset(cites_by_doc.get(did, ()))
                entry = idx.build_entry(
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
                    raw_citations=raw_cites,
                )
                idx.docs[did] = entry
                idx._register_reverse_refs(did, raw_cites)
                if entry.is_live():
                    idx._add_to_postings(entry)

        # 全部文档节点就位后计算一次初始有效引用计数
        for entry in idx.docs.values():
            entry.citation_count = idx._compute_citation_count(entry.raw_citations)

        rt.doc_index = idx
        return idx
