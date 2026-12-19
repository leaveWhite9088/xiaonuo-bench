# -*- coding: utf-8 -*-
"""合规文本分词、紧凑单篇增量倒排索引、反向引用传播、双指针词距与 Jaccard 去重模块。"""
from __future__ import annotations

from collections import Counter
import re
from typing import Any

from .config import DEDUP_JACCARD_THRESHOLD, PROXIMITY_MAX_SPAN
from .db import borrow_connection
from .legacy_compat import canonicalize_regulation_code
from .state import get_tenant_state

TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_NON_TOKEN_RE = re.compile(r"[^a-zA-Z0-9_]+")


def tokenize_text(text: str) -> list[str]:
    if not text:
        return []
    cleaned = _NON_TOKEN_RE.sub(" ", text).lower()
    return TOKEN_RE.findall(cleaned)


def compute_proximity_from_positions(
    pos_a: tuple[int, ...],
    pos_b: tuple[int, ...],
) -> int | None:
    """双指针 O(|pos_a| + |pos_b|) 计算两有序下标序列的最小非零距离，命中 min_dist == 1 立即早停。"""
    if not pos_a or not pos_b:
        return None
    i = 0
    j = 0
    la = len(pos_a)
    lb = len(pos_b)
    min_dist: int | None = None
    while i < la and j < lb:
        pa = pos_a[i]
        pb = pos_b[j]
        diff = pa - pb
        if diff < 0:
            dist = -diff
            i += 1
        elif diff > 0:
            dist = diff
            j += 1
        else:
            # 同一位置不计入（原版要求 dist >= 1）
            i += 1
            continue
        if dist == 1:
            return 1
        if min_dist is None or dist < min_dist:
            min_dist = dist
    return min_dist


def compute_phrase_proximity_bonus_positions(
    body_positions: dict[int, tuple[int, ...]],
    query_term_ids: list[int],
) -> float:
    """基于预建紧凑词位置倒排的双指针邻近度加分（含 min_dist == 1 早停）。"""
    if len(query_term_ids) < 2 or not body_positions:
        return 0.0
    bonus = 0.0
    for idx in range(len(query_term_ids) - 1):
        tid_a = query_term_ids[idx]
        tid_b = query_term_ids[idx + 1]
        if tid_a == tid_b:
            continue
        pos_a = body_positions.get(tid_a)
        pos_b = body_positions.get(tid_b)
        if not pos_a or not pos_b:
            continue
        min_dist = compute_proximity_from_positions(pos_a, pos_b)
        if min_dist is not None and 1 <= min_dist <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(min_dist)
    return bonus


def compute_phrase_proximity_bonus(body_tokens: list[str], query_terms: list[str]) -> float:
    """兼容接口：计算相邻查询词对在正文词序列中的最小距离邻近度加分。"""
    if len(query_terms) < 2 or not body_tokens:
        return 0.0
    needed = set(query_terms)
    pos_map: dict[str, list[int]] = {}
    for pos, tok in enumerate(body_tokens):
        if tok in needed:
            pos_map.setdefault(tok, []).append(pos)
    bonus = 0.0
    for idx in range(len(query_terms) - 1):
        term_a = query_terms[idx]
        term_b = query_terms[idx + 1]
        if term_a == term_b:
            continue
        pa = pos_map.get(term_a)
        pb = pos_map.get(term_b)
        if not pa or not pb:
            continue
        min_dist = compute_proximity_from_positions(tuple(pa), tuple(pb))
        if min_dist is not None and 1 <= min_dist <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(min_dist)
    return bonus


def jaccard_similarity_from_sets(set_a: frozenset[int], set_b: frozenset[int]) -> float:
    """带集合大小比值剪枝（min_l / max_l < 0.70）的 O(min(|A|, |B|)) Jaccard 相似度。"""
    la = len(set_a)
    lb = len(set_b)
    if la == 0 and lb == 0:
        return 1.0
    if la == 0 or lb == 0:
        return 0.0
    if la <= lb:
        min_l, max_l = la, lb
        small, large = set_a, set_b
    else:
        min_l, max_l = lb, la
        small, large = set_b, set_a
    if (min_l / max_l) < DEDUP_JACCARD_THRESHOLD:
        return 0.0
    inter = 0
    for x in small:
        if x in large:
            inter += 1
    union = la + lb - inter
    if union == 0:
        return 0.0
    return inter / union


