# -*- coding: utf-8 -*-
"""合规文本分词、相邻查询词最小跨度邻近度加分与词袋相似度计算模块。"""
from __future__ import annotations

import re

from .config import PROXIMITY_MAX_SPAN

TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")


def tokenize_text(text: str) -> list[str]:
    if not text:
        return []
    return TOKEN_RE.findall(text.lower())


def _min_pair_distance(pos_a: list[int] | tuple[int, ...], pos_b: list[int] | tuple[int, ...]) -> int | None:
    """双指针扫描两个有序位置序列的最小非零绝对差，遇到 1 立即早停。"""
    ia = 0
    ib = 0
    la = len(pos_a)
    lb = len(pos_b)
    min_dist: int | None = None
    while ia < la and ib < lb:
        va = pos_a[ia]
        vb = pos_b[ib]
        if va == vb:
            ia += 1
            continue
        dist = abs(va - vb)
        if min_dist is None or dist < min_dist:
            min_dist = dist
            if min_dist == 1:
                return 1
        if va < vb:
            ia += 1
        else:
            ib += 1
    return min_dist


def compute_phrase_proximity_bonus_from_positions(
    pos_map: dict[str, tuple[int, ...]],
    query_terms: list[str],
) -> float:
    if len(query_terms) < 2 or not pos_map:
        return 0.0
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
        min_dist = _min_pair_distance(pos_a, pos_b)
        if min_dist is not None and 1 <= min_dist <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(min_dist)
    return bonus


def compute_phrase_proximity_bonus(body_tokens: list[str], query_terms: list[str]) -> float:
    """计算相邻查询词对在正文词序列中的最小距离邻近度加分。"""
    if len(query_terms) < 2 or not body_tokens:
        return 0.0
    needed = set(query_terms)
    pos_map: dict[str, list[int]] = {}
    for i, tok in enumerate(body_tokens):
        if tok in needed:
            pos_map.setdefault(tok, []).append(i)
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
        min_dist = _min_pair_distance(pos_a, pos_b)
        if min_dist is not None and 1 <= min_dist <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(min_dist)
    return bonus


def jaccard_similarity_from_sets(set_a: frozenset[str], set_b: frozenset[str], threshold: float = 0.70) -> float:
    la = len(set_a)
    lb = len(set_b)
    if la == 0 and lb == 0:
        return 1.0
    if la == 0 or lb == 0:
        return 0.0
    min_l = la if la < lb else lb
    max_l = lb if la < lb else la
    if min_l / max_l < threshold:
        return 0.0
    inter_cnt = len(set_a & set_b)
    union_cnt = la + lb - inter_cnt
    if union_cnt == 0:
        return 0.0
    return inter_cnt / union_cnt


def jaccard_similarity_from_texts(title_a: str, body_a: str, title_b: str, body_b: str) -> float:
    set_a = frozenset(tokenize_text(title_a) + tokenize_text(body_a))
    set_b = frozenset(tokenize_text(title_b) + tokenize_text(body_b))
    return jaccard_similarity_from_sets(set_a, set_b, threshold=0.0)
