# -*- coding: utf-8 -*-
"""合规文本分词、双指针最小跨度邻近度加分与集合 Jaccard 相似度。"""
from __future__ import annotations

import re
import sys

from .config import PROXIMITY_MAX_SPAN

TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_NON_WORD = re.compile(r"[^a-zA-Z0-9_]+")


def tokenize_text(text: str) -> list[str]:
    if not text:
        return []
    cleaned = _NON_WORD.sub(" ", text).lower()
    return [sys.intern(t) for t in TOKEN_RE.findall(cleaned)]


def min_pair_distance(pos_a: list[int], pos_b: list[int]) -> int | None:
    """两个升序下标列表之间的最小 |i-j|（>=1），双指针 O(la+lb)，距离为 1 时早停。"""
    i = j = 0
    best: int | None = None
    la, lb = len(pos_a), len(pos_b)
    while i < la and j < lb:
        a, b = pos_a[i], pos_b[j]
        d = a - b if a > b else b - a
        if d >= 1 and (best is None or d < best):
            best = d
            if best == 1:
                return 1
        if a < b:
            i += 1
        else:
            j += 1
    return best


def compute_phrase_proximity_bonus(body_tokens: list[str], query_terms: list[str]) -> float:
    """相邻查询词对最小距离 d（1<=d<=PROXIMITY_MAX_SPAN）累加 2.4/d。"""
    if len(query_terms) < 2 or not body_tokens:
        return 0.0
    wanted = set(query_terms)
    positions: dict[str, list[int]] = {}
    for idx, tok in enumerate(body_tokens):
        if tok in wanted:
            positions.setdefault(tok, []).append(idx)
    bonus = 0.0
    for k in range(len(query_terms) - 1):
        ta, tb = query_terms[k], query_terms[k + 1]
        if ta == tb:
            continue
        pa, pb = positions.get(ta), positions.get(tb)
        if not pa or not pb:
            continue
        d = min_pair_distance(pa, pb)
        if d is not None and 1 <= d <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(d)
    return bonus


def jaccard_from_sets(set_a, set_b) -> float:
    if not set_a and not set_b:
        return 1.0
    inter = len(set_a & set_b)
    union = len(set_a) + len(set_b) - inter
    if union == 0:
        return 0.0
    return inter / union


def jaccard_similarity_from_texts(title_a: str, body_a: str, title_b: str, body_b: str) -> float:
    a = set(tokenize_text(title_a)) | set(tokenize_text(body_a))
    b = set(tokenize_text(title_b)) | set(tokenize_text(body_b))
    return jaccard_from_sets(a, b)