def jaccard_similarity_from_texts(title_a: str, body_a: str, title_b: str, body_b: str) -> float:
    set_a = frozenset(tokenize_text(title_a) + tokenize_text(body_a))
    set_b = frozenset(tokenize_text(title_b) + tokenize_text(body_b))
    la, lb = len(set_a), len(set_b)
    if la == 0 and lb == 0:
        return 1.0
    if la == 0 or lb == 0:
        return 0.0
    min_l, max_l = (la, lb) if la <= lb else (lb, la)
    if (min_l / max_l) < DEDUP_JACCARD_THRESHOLD:
        return 0.0
    inter = len(set_a & set_b)
    return inter / (la + lb - inter)


class CompactDocEntry:
    """紧凑常驻内存文档索引条目（__slots__，绝不保留完整原始 body 正文）。"""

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
        "status",
        "quarantined",
        "title_tf",
        "body_tf",
        "body_positions",
        "term_ids",
        "token_set",
        "external_cite_count",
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
        snippet: str,
        updated_at: int,
        status: str,
        quarantined: int,
        title_tf: dict[int, int],
        body_tf: dict[int, int],
        body_positions: dict[int, tuple[int, ...]],
        term_ids: frozenset[int],
        token_set: frozenset[int],
        external_cite_count: int,
        internal_refs: frozenset[str],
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
        self.updated_at = updated_at
        self.status = status
        self.quarantined = quarantined
        self.title_tf = title_tf
        self.body_tf = body_tf
        self.body_positions = body_positions
        self.term_ids = term_ids
        self.token_set = token_set
        self.external_cite_count = external_cite_count
        self.internal_refs = internal_refs
        self.valid_citation_count = external_cite_count

    @property
    def is_live(self) -> bool:
        return self.status == "ACTIVE" and self.quarantined == 0


