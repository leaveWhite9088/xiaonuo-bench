# -*- coding: utf-8 -*-
"""合规文本分词、双指针邻近度加分、紧凑增量倒排索引与双向有效引用图模块。"""
from __future__ import annotations

from array import array
from collections import Counter, OrderedDict
import re
from typing import Any

from .config import DEDUP_JACCARD_THRESHOLD, PROXIMITY_MAX_SPAN
from .db import TenantRuntime, get_runtime, pooled_connection
from .legacy_compat import canonicalize_regulation_code

TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")

# 位置 LRU 缓存硬字节预算（按需懒加载，上限 256 KiB，严守低常驻堆内存）
_POS_CACHE_MAX_BYTES = 256 * 1024
_POS_CACHE_MAX_DOC_CHARS = 65536


def tokenize_text(text: str) -> list[str]:
    if not text:
        return []
    return TOKEN_RE.findall(text.lower())


def _min_distance_two_pointers(pos_a: list[int] | array[int], pos_b: list[int] | array[int]) -> int | None:
    """双指针 O(|pos_a| + |pos_b|) 求两个有序下标序列的最小正距离，命中 1 立即早停。"""
    ia = 0
    ib = 0
    la = len(pos_a)
    lb = len(pos_b)
    min_dist: int | None = None
    while ia < la and ib < lb:
        pa = pos_a[ia]
        pb = pos_b[ib]
        if pa == pb:
            ia += 1
            continue
        if pa < pb:
            dist = pb - pa
            ia += 1
        else:
            dist = pa - pb
            ib += 1
        if min_dist is None or dist < min_dist:
            min_dist = dist
            if dist == 1:
                return 1
    return min_dist


def compute_phrase_proximity_bonus(body_tokens: list[str], query_terms: list[str]) -> float:
    """计算相邻查询词对在正文词序列中的最小距离邻近度加分（双指针 + 距离 1 早停）。"""
    if len(query_terms) < 2 or not body_tokens:
        return 0.0

    wanted = set(query_terms)
    pos_map: dict[str, list[int]] = {}
    for idx, tok in enumerate(body_tokens):
        if tok in wanted:
            pos_map.setdefault(tok, []).append(idx)

    bonus = 0.0
    for idx in range(len(query_terms) - 1):
        term_a = query_terms[idx]
        term_b = query_terms[idx + 1]
        if term_a == term_b:
            continue
        pos_a = pos_map.get(term_a)
        pos_b = pos_map.get(term_b)
        if not pos_a or not pos_b:
            continue
        min_dist = _min_distance_two_pointers(pos_a, pos_b)
        if min_dist is not None and 1 <= min_dist <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(min_dist)
    return bonus


def _compute_proximity_from_term_positions(
    pos_map: dict[int, array],
    query_term_ids: list[int],
) -> float:
    if len(query_term_ids) < 2 or not pos_map:
        return 0.0
    bonus = 0.0
    for idx in range(len(query_term_ids) - 1):
        tid_a = query_term_ids[idx]
        tid_b = query_term_ids[idx + 1]
        if tid_a == tid_b:
            continue
        pos_a = pos_map.get(tid_a)
        pos_b = pos_map.get(tid_b)
        if not pos_a or not pos_b:
            continue
        min_dist = _min_distance_two_pointers(pos_a, pos_b)
        if min_dist is not None and 1 <= min_dist <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(min_dist)
    return bonus


def jaccard_similarity_from_sets(set_a: frozenset[int], set_b: frozenset[int], threshold: float = 0.0) -> float:
    """带集合大小比值剪枝的紧凑整数 ID 集合 Jaccard 相似度。"""
    la = len(set_a)
    lb = len(set_b)
    if la == 0 and lb == 0:
        return 1.0
    if la == 0 or lb == 0:
        return 0.0
    if threshold > 0.0:
        min_l = la if la < lb else lb
        max_l = lb if la < lb else la
        if (min_l / max_l) < threshold:
            return 0.0
    if la <= lb:
        inter = len(set_a & set_b)
    else:
        inter = len(set_b & set_a)
    union = la + lb - inter
    if union == 0:
        return 0.0
    return inter / union


def jaccard_similarity_from_texts(title_a: str, body_a: str, title_b: str, body_b: str) -> float:
    set_a = set(tokenize_text(title_a))
    set_a.update(tokenize_text(body_a))
    set_b = set(tokenize_text(title_b))
    set_b.update(tokenize_text(body_b))
    if not set_a and not set_b:
        return 1.0
    if not set_a or not set_b:
        return 0.0
    inter_cnt = len(set_a & set_b) if len(set_a) <= len(set_b) else len(set_b & set_a)
    union_cnt = len(set_a) + len(set_b) - inter_cnt
    if union_cnt == 0:
        return 0.0
    return inter_cnt / union_cnt


