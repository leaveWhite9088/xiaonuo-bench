# -*- coding: utf-8 -*-
"""合规文本分词、位压缩 array 增量倒排索引、双向引用图、词距双指针早停与集合比值剪枝去重模块。"""
from __future__ import annotations

from array import array
import bisect
import re
from typing import Any, Sequence

from .config import DEDUP_JACCARD_THRESHOLD, PROXIMITY_MAX_SPAN
from .legacy_compat import canonicalize_regulation_code
from .state import EngineContext, get_engine

TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_RAW_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]{2,}")
_SINGLE_POS_MAX = 0xFFFFFF  # 24-bit 位置上限（支持单文档超 1600 万词元）


def tokenize_text(text: str) -> list[str]:
    if not text:
        return []
    if text.isascii():
        return TOKEN_RE.findall(text.lower())
    return [tok.lower() for tok in _RAW_TOKEN_RE.findall(text)]


def compute_min_position_distance(
    pos_a: int | Sequence[int],
    pos_b: int | Sequence[int],
    max_span: int = PROXIMITY_MAX_SPAN,
) -> int:
    """计算两个已升序（且互不相交）位置集合的最小绝对差，命中 dist==1 立即早停。

    返回最小距离（若无 <= max_span 的位置对则返回 max_span + 1）。
    """
    a_is_int = type(pos_a) is int
    b_is_int = type(pos_b) is int

    if a_is_int and b_is_int:
        dist = abs(pos_a - pos_b)  # type: ignore[operator]
        return dist if 1 <= dist <= max_span else max_span + 1

    if a_is_int:
        target: int = pos_a  # type: ignore[assignment]
        arr: Sequence[int] = pos_b  # type: ignore[assignment]
        idx = bisect.bisect_left(arr, target)
        best = max_span + 1
        if idx < len(arr):
            d = arr[idx] - target
            if d == 1:
                return 1
            if 1 <= d < best:
                best = d
        if idx > 0:
            d = target - arr[idx - 1]
            if d == 1:
                return 1
            if 1 <= d < best:
                best = d
        return best

    if b_is_int:
        target = pos_b  # type: ignore[assignment]
        arr = pos_a  # type: ignore[assignment]
        idx = bisect.bisect_left(arr, target)
        best = max_span + 1
        if idx < len(arr):
            d = arr[idx] - target
            if d == 1:
                return 1
            if 1 <= d < best:
                best = d
        if idx > 0:
            d = target - arr[idx - 1]
            if d == 1:
                return 1
            if 1 <= d < best:
                best = d
        return best

    # 双指针线性归并扫描 O(|a| + |b|)，命中 min_dist == 1 立即早停
    pa_seq: Sequence[int] = pos_a  # type: ignore[assignment]
    pb_seq: Sequence[int] = pos_b  # type: ignore[assignment]
    ia = 0
    ib = 0
    la = len(pa_seq)
    lb = len(pb_seq)
    best = max_span + 1
    while ia < la and ib < lb:
        va = pa_seq[ia]
        vb = pb_seq[ib]
        if va < vb:
            d = vb - va
            ia += 1
        else:
            d = va - vb
            ib += 1
        if 1 <= d < best:
            best = d
            if best == 1:
                return 1
    return best


def compute_phrase_proximity_bonus(body_tokens: list[str], query_terms: list[str]) -> float:
    """计算相邻查询词对在正文词序列中的最小距离邻近度加分（单遍建表 + 双指针 min_dist==1 早停）。"""
    if len(query_terms) < 2 or not body_tokens:
        return 0.0

    wanted = set(query_terms)
    pos_map: dict[str, list[int]] = {}
    for i, tok in enumerate(body_tokens):
        if tok in wanted:
            pos_map.setdefault(tok, []).append(i)

    pos_packed: dict[str, int | tuple[int, ...]] = {
        k: (v[0] if len(v) == 1 else tuple(v)) for k, v in pos_map.items()
    }

    bonus = 0.0
    for idx in range(len(query_terms) - 1):
        term_a = query_terms[idx]
        term_b = query_terms[idx + 1]
        if term_a == term_b:
            continue
        pa = pos_packed.get(term_a)
        pb = pos_packed.get(term_b)
        if pa is None or pb is None:
            continue
        min_dist = compute_min_position_distance(pa, pb, PROXIMITY_MAX_SPAN)
        if 1 <= min_dist <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(min_dist)
    return bonus