class TenantDocIndex:
    """租户级紧凑单篇增量倒排索引与反向引用传播图（reverse_dependents）。"""

    __slots__ = (
        "term_to_id",
        "docs",
        "active_doc_ids",
        "postings",
        "reverse_dependents",
    )

    def __init__(self) -> None:
        self.term_to_id: dict[str, int] = {}
        self.docs: dict[str, CompactDocEntry] = {}
        self.active_doc_ids: set[str] = set()
        self.postings: dict[int, set[str]] = {}
        # ref_doc_id -> {doc_ids whose internal_refs contain ref_doc_id}
        self.reverse_dependents: dict[str, set[str]] = {}

    def intern(self, term: str) -> int:
        tid = self.term_to_id.get(term)
        if tid is None:
            tid = len(self.term_to_id) + 1
            self.term_to_id[term] = tid
        return tid

    def lookup_term_id(self, term: str) -> int | None:
        return self.term_to_id.get(term)

    def _add_to_postings(self, entry: CompactDocEntry) -> None:
        did = entry.doc_id
        self.active_doc_ids.add(did)
        postings = self.postings
        for tid in entry.term_ids:
            bucket = postings.get(tid)
            if bucket is None:
                postings[tid] = {did}
            else:
                bucket.add(did)

    def _remove_from_postings(self, entry: CompactDocEntry) -> None:
        did = entry.doc_id
        self.active_doc_ids.discard(did)
        postings = self.postings
        for tid in entry.term_ids:
            bucket = postings.get(tid)
            if bucket is not None:
                bucket.discard(did)
                if not bucket:
                    del postings[tid]

    def _is_valid_source(self, ref_doc_id: str) -> bool:
        src = self.docs.get(ref_doc_id)
        return src is not None and src.is_live

    def _recompute_entry_citations(self, entry: CompactDocEntry) -> None:
        valid = entry.external_cite_count
        for ref_id in entry.internal_refs:
            if self._is_valid_source(ref_id):
                valid += 1
        entry.valid_citation_count = valid

    def _propagate_source_live_delta(self, source_doc_id: str, delta: int) -> None:
        if delta == 0:
            return
        dependents = self.reverse_dependents.get(source_doc_id)
        if not dependents:
            return
        docs = self.docs
        for dep_id in dependents:
            dep_entry = docs.get(dep_id)
            if dep_entry is not None:
                dep_entry.valid_citation_count += delta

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
        updated_at: int,
        status: str,
        quarantined: int,
        raw_refs: set[str],
    ) -> CompactDocEntry:
        title_tokens = tokenize_text(title)
        body_tokens = tokenize_text(body)

        title_tf_raw = Counter(title_tokens)
        body_tf_raw = Counter(body_tokens)

        title_tf: dict[int, int] = {}
        body_tf: dict[int, int] = {}
        all_tids: set[int] = set()

        for tok, cnt in title_tf_raw.items():
            tid = self.intern(tok)
            title_tf[tid] = 5 if cnt > 5 else cnt
            all_tids.add(tid)

        for tok, cnt in body_tf_raw.items():
            tid = self.intern(tok)
            body_tf[tid] = 12 if cnt > 12 else cnt
            all_tids.add(tid)

        # 仅对正文中出现的词构建有序下标元组，绝不保存原始 body 字符串
        pos_builder: dict[int, list[int]] = {}
        term_to_id = self.term_to_id
        for pos, tok in enumerate(body_tokens):
            tid = term_to_id[tok]
            lst = pos_builder.get(tid)
            if lst is None:
                pos_builder[tid] = [pos]
            else:
                lst.append(pos)
        body_positions = {tid: tuple(lst) for tid, lst in pos_builder.items()}

        ext_cnt = 0
        int_refs: set[str] = set()
        for ref in raw_refs:
            if not ref or ref == doc_id:
                continue
            if ref.startswith("doc_"):
                int_refs.add(ref)
            else:
                ext_cnt += 1

        frozen_tids = frozenset(all_tids)
        return CompactDocEntry(
            doc_id=doc_id,
            category=category,
            regulation_code=regulation_code,
            clearance_level=clearance_level,
            risk_weight=risk_weight,
            custom_tag=custom_tag,
            title=title,
            snippet=body[:140],
            updated_at=updated_at,
            status=status,
            quarantined=quarantined,
            title_tf=title_tf,
            body_tf=body_tf,
            body_positions=body_positions,
            term_ids=frozen_tids,
            token_set=frozen_tids,
            external_cite_count=ext_cnt,
            internal_refs=frozenset(int_refs),
        )

    def put_entry_incremental(self, entry: CompactDocEntry) -> None:
        """单篇文档增量写入/修订，O(|tokens| + deg) 更新倒排索引与反向引用计数。"""
        did = entry.doc_id
        old_entry = self.docs.get(did)
        was_live = old_entry.is_live if old_entry is not None else False

        if old_entry is not None:
            if was_live:
                self._remove_from_postings(old_entry)
            for old_ref in old_entry.internal_refs:
                if old_ref not in entry.internal_refs:
                    deps = self.reverse_dependents.get(old_ref)
                    if deps is not None:
                        deps.discard(did)
                        if not deps:
                            del self.reverse_dependents[old_ref]

        self.docs[did] = entry
        for ref_id in entry.internal_refs:
            deps = self.reverse_dependents.get(ref_id)
            if deps is None:
                self.reverse_dependents[ref_id] = {did}
            else:
                deps.add(did)

        self._recompute_entry_citations(entry)
        now_live = entry.is_live
        if now_live:
            self._add_to_postings(entry)

        if was_live != now_live:
            self._propagate_source_live_delta(did, 1 if now_live else -1)

    def update_state_incremental(
        self,
        doc_id: str,
        *,
        status: str | None = None,
        quarantined: int | None = None,
        updated_at: int | None = None,
    ) -> bool:
        """仅更新单篇文档状态或隔离标记，O(|tokens| + deg) 增量维护倒排与反向引用计数。"""
        entry = self.docs.get(doc_id)
        if entry is None:
            return False
        was_live = entry.is_live
        if status is not None:
            entry.status = status
        if quarantined is not None:
            entry.quarantined = quarantined
        if updated_at is not None:
            entry.updated_at = updated_at
        now_live = entry.is_live
        if was_live and not now_live:
            self._remove_from_postings(entry)
            self._propagate_source_live_delta(doc_id, -1)
        elif not was_live and now_live:
            self._add_to_postings(entry)
            self._propagate_source_live_delta(doc_id, 1)
        return True