class _DocRecord:
    """紧凑文档索引节点（__slots__ 压缩堆内存，绝不常驻原始全文 body）。"""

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
        "title_tf_ids",
        "body_tf_ids",
        "uniq_term_ids",
        "valid_cite_count",
    )

    def __init__(
        self,
        *,
        doc_id: str,
        category: str,
        regulation_code: str,
        canon_reg: str,
        clearance_level: int,
        risk_weight: int,
        custom_tag: str,
        title: str,
        snippet: str,
        status: str,
        quarantined: int,
        updated_at: int,
        title_tf_ids: dict[int, int],
        body_tf_ids: dict[int, int],
        uniq_term_ids: frozenset[int],
        valid_cite_count: int = 0,
    ) -> None:
        self.doc_id = doc_id
        self.category = category
        self.regulation_code = regulation_code
        self.canon_reg = canon_reg
        self.clearance_level = clearance_level
        self.risk_weight = risk_weight
        self.custom_tag = custom_tag
        self.title = title
        self.snippet = snippet
        self.status = status
        self.quarantined = quarantined
        self.updated_at = updated_at
        self.title_tf_ids = title_tf_ids
        self.body_tf_ids = body_tf_ids
        self.uniq_term_ids = uniq_term_ids
        self.valid_cite_count = valid_cite_count

    @property
    def is_valid_source(self) -> bool:
        return self.status == "ACTIVE" and self.quarantined == 0


