# -*- coding: utf-8 -*-
"""合规文本分词、相邻查询词最小跨度邻近度加分与词袋相似度计算模块。"""
from __future__ import annotations

from array import array
import re
from typing import Any

from .config import PROXIMITY_MAX_SPAN

TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_MISSING = object()


def tokenize_text(text: str) -> list[str]:
    if not text:
        return []
    return TOKEN_RE.findall(text.lower())


def _positions_equal_two_pointer(pos_a: Any, pos_b: Any) -> int | None:
    """对两个有序正位置序列做双指针最小绝对差扫描，支持单点紧凑整型表示。"""
    if pos_a is None or pos_b is None:
        return None
    seq_a = (pos_a,) if isinstance(pos_a, int) else pos_a
    seq_b = (pos_b,) if isinstance(pos_b, int) else pos_b
    na = len(seq_a)
    nb = len(seq_b)
    if na == 0 or nb == 0:
        return None
    i = 0
    j = 0
    min_dist: int | None = None
    while i < na and j < nb:
        va = seq_a[i]
        vb = seq_b[j]
        if va < vb:
            dist = vb - va
            i += 1
        elif vb < va:
            dist = va - vb
            j += 1
        else:
            i += 1
            j += 1
            continue
        if min_dist is None or dist < min_dist:
            min_dist = dist
            if min_dist == 1:
                return 1
    return min_dist


def compute_phrase_proximity_bonus(body_tokens: list[str], query_terms: list[str]) -> float:
    """计算相邻查询词对在正文词序列中的最小距离邻近度加分（双指针 + min_dist==1 早停）。"""
    if len(query_terms) < 2 or not body_tokens:
        return 0.0
    needed = set(query_terms)
    positions: dict[str, list[int]] = {}
    for idx, tok in enumerate(body_tokens):
        if tok in needed:
            positions.setdefault(tok, []).append(idx)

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
        min_dist = _positions_equal_two_pointer(pos_a, pos_b)
        if min_dist is not None and 1 <= min_dist <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(min_dist)
    return bonus


def compute_phrase_proximity_from_postings(posting_map: dict[str, tuple[int, int, Any]], query_terms: list[str]) -> float:
    if len(query_terms) < 2:
        return 0.0
    bonus = 0.0
    for idx in range(len(query_terms) - 1):
        term_a = query_terms[idx]
        term_b = query_terms[idx + 1]
        if term_a == term_b:
            continue
        pa = posting_map.get(term_a)
        pb = posting_map.get(term_b)
        if pa is None or pb is None:
            continue
        min_dist = _positions_equal_two_pointer(pa[2], pb[2])
        if min_dist is not None and 1 <= min_dist <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(min_dist)
    return bonus


def jaccard_similarity_from_token_sets(set_a: set[str], set_b: set[str]) -> float:
    if not set_a and not set_b:
        return 1.0
    inter = len(set_a.intersection(set_b))
    union_cnt = len(set_a) + len(set_b) - inter
    if union_cnt == 0:
        return 0.0
    return inter / union_cnt


def jaccard_ge_threshold(set_a: set[str], set_b: set[str], threshold: float) -> bool:
    """带集合大小比值剪枝的精确 Jaccard 阈值判定（min/max < threshold 时必然不达标）。"""
    len_a = len(set_a)
    len_b = len(set_b)
    if len_a == 0 and len_b == 0:
        return 1.0 >= threshold
    if len_a == 0 or len_b == 0:
        return False
    smaller = len_a if len_a < len_b else len_b
    larger = len_b if len_a < len_b else len_a
    if smaller / larger < threshold:
        return False
    inter = len(set_a.intersection(set_b))
    return (inter / (len_a + len_b - inter)) >= threshold


def jaccard_similarity_from_texts(title_a: str, body_a: str, title_b: str, body_b: str) -> float:
    set_a = set(tokenize_text(title_a)) | set(tokenize_text(body_a))
    set_b = set(tokenize_text(title_b)) | set(tokenize_text(body_b))
    return jaccard_similarity_from_token_sets(set_a, set_b)


def build_doc_postings(title: str, body: str) -> tuple[dict[str, tuple[int, int, Any]], set[str]]:
    """为单篇文档构建紧凑倒排词项载荷：(title_tf, body_tf, body_positions)。"""
    title_tokens = TOKEN_RE.findall(title.lower()) if title else []
    body_tokens = TOKEN_RE.findall(body.lower()) if body else []
    title_counts: dict[str, int] = {}
    for tok in title_tokens:
        title_counts[tok] = title_counts.get(tok, 0) + 1
    body_counts: dict[str, int] = {}
    raw_positions: dict[str, Any] = {}
    for idx, tok in enumerate(body_tokens):
        body_counts[tok] = body_counts.get(tok, 0) + 1
        cur = raw_positions.get(tok, _MISSING)
        if cur is _MISSING:
            raw_positions[tok] = idx
        elif isinstance(cur, int):
            raw_positions[tok] = [cur, idx]
        else:
            cur.append(idx)
    use_short = len(body_tokens) <= 65535
    positions: dict[str, Any] = {}
    for tok, val in raw_positions.items():
        if isinstance(val, int):
            positions[tok] = val
        else:
            positions[tok] = array("H" if use_short else "I", val)
    postings: dict[str, tuple[int, int, Any]] = {}
    uniq_tokens = set(title_counts)
    uniq_tokens.update(body_counts)
    for tok in uniq_tokens:
        postings[tok] = (title_counts.get(tok, 0), body_counts.get(tok, 0), positions.get(tok))
    return postings, uniq_tokens
