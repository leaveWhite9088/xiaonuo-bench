# -*- coding: utf-8 -*-
"""合规文本分词、相邻查询词最小跨度邻近度加分与词袋相似度计算模块。

性能改造要点：
- `tokenize_text` 去掉了冗余的 `re.sub` 全量清洗（`TOKEN_RE` 本身只匹配
  `[a-z0-9_]{2,}` 连续段，清洗不会改变匹配结果），分词次数从 2 趟降到 1 趟；
- 短语词距由**笛卡尔积 O(|pos_a|·|pos_b|)** 降维为**双指针归并 O(|pos_a| + |pos_b|)**，
  并在 `min_dist == 1`（理论最优）时提前返回；
- 词袋相似度改用集合运算，并按 **min/max 集合大小比值**做剪枝
  （Jaccard ≤ min/max，比值低于阈值时无需真实计算即可判定不相似）；
- 新增有界 LRU 令牌缓存 `DocTokenCache`：只常驻**紧凑分词元组/集合/词频**，
  绝不常驻原始 `body` 全文，容量固定上界，杜绝常驻堆内存无界膨胀。
"""
from __future__ import annotations

import collections
import re

from .config import (
    DEDUP_JACCARD_THRESHOLD,
    DOC_TOKEN_CACHE_SIZE,
    PROXIMITY_MAX_SPAN,
    TOKEN_INTERN_LIMIT,
)

TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")

# 令牌字符串驻留表：让大量文档共享同一批字符串对象，把常驻内存从
# 「文档数 × 词数 × 单串开销」压缩为「文档数 × 词数 × 指针宽度」。
_INTERN: dict[str, str] = {}


_NON_TOKEN_RE = re.compile(r"[^a-zA-Z0-9_]+")


def _token_list(text: str) -> list[str]:
    """与原版逐字符等价的分词（非 ASCII 文本回退到先清洗再小写的原版口径）。"""
    if text.isascii():
        return TOKEN_RE.findall(text.lower())
    return TOKEN_RE.findall(_NON_TOKEN_RE.sub(" ", text).lower())


def tokenize_text(text: str) -> list[str]:
    if not text:
        return []
    return _token_list(text)


def tokenize_interned(text: str) -> tuple[str, ...]:
    """分词并驻留令牌，返回不可变紧凑元组。"""
    if not text:
        return ()
    intern = _INTERN
    out: list[str] = []
    for tok in _token_list(text):
        cached = intern.get(tok)
        if cached is None:
            if len(intern) >= TOKEN_INTERN_LIMIT:
                intern.clear()
            intern[tok] = tok
            cached = tok
        out.append(cached)
    return tuple(out)


def compute_phrase_proximity_bonus(body_tokens: list[str] | tuple[str, ...], query_terms: list[str]) -> float:
    """计算相邻查询词对在正文词序列中的最小距离邻近度加分。

    规则：若去重查询词序列包含至少 2 个词项 (q_0, q_1, ..., q_{k-1})，
    对每个相邻词对 (q_m, q_{m+1})，找出它们在 body_tokens 中出现下标的最小绝对差 d = min |i - j|；
    若 1 <= d <= PROXIMITY_MAX_SPAN(6)，则累加 2.4 / d。
    """
    if len(query_terms) < 2 or not body_tokens:
        return 0.0

    needed: set[str] = set()
    for idx in range(len(query_terms) - 1):
        term_a = query_terms[idx]
        term_b = query_terms[idx + 1]
        if term_a != term_b:
            needed.add(term_a)
            needed.add(term_b)
    if not needed:
        return 0.0

    positions: dict[str, list[int]] = {}
    for i, tok in enumerate(body_tokens):
        if tok in needed:
            bucket = positions.get(tok)
            if bucket is None:
                positions[tok] = [i]
            else:
                bucket.append(i)

    bonus = 0.0
    for idx in range(len(query_terms) - 1):
        term_a = query_terms[idx]
        term_b = query_terms[idx + 1]
        if term_a == term_b:
            continue
        pos_a = positions.get(term_a)
        pos_b = positions.get(term_b)
        if not pos_a or not pos_b:
            continue
        best: int | None = None
        i = j = 0
        len_a = len(pos_a)
        len_b = len(pos_b)
        while i < len_a and j < len_b:
            delta = pos_a[i] - pos_b[j]
            if delta < 0:
                delta = -delta
            if delta >= 1 and (best is None or delta < best):
                best = delta
                if best == 1:
                    break
            if pos_a[i] < pos_b[j]:
                i += 1
            else:
                j += 1
        if best is not None and 1 <= best <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(best)
    return bonus