def _build_tenant_doc_index(db_path: str, tenant_id: str) -> TenantDocIndex:
    idx = TenantDocIndex()
    with borrow_connection(db_path) as conn:
        doc_rows = conn.execute(
            "SELECT doc_id, category, regulation_code, clearance_level, risk_weight, "
            "custom_tag, title, body, status, quarantined, updated_at "
            "FROM compliance_docs WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        cite_rows = conn.execute(
            "SELECT doc_id, cited_by_ref FROM doc_citations WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()

    refs_by_doc: dict[str, set[str]] = {}
    for cr in cite_rows:
        ref = str(cr["cited_by_ref"] or "").strip()
        if ref:
            refs_by_doc.setdefault(cr["doc_id"], set()).add(ref)

    for r in doc_rows:
        did = r["doc_id"]
        entry = idx.build_entry(
            doc_id=did,
            category=r["category"],
            regulation_code=r["regulation_code"],
            clearance_level=int(r["clearance_level"]),
            risk_weight=int(r["risk_weight"]),
            custom_tag=r["custom_tag"],
            title=r["title"],
            body=r["body"],
            updated_at=int(r["updated_at"]),
            status=r["status"],
            quarantined=int(r["quarantined"]),
            raw_refs=refs_by_doc.get(did, set()),
        )
        idx.docs[did] = entry
        for ref_id in entry.internal_refs:
            idx.reverse_dependents.setdefault(ref_id, set()).add(did)
        if entry.is_live:
            idx._add_to_postings(entry)

    # 一次性精确计算所有文档初始有效引用计数
    for entry in idx.docs.values():
        idx._recompute_entry_citations(entry)
    return idx


def get_tenant_doc_index(db_path: str, tenant_id: str) -> TenantDocIndex:
    ts = get_tenant_state(db_path, tenant_id)
    idx = ts.doc_index
    if idx is not None:
        return idx
    with ts.doc_lock:
        if ts.doc_index is None:
            ts.doc_index = _build_tenant_doc_index(db_path, tenant_id)
        return ts.doc_index


def notify_doc_upserted(
    db_path: str,
    tenant_id: str,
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
    status: str,
    quarantined: int,
    added_citations: list[str],
) -> None:
    """在 doc_upsert 事务提交后做单篇增量更新与反向引用局部传播（不重查整表）。"""
    ts = get_tenant_state(db_path, tenant_id)
    with ts.doc_lock:
        idx: TenantDocIndex | None = ts.doc_index
        if idx is None:
            # 尚未构建索引，首次读时会直接包含最新提交数据
            ts.doc_epoch += 1
            return
        old_entry = idx.docs.get(doc_id)
        if old_entry is not None and not added_citations:
            # 保留原有引用集合
            raw_refs: set[str] = set(old_entry.internal_refs)
            # 外部引用计数直接沿用
            new_entry = idx.build_entry(
                doc_id=doc_id,
                category=category,
                regulation_code=regulation_code,
                clearance_level=clearance_level,
                risk_weight=risk_weight,
                custom_tag=custom_tag,
                title=title,
                body=body,
                updated_at=updated_at,
                status=status,
                quarantined=quarantined,
                raw_refs=raw_refs,
            )
            new_entry.external_cite_count = old_entry.external_cite_count
        else:
            # 仅针对该单篇文档读取唯一引用集合（O(citations_of_doc)，绝不整表扫描）
            with borrow_connection(db_path) as conn:
                c_rows = conn.execute(
                    "SELECT DISTINCT cited_by_ref FROM doc_citations WHERE tenant_id = ? AND doc_id = ?",
                    (tenant_id, doc_id),
                ).fetchall()
            raw_refs = {str(r["cited_by_ref"] or "").strip() for r in c_rows if r["cited_by_ref"]}
            new_entry = idx.build_entry(
                doc_id=doc_id,
                category=category,
                regulation_code=regulation_code,
                clearance_level=clearance_level,
                risk_weight=risk_weight,
                custom_tag=custom_tag,
                title=title,
                body=body,
                updated_at=updated_at,
                status=status,
                quarantined=quarantined,
                raw_refs=raw_refs,
            )
        idx.put_entry_incremental(new_entry)
        ts.doc_epoch += 1


def notify_doc_state_changed(
    db_path: str,
    tenant_id: str,
    *,
    doc_id: str,
    status: str | None = None,
    quarantined: int | None = None,
    updated_at: int | None = None,
) -> None:
    """在 retire / quarantine 事务提交后做单篇状态切换与 O(deg) 反向引用局部传播。"""
    ts = get_tenant_state(db_path, tenant_id)
    with ts.doc_lock:
        idx: TenantDocIndex | None = ts.doc_index
        if idx is not None:
            idx.update_state_incremental(
                doc_id,
                status=status,
                quarantined=quarantined,
                updated_at=updated_at,
            )
        ts.doc_epoch += 1