def jaccard_meets_threshold(
    set_a: set[int] | frozenset[int],
    set_b: set[int] | frozenset[int],
    threshold: float = DEDUP_JACCARD_THRESHOLD,
) -> bool:
    """集合大小比值剪枝（min_l / max_l < threshold）+ 哈希交集判定 Jaccard >= threshold。"""
    la = len(set_a)
    lb = len(set_b)
    if la == 0 and lb == 0:
        return 1.0 >= threshold
    if la == 0 or lb == 0:
        return 0.0 >= threshold
    if la <= lb:
        min_l, max_l, small, large = la, lb, set_a, set_b
    else:
        min_l, max_l, small, large = lb, la, set_b, set_a
    if (min_l / max_l) < threshold:
        return False
    inter = len(small & large)
    union = la + lb - inter
    return (inter / union) >= threshold


def jaccard_similarity_from_texts(title_a: str, body_a: str, title_b: str, body_b: str) -> float:
    set_a = set(tokenize_text(title_a))
    set_a.update(tokenize_text(body_a))
    set_b = set(tokenize_text(title_b))
    set_b.update(tokenize_text(body_b))
    if not set_a and not set_b:
        return 1.0
    inter_cnt = len(set_a & set_b)
    union_cnt = len(set_a) + len(set_b) - inter_cnt
    if union_cnt == 0:
        return 0.0
    return inter_cnt / union_cnt


class CompactPostingList:
    """位压缩紧凑倒排链（array('I') 双数组：单条倒排仅占 8 字节，较 Python dict/tuple 压缩 ~10x）。

    vals[i] 的 32 位位布局：
      - bit 0..3   : body_tf (0..12)
      - bit 4..6   : title_tf (0..5)
      - bit 7      : multi_pos_flag (1 表示多次出现，完整位置存 multi_pos[doc_num])
      - bit 8..31  : single_pos (body_tf == 1 时的单次正文词位置，0..16,777,215)
    """

    __slots__ = ("doc_nums", "vals", "multi_pos")

    def __init__(self) -> None:
        self.doc_nums = array("I")
        self.vals = array("I")
        self.multi_pos: dict[int, array] | None = None

    def put(
        self,
        doc_num: int,
        title_tf: int,
        body_tf: int,
        body_pos: int | list[int] | None,
    ) -> None:
        if body_pos is None:
            packed = title_tf << 4
            mpos: array | None = None
        elif type(body_pos) is int and body_pos <= _SINGLE_POS_MAX:
            packed = (body_pos << 8) | (title_tf << 4) | 1
            mpos = None
        else:
            packed = 0x80 | (title_tf << 4) | body_tf
            mpos = array("I", (body_pos,) if type(body_pos) is int else body_pos)

        dnums = self.doc_nums
        if not dnums or doc_num > dnums[-1]:
            dnums.append(doc_num)
            self.vals.append(packed)
        else:
            idx = bisect.bisect_left(dnums, doc_num)
            if idx < len(dnums) and dnums[idx] == doc_num:
                self.vals[idx] = packed
            else:
                dnums.insert(idx, doc_num)
                self.vals.insert(idx, packed)

        if mpos is not None:
            if self.multi_pos is None:
                self.multi_pos = {doc_num: mpos}
            else:
                self.multi_pos[doc_num] = mpos
        elif self.multi_pos is not None:
            self.multi_pos.pop(doc_num, None)
            if not self.multi_pos:
                self.multi_pos = None

    def remove(self, doc_num: int) -> bool:
        dnums = self.doc_nums
        idx = bisect.bisect_left(dnums, doc_num)
        if idx < len(dnums) and dnums[idx] == doc_num:
            dnums.pop(idx)
            self.vals.pop(idx)
            if self.multi_pos is not None:
                self.multi_pos.pop(doc_num, None)
                if not self.multi_pos:
                    self.multi_pos = None
        return len(dnums) == 0

    def get_positions(self, doc_num: int, packed: int) -> int | array | None:
        if packed & 0x80:
            if self.multi_pos is not None:
                return self.multi_pos.get(doc_num)
            return None
        if (packed & 0x0F) == 0:
            return None
        return packed >> 8