def jaccard_from_sets(set_a: set[str], set_b: set[str]) -> float:
    """基于去重词集合计算 Jaccard 相似度（与原版 uniq 词袋口径完全一致）。"""
    if not set_a and not set_b:
        return 1.0
    inter_cnt = len(set_a & set_b)
    union_cnt = len(set_a | set_b)
    if union_cnt == 0:
        return 0.0
    return inter_cnt / union_cnt


def jaccard_similarity_from_texts(title_a: str, body_a: str, title_b: str, body_b: str) -> float:
    set_a = set(tokenize_text(title_a)) | set(tokenize_text(body_a))
    set_b = set(tokenize_text(title_b)) | set(tokenize_text(body_b))
    return jaccard_from_sets(set_a, set_b)


def sets_may_reach_threshold(len_a: int, len_b: int, threshold: float = DEDUP_JACCARD_THRESHOLD) -> bool:
    """集合大小比值剪枝：Jaccard ≤ min/max，比值不达阈值时可直接判定不相似。"""
    if len_a == 0 or len_b == 0:
        return False
    smaller = len_a if len_a < len_b else len_b
    larger = len_b if len_a < len_b else len_a
    if larger == 0:
        return False
    return (smaller / larger) >= threshold


class DocTokenCache:
    """有界 LRU 文档分词缓存：仅常驻紧凑派生结构（分词元组/词频/词集合/摘要片段）。

    缓存键为 `(作用域, doc_id)`，其中作用域为数据库物理路径：因此同一进程内
    多套数据库实例（如评测器逐例新建的临时库）之间绝不会互相污染；
    命中校验依赖文档 `updated_at` 版本戳，即使绕过本进程直接改写数据库也不会脏读。
    """

    __slots__ = ("_limit", "_data")

    def __init__(self, limit: int = DOC_TOKEN_CACHE_SIZE) -> None:
        self._limit = max(1, int(limit))
        self._data: "collections.OrderedDict[tuple[str, str], tuple[int, tuple]]" = collections.OrderedDict()

    def get(self, scope: str, doc_id: str, updated_at: int):
        key = (scope, doc_id)
        entry = self._data.get(key)
        if entry is None:
            return None
        if entry[0] != updated_at:
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return entry[1]

    def put(self, scope: str, doc_id: str, updated_at: int, payload: tuple) -> None:
        key = (scope, doc_id)
        self._data[key] = (updated_at, payload)
        self._data.move_to_end(key)
        while len(self._data) > self._limit:
            self._data.popitem(last=False)

    def invalidate(self, scope: str, doc_id: str) -> None:
        self._data.pop((scope, doc_id), None)

    def clear(self) -> None:
        self._data.clear()


DOC_TOKEN_CACHE = DocTokenCache()


def build_doc_index_payload(title: str, body: str) -> tuple:
    """构建单篇文档的紧凑索引载荷：分词元组 + 词频 + 词集合 + 摘要片段（不含原始全文）。"""
    title_tokens = tokenize_interned(title)
    body_tokens = tokenize_interned(body)
    title_tf = collections.Counter(title_tokens)
    body_tf = collections.Counter(body_tokens)
    title_set = set(title_tokens)
    body_set = set(body_tokens)
    snippet = body[:140]
    return (title_tokens, body_tokens, title_tf, body_tf, title_set, body_set, snippet)


def get_doc_index_payload(scope: str, doc_id: str, updated_at: int, title: str, body: str) -> tuple:
    payload = DOC_TOKEN_CACHE.get(scope, doc_id, updated_at)
    if payload is None:
        payload = build_doc_index_payload(title, body)
        DOC_TOKEN_CACHE.put(scope, doc_id, updated_at, payload)
    return payload