class TenantDocIndex:
    """单租户紧凑单篇增量倒排索引 + 双向引用图 + 有界字节预算位置 LRU。"""

    __slots__ = (
        "tenant_id",
        "term_to_id",
        "docs",
        "postings",
        "citations_by_doc",
        "reverse_dependents",
        "_pos_cache",
        "_pos_cache_bytes",
    )

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.term_to_id: dict[str, int] = {}
        self.docs: dict[str, _DocRecord] = {}
        self.postings: dict[int, set[str]] = {}
        self.citations_by_doc: dict[str, set[str]] = {}
        self.reverse_dependents: dict[str, set[str]] = {}
        self._pos_cache: OrderedDict[str, tuple[int, dict[int, array]]] = OrderedDict()
        self._pos_cache_bytes = 0

    def _intern_term(self, term: str) -> int:
        tid = self.term_to_id.get(term)
        if tid is None:
            tid = len(self.term_to_id)
            self.term_to_id[term] = tid
        return tid

    def _build_doc_term_features(
        self,
        title: str,
        body: str,
    ) -> tuple[dict[int, int], dict[int, int], frozenset[int]]:
        t_counts = Counter(tokenize_text(title))
        b_counts = Counter(tokenize_text(body))
        title_tf_ids = {self._intern_term(k): (v if v <= 5 else 5) for k, v in t_counts.items()}
        body_tf_ids = {self._intern_term(k): (v if v <= 12 else 12) for k, v in b_counts.items()}
        uniq = frozenset(title_tf_ids.keys() | body_tf_ids.keys())
        return title_tf_ids, body_tf_ids, uniq

    def _build_pos_map(self, body: str) -> tuple[int, dict[int, array]]:
        pos_lists: dict[int, list[int]] = {}
        for idx, tok in enumerate(tokenize_text(body)):
            tid = self.term_to_id.get(tok)
            if tid is not None:
                lst = pos_lists.get(tid)
                if lst is None:
                    pos_lists[tid] = [idx]
                else:
                    lst.append(idx)
        pos_arrays: dict[int, array] = {}
        est_bytes = 256
        for tid, lst in pos_lists.items():
            arr = array("I", lst)
            pos_arrays[tid] = arr
            est_bytes += len(arr) * 4 + 160
        return est_bytes, pos_arrays

    def _evict_pos(self, doc_id: str) -> None:
        item = self._pos_cache.pop(doc_id, None)
        if item is not None:
            self._pos_cache_bytes -= item[0]

    def _put_pos(self, doc_id: str, est_bytes: int, pos_map: dict[int, array]) -> None:
        if est_bytes > (_POS_CACHE_MAX_BYTES // 4):
            self._evict_pos(doc_id)
            return
        old = self._pos_cache.pop(doc_id, None)
        if old is not None:
            self._pos_cache_bytes -= old[0]
        while self._pos_cache and (self._pos_cache_bytes + est_bytes > _POS_CACHE_MAX_BYTES):
            _, (removed_bytes, _) = self._pos_cache.popitem(last=False)
            self._pos_cache_bytes -= removed_bytes
        self._pos_cache[doc_id] = (est_bytes, pos_map)
        self._pos_cache_bytes += est_bytes

    def _remove_postings(self, rec: _DocRecord) -> None:
        did = rec.doc_id
        for tid in rec.uniq_term_ids:
            pset = self.postings.get(tid)
            if pset is not None:
                pset.discard(did)
                if not pset:
                    self.postings.pop(tid, None)

    def _add_postings(self, rec: _DocRecord) -> None:
        did = rec.doc_id
        for tid in rec.uniq_term_ids:
            pset = self.postings.get(tid)
            if pset is None:
                self.postings[tid] = {did}
            else:
                pset.add(did)

    def _propagate_validity_change(self, target_doc_id: str, delta: int) -> None:
        """O(deg) 沿本租户反向引用图增量更新所有引用了 target_doc_id 的文档计数。"""
        dependents = self.reverse_dependents.get(target_doc_id)
        if not dependents:
            return
        for dep_id in dependents:
            dep_rec = self.docs.get(dep_id)
            if dep_rec is not None:
                new_val = dep_rec.valid_cite_count + delta
                dep_rec.valid_cite_count = new_val if new_val > 0 else 0

    def _is_ref_valid(self, ref: str) -> bool:
        if ref.startswith("doc_"):
            ref_rec = self.docs.get(ref)
            return ref_rec is not None and ref_rec.is_valid_source
        return True

    def add_citation_refs(self, doc_id: str, refs: list[str]) -> None:
        rec = self.docs.get(doc_id)
        if rec is None or not refs:
            return
        seen = self.citations_by_doc.get(doc_id)
        if seen is None:
            seen = set()
            self.citations_by_doc[doc_id] = seen
        for raw_ref in refs:
            ref = str(raw_ref or "").strip()
            if not ref or ref == doc_id or ref in seen:
                continue
            seen.add(ref)
            if ref.startswith("doc_"):
                self.reverse_dependents.setdefault(ref, set()).add(doc_id)
                ref_rec = self.docs.get(ref)
                if ref_rec is not None and ref_rec.is_valid_source:
                    rec.valid_cite_count += 1
            else:
                rec.valid_cite_count += 1

    def upsert_doc(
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
        new_citations: list[str] | None = None,
    ) -> None:
        old_rec = self.docs.get(doc_id)
        old_valid = old_rec.is_valid_source if old_rec is not None else False
        old_cite_cnt = old_rec.valid_cite_count if old_rec is not None else 0

        if old_rec is not None:
            self._remove_postings(old_rec)

        title_tf_ids, body_tf_ids, uniq = self._build_doc_term_features(title, body)
        new_rec = _DocRecord(
            doc_id=doc_id,
            category=category,
            regulation_code=regulation_code,
            canon_reg=canonicalize_regulation_code(regulation_code),
            clearance_level=clearance_level,
            risk_weight=risk_weight,
            custom_tag=custom_tag,
            title=title,
            snippet=body[:140],
            status=status,
            quarantined=quarantined,
            updated_at=updated_at,
            title_tf_ids=title_tf_ids,
            body_tf_ids=body_tf_ids,
            uniq_term_ids=uniq,
            valid_cite_count=old_cite_cnt,
        )
        self.docs[doc_id] = new_rec
        self._add_postings(new_rec)
        # 仅失效旧位置缓存，按需在多词邻近检索时懒加载，严控常驻堆内存
        self._evict_pos(doc_id)

        new_valid = new_rec.is_valid_source
        if new_valid and not old_valid:
            self._propagate_validity_change(doc_id, 1)
        elif old_valid and not new_valid:
            self._propagate_validity_change(doc_id, -1)

        if new_citations:
            self.add_citation_refs(doc_id, new_citations)

    def set_status_or_quarantine(
        self,
        doc_id: str,
        *,
        status: str | None = None,
        quarantined: int | None = None,
        updated_at: int | None = None,
    ) -> None:
        rec = self.docs.get(doc_id)
        if rec is None:
            return
        old_valid = rec.is_valid_source
        if status is not None:
            rec.status = status
        if quarantined is not None:
            rec.quarantined = quarantined
        if updated_at is not None:
            rec.updated_at = updated_at
        new_valid = rec.is_valid_source
        if new_valid and not old_valid:
            self._propagate_validity_change(doc_id, 1)
        elif old_valid and not new_valid:
            self._propagate_validity_change(doc_id, -1)

    def compute_proximity_batch(
        self,
        db_path: str,
        doc_ids: list[str],
        query_term_ids: list[int],
    ) -> dict[str, float]:
        """对命中多个相邻查询词的候选批量计算邻近度加分（LRU 命中零 IO，未命中单次批量读 DB）。"""
        result: dict[str, float] = {}
        if len(query_term_ids) < 2 or not doc_ids:
            return result
        missing: list[str] = []
        for did in doc_ids:
            cached = self._pos_cache.get(did)
            if cached is not None:
                self._pos_cache.move_to_end(did)
                result[did] = _compute_proximity_from_term_positions(cached[1], query_term_ids)
            else:
                missing.append(did)

        if missing:
            # 分块批量读取缺失文档正文（防止超过 SQLite 变量上限）
            chunk_size = 200
            for start in range(0, len(missing), chunk_size):
                chunk = missing[start: start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                with pooled_connection(db_path) as conn:
                    rows = conn.execute(
                        f"SELECT doc_id, body FROM compliance_docs "
                        f"WHERE tenant_id = ? AND doc_id IN ({placeholders})",
                        (self.tenant_id, *chunk),
                    ).fetchall()
                for r in rows:
                    did = str(r["doc_id"])
                    body = str(r["body"] or "")
                    est_bytes, pos_map = self._build_pos_map(body)
                    result[did] = _compute_proximity_from_term_positions(pos_map, query_term_ids)
                    if len(body) <= _POS_CACHE_MAX_DOC_CHARS:
                        self._put_pos(did, est_bytes, pos_map)
        return result


def ensure_doc_index(db_path: str, tenant_rt: TenantRuntime) -> TenantDocIndex:
    idx: TenantDocIndex | None = tenant_rt.doc_index
    if idx is not None:
        return idx
    with tenant_rt.doc_lock:
        idx = tenant_rt.doc_index
        if idx is not None:
            return idx
        idx = TenantDocIndex(tenant_rt.tenant_id)
        with pooled_connection(db_path) as conn:
            doc_rows = conn.execute(
                "SELECT doc_id, category, regulation_code, clearance_level, risk_weight, "
                "custom_tag, title, body, status, quarantined, updated_at "
                "FROM compliance_docs WHERE tenant_id = ?",
                (tenant_rt.tenant_id,),
            ).fetchall()
            cite_rows = conn.execute(
                "SELECT doc_id, cited_by_ref FROM doc_citations WHERE tenant_id = ?",
                (tenant_rt.tenant_id,),
            ).fetchall()

        # 先装载所有文档节点（不常驻原始全文 body）
        for r in doc_rows:
            did = str(r["doc_id"])
            title = str(r["title"] or "")
            body = str(r["body"] or "")
            reg = str(r["regulation_code"] or "")
            t_tf, b_tf, uniq = idx._build_doc_term_features(title, body)
            rec = _DocRecord(
                doc_id=did,
                category=str(r["category"]),
                regulation_code=reg,
                canon_reg=canonicalize_regulation_code(reg),
                clearance_level=int(r["clearance_level"]),
                risk_weight=int(r["risk_weight"]),
                custom_tag=str(r["custom_tag"]),
                title=title,
                snippet=body[:140],
                status=str(r["status"]),
                quarantined=int(r["quarantined"]),
                updated_at=int(r["updated_at"]),
                title_tf_ids=t_tf,
                body_tf_ids=b_tf,
                uniq_term_ids=uniq,
                valid_cite_count=0,
            )
            idx.docs[did] = rec
            idx._add_postings(rec)

        # 再一次性建立双向引用图并计算严格本租户有效引用数
        for cr in cite_rows:
            did = str(cr["doc_id"])
            ref = str(cr["cited_by_ref"] or "").strip()
            if not ref or ref == did:
                continue
            rec = idx.docs.get(did)
            if rec is None:
                continue
            seen = idx.citations_by_doc.get(did)
            if seen is None:
                seen = set()
                idx.citations_by_doc[did] = seen
            if ref in seen:
                continue
            seen.add(ref)
            if ref.startswith("doc_"):
                idx.reverse_dependents.setdefault(ref, set()).add(did)
                ref_rec = idx.docs.get(ref)
                if ref_rec is not None and ref_rec.is_valid_source:
                    rec.valid_cite_count += 1
            else:
                rec.valid_cite_count += 1

        tenant_rt.doc_index = idx
        return idx


def apply_doc_upsert(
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
    status: str,
    quarantined: int,
    updated_at: int,
    new_citations: list[str] | None = None,
) -> None:
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    with tenant_rt.doc_lock:
        idx: TenantDocIndex | None = tenant_rt.doc_index
        if idx is not None:
            idx.upsert_doc(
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
                new_citations=new_citations,
            )
        tenant_rt.doc_epoch += 1


def apply_doc_status_change(
    db_path: str,
    tenant_id: str,
    doc_id: str,
    *,
    status: str | None = None,
    quarantined: int | None = None,
    updated_at: int | None = None,
) -> None:
    tenant_rt = get_runtime(db_path).tenant(tenant_id)
    with tenant_rt.doc_lock:
        idx: TenantDocIndex | None = tenant_rt.doc_index
        if idx is not None:
            idx.set_status_or_quarantine(
                doc_id,
                status=status,
                quarantined=quarantined,
                updated_at=updated_at,
            )
        tenant_rt.doc_epoch += 1