class DocIndexEntry:
    """紧凑文档索引节点（__slots__ + array('H'/'I') 整数词集，绝不留存大体积原始正文 body）。"""

    __slots__ = (
        "doc_num",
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
        "unique_term_ids",
    )

    def __init__(
        self,
        doc_num: int,
        doc_id: str,
        category: str,
        regulation_code: str,
        clearance_level: int,
        risk_weight: int,
        custom_tag: str,
        title: str,
        snippet: str,
        updated_at: int,
        unique_term_ids: array,
    ) -> None:
        self.doc_num = doc_num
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
        self.unique_term_ids = unique_term_ids


class TenantDocIndex:
    """租户级单篇增量倒排索引 + 双向引用反向依赖图（紧凑 C 数组常驻堆预算，零原始正文驻留）。"""

    __slots__ = (
        "tenant_id",
        "vocab",
        "doc_id_to_num",
        "next_doc_num",
        "docs_by_num",
        "postings",
        "doc_live_state",
        "doc_all_refs",
        "doc_cite_counts",
        "reverse_dependents",
    )

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = tenant_id
        self.vocab: dict[str, int] = {}
        self.doc_id_to_num: dict[str, int] = {}
        self.next_doc_num = 0
        self.docs_by_num: dict[int, DocIndexEntry] = {}
        self.postings: dict[int, CompactPostingList] = {}
        self.doc_live_state: dict[str, bool] = {}
        self.doc_all_refs: dict[str, set[str]] = {}
        self.doc_cite_counts: dict[str, int] = {}
        # reverse_dependents[source_doc_id] = 引用了 source_doc_id 的本租户目标文档 ID 集合
        self.reverse_dependents: dict[str, set[str]] = {}

    def _intern_term(self, term: str) -> int:
        tid = self.vocab.get(term)
        if tid is None:
            tid = len(self.vocab)
            self.vocab[term] = tid
        return tid

    def _get_or_alloc_doc_num(self, doc_id: str) -> int:
        dnum = self.doc_id_to_num.get(doc_id)
        if dnum is None:
            dnum = self.next_doc_num
            self.next_doc_num += 1
            self.doc_id_to_num[doc_id] = dnum
        return dnum

    def _remove_doc_postings(self, doc_id: str) -> None:
        dnum = self.doc_id_to_num.get(doc_id)
        if dnum is None:
            return
        old = self.docs_by_num.pop(dnum, None)
        if old is None:
            return
        postings = self.postings
        for tid in old.unique_term_ids:
            plist = postings.get(tid)
            if plist is not None and plist.remove(dnum):
                del postings[tid]

    def _index_live_doc(
        self,
        doc_id: str,
        category: str,
        regulation_code: str,
        clearance_level: int,
        risk_weight: int,
        custom_tag: str,
        title: str,
        body: str,
        updated_at: int,
    ) -> None:
        dnum = self._get_or_alloc_doc_num(doc_id)
        title_tokens = tokenize_text(title)
        body_tokens = tokenize_text(body)

        title_counts: dict[int, int] = {}
        for tok in title_tokens:
            tid = self._intern_term(tok)
            cnt = title_counts.get(tid, 0)
            if cnt < 5:
                title_counts[tid] = cnt + 1

        body_counts: dict[int, int] = {}
        body_pos: dict[int, int | list[int]] = {}
        for pos, tok in enumerate(body_tokens):
            tid = self._intern_term(tok)
            cnt = body_counts.get(tid, 0)
            if cnt < 12:
                body_counts[tid] = cnt + 1
            existing_pos = body_pos.get(tid)
            if existing_pos is None:
                body_pos[tid] = pos
            elif type(existing_pos) is int:
                body_pos[tid] = [existing_pos, pos]
            else:
                existing_pos.append(pos)

        all_tids = set(title_counts.keys())
        all_tids.update(body_counts.keys())
        postings = self.postings
        max_tid = 0
        for tid in all_tids:
            if tid > max_tid:
                max_tid = tid
            plist = postings.get(tid)
            if plist is None:
                plist = CompactPostingList()
                postings[tid] = plist
            plist.put(
                dnum,
                title_counts.get(tid, 0),
                body_counts.get(tid, 0),
                body_pos.get(tid),
            )

        arr_type = "H" if max_tid <= 0xFFFF else "I"
        compact_terms = array(arr_type, sorted(all_tids))

        entry = DocIndexEntry(
            doc_num=dnum,
            doc_id=doc_id,
            category=category,
            regulation_code=regulation_code,
            clearance_level=clearance_level,
            risk_weight=risk_weight,
            custom_tag=custom_tag,
            title=title,
            snippet=body[:140],
            updated_at=updated_at,
            unique_term_ids=compact_terms,
        )
        self.docs_by_num[dnum] = entry

    def _set_live_state_and_propagate(self, doc_id: str, new_live: bool) -> None:
        """在文档活跃态翻转时，通过内存反向引用图 O(deg) 局部增量更新所有依赖文档的 citation_count。"""
        old_live = self.doc_live_state.get(doc_id, False)
        self.doc_live_state[doc_id] = new_live
        if old_live == new_live:
            return
        delta = 1 if new_live else -1
        deps = self.reverse_dependents.get(doc_id)
        if deps:
            counts = self.doc_cite_counts
            for dep_id in deps:
                if dep_id != doc_id:
                    counts[dep_id] = counts.get(dep_id, 0) + delta

    def _add_citations_incremental(self, doc_id: str, citations: list[str]) -> None:
        if not citations:
            return
        refs_set = self.doc_all_refs.get(doc_id)
        if refs_set is None:
            refs_set = set()
            self.doc_all_refs[doc_id] = refs_set
        added_valid = 0
        live_map = self.doc_live_state
        rev_map = self.reverse_dependents
        for raw_ref in citations:
            ref = raw_ref.strip()
            if not ref or ref == doc_id or ref in refs_set:
                continue
            refs_set.add(ref)
            if ref.startswith("doc_"):
                rev_map.setdefault(ref, set()).add(doc_id)
                if live_map.get(ref, False):
                    added_valid += 1
            else:
                added_valid += 1
        if added_valid:
            self.doc_cite_counts[doc_id] = self.doc_cite_counts.get(doc_id, 0) + added_valid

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
        citations: list[str],
    ) -> None:
        new_live = status == "ACTIVE" and int(quarantined) == 0
        self._remove_doc_postings(doc_id)
        if new_live:
            self._index_live_doc(
                doc_id,
                category,
                regulation_code,
                clearance_level,
                risk_weight,
                custom_tag,
                title,
                body,
                updated_at,
            )
        self._set_live_state_and_propagate(doc_id, new_live)
        self._add_citations_incremental(doc_id, citations)

    def apply_retire(self, doc_id: str) -> None:
        self._remove_doc_postings(doc_id)
        self._set_live_state_and_propagate(doc_id, False)

    def apply_quarantine(
        self,
        doc_id: str,
        quarantined: bool,
        restored_row: dict[str, Any] | None = None,
    ) -> None:
        if quarantined:
            self._remove_doc_postings(doc_id)
            self._set_live_state_and_propagate(doc_id, False)
            return
        if (
            restored_row is not None
            and restored_row["status"] == "ACTIVE"
            and int(restored_row["quarantined"]) == 0
        ):
            self._remove_doc_postings(doc_id)
            self._index_live_doc(
                doc_id=str(restored_row["doc_id"]),
                category=str(restored_row["category"]),
                regulation_code=str(restored_row["regulation_code"]),
                clearance_level=int(restored_row["clearance_level"]),
                risk_weight=int(restored_row["risk_weight"]),
                custom_tag=str(restored_row["custom_tag"]),
                title=str(restored_row["title"]),
                body=str(restored_row["body"]),
                updated_at=int(restored_row["updated_at"]),
            )
            self._set_live_state_and_propagate(doc_id, True)
        else:
            self._set_live_state_and_propagate(doc_id, False)

    def get_citation_count(self, doc_id: str) -> int:
        return self.doc_cite_counts.get(doc_id, 0)


def _load_doc_index_from_conn(conn: Any, tenant_id: str) -> TenantDocIndex:
    """流式分批扫描构建租户文档紧凑倒排索引与双向引用图：逐批分词后立即丢弃大体积 body。"""
    idx = TenantDocIndex(tenant_id)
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
            is_live = r["status"] == "ACTIVE" and int(r["quarantined"]) == 0
            idx.doc_live_state[did] = is_live
            if is_live:
                idx._index_live_doc(
                    doc_id=did,
                    category=str(r["category"]),
                    regulation_code=str(r["regulation_code"]),
                    clearance_level=int(r["clearance_level"]),
                    risk_weight=int(r["risk_weight"]),
                    custom_tag=str(r["custom_tag"]),
                    title=str(r["title"]),
                    body=str(r["body"]),
                    updated_at=int(r["updated_at"]),
                )

    c_cur = conn.execute(
        "SELECT doc_id, cited_by_ref FROM doc_citations WHERE tenant_id = ?",
        (tenant_id,),
    )
    live_map = idx.doc_live_state
    rev_map = idx.reverse_dependents
    refs_map = idx.doc_all_refs
    cite_counts = idx.doc_cite_counts
    while True:
        c_batch = c_cur.fetchmany(1024)
        if not c_batch:
            break
        for r in c_batch:
            did = str(r["doc_id"])
            ref = str(r["cited_by_ref"] or "").strip()
            if not ref or ref == did:
                continue
            rset = refs_map.get(did)
            if rset is None:
                rset = set()
                refs_map[did] = rset
            elif ref in rset:
                continue
            rset.add(ref)
            if ref.startswith("doc_"):
                rev_map.setdefault(ref, set()).add(did)
                if live_map.get(ref, False):
                    cite_counts[did] = cite_counts.get(did, 0) + 1
            else:
                cite_counts[did] = cite_counts.get(did, 0) + 1

    return idx


def get_doc_index(
    db_path: str,
    tenant_id: str,
    *,
    engine: EngineContext | None = None,
) -> tuple[TenantDocIndex, int]:
    """获取租户级增量文档倒排索引及当前 doc_epoch。"""
    eng = engine if engine is not None else get_engine(db_path)
    tenant = eng.get_tenant(tenant_id)
    with tenant.doc_rwlock.read_lock():
        if tenant.doc_index is not None:
            return tenant.doc_index, tenant.doc_epoch
    with tenant.doc_rwlock.write_lock():
        if tenant.doc_index is None:
            with eng.pool.borrow() as conn:
                tenant.doc_index = _load_doc_index_from_conn(conn, tenant_id)
        return tenant.doc_index, tenant.doc_epoch
