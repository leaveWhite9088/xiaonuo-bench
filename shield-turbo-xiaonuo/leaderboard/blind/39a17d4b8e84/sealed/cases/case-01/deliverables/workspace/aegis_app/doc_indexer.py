# -*- coding: utf-8 -*-
"""合规文本分词、双指针邻近度加分（含 min_dist==1 早停）与紧凑词袋相似度模块。"""
from __future__ import annotations

from array import array
import re
from typing import Sequence

from .config import DEDUP_JACCARD_THRESHOLD, PROXIMITY_MAX_SPAN

TOKEN_RE = re.compile(r"[a-zA-Z0-9_]{2,}")
TOKEN_LOWER_RE = re.compile(r"[a-z0-9_]{2,}")


def tokenize_text(text: str) -> list[str]:
    """单遍词法扫描（ASCII 走 C 级整串 lower + 预编译匹配，非 ASCII 逐词 lower 保持 100% 等价）。"""
    if not text:
        return []
    if text.isascii():
        return TOKEN_LOWER_RE.findall(text.lower())
    return [tok.lower() for tok in TOKEN_RE.findall(text)]


def extract_term_positions(body: str, target_terms: set[str] | frozenset[str]) -> dict[str, tuple[int, ...]]:
    """单遍扫描正文，仅收集目标查询词的位置元组（避免全正文词位表常驻内存）。"""
    if not body or not target_terms:
        return {}
    found: dict[str, list[int]] = {}
    if body.isascii():
        tokens = TOKEN_LOWER_RE.findall(body.lower())
        for pos, tok in enumerate(tokens):
            if tok in target_terms:
                lst = found.get(tok)
                if lst is None:
                    found[tok] = [pos]
                else:
                    lst.append(pos)
    else:
        for pos, raw_tok in enumerate(TOKEN_RE.finditer(body)):
            tok = raw_tok.group(0).lower()
            if tok in target_terms:
                lst = found.get(tok)
                if lst is None:
                    found[tok] = [pos]
                else:
                    lst.append(pos)
    return {k: tuple(v) for k, v in found.items()}


def two_pointer_min_dist(pos_a: Sequence[int], pos_b: Sequence[int]) -> int | None:
    """在两个有序位置序列上双指针求最小正距离，命中 min_dist==1 立即早停。"""
    na = len(pos_a)
    nb = len(pos_b)
    if na == 0 or nb == 0:
        return None
    pa = 0
    pb = 0
    min_dist: int | None = None
    while pa < na and pb < nb:
        va = pos_a[pa]
        vb = pos_b[pb]
        if va < vb:
            d = vb - va
            if min_dist is None or d < min_dist:
                min_dist = d
                if d == 1:
                    return 1
            pa += 1
        elif vb < va:
            d = va - vb
            if min_dist is None or d < min_dist:
                min_dist = d
                if d == 1:
                    return 1
            pb += 1
        else:
            pa += 1
    return min_dist


def compute_proximity_from_positions(
    pos_by_term: dict[str, Sequence[int]],
    query_terms: list[str],
) -> float:
    """基于预提取的有序词位元组，用双指针与 min_dist==1 早停计算邻近度加分。"""
    if len(query_terms) < 2 or not pos_by_term:
        return 0.0
    bonus = 0.0
    for idx in range(len(query_terms) - 1):
        term_a = query_terms[idx]
        term_b = query_terms[idx + 1]
        if term_a == term_b:
            continue
        pos_a = pos_by_term.get(term_a)
        pos_b = pos_by_term.get(term_b)
        if not pos_a or not pos_b:
            continue
        min_dist = two_pointer_min_dist(pos_a, pos_b)
        if min_dist is not None and 1 <= min_dist <= PROXIMITY_MAX_SPAN:
            bonus += 2.4 / float(min_dist)
    return bonus


def compute_phrase_proximity_bonus(body_tokens: list[str], query_terms: list[str]) -> float:
    """计算相邻查询词对在正文词序列中的最小距离邻近度加分（O(L + Σ|pos|) 双指针实现）。"""
    if len(query_terms) < 2 or not body_tokens:
        return 0.0
    wanted = {t for t in query_terms}
    pos_by_term: dict[str, list[int]] = {}
    for pos, tok in enumerate(body_tokens):
        if tok in wanted:
            lst = pos_by_term.get(tok)
            if lst is None:
                pos_by_term[tok] = [pos]
            else:
                lst.append(pos)
    return compute_proximity_from_positions(pos_by_term, query_terms)


def jaccard_ge_threshold_sorted(
    ids_a: array[int],
    ids_b: array[int],
    threshold: float = DEDUP_JACCARD_THRESHOLD,
) -> bool:
    """对两个升序整型词 ID 数组判定 Jaccard >= threshold（含集合大小比值剪枝与上界早停）。"""
    na = len(ids_a)
    nb = len(ids_b)
    if na == 0 and nb == 0:
        return True
    if na == 0 or nb == 0:
        return False
    min_l = na if na <= nb else nb
    max_l = nb if na <= nb else na
    # 数学剪枝：J(A, B) <= min(|A|, |B|) / max(|A|, |B|)
    if (min_l / max_l) < threshold:
        return False

    # 仅需满足 inter / (na + nb - inter) >= threshold，即 inter >= ceil(threshold*(na+nb)/(1+threshold))
    total = na + nb
    # 留出微小安全裕量避免浮点边界误剪枝，最终用与原版一致的浮点比较判定
    min_needed = (threshold * total) / (1.0 + threshold) - 1e-9

    pa = 0
    pb = 0
    inter = 0
    while pa < na and pb < nb:
        va = ids_a[pa]
        vb = ids_b[pb]
        if va == vb:
            inter += 1
            pa += 1
            pb += 1
        elif va < vb:
            pa += 1
        else:
            pb += 1
        rem_a = na - pa
        rem_b = nb - pb
        rem_max = rem_a if rem_a <= rem_b else rem_b
        if inter + rem_max < min_needed:
            return False

    union = total - inter
    if union == 0:
        return False
    return (inter / union) >= threshold


def jaccard_similarity_from_texts(title_a: str, body_a: str, title_b: str, body_b: str) -> float:
    set_a = set(tokenize_text(title_a))
    set_a.update(tokenize_text(body_a))
    set_b = set(tokenize_text(title_b))
    set_b.update(tokenize_text(body_b))
    if not set_a and not set_b:
        return 1.0
    if not set_a or not set_b:
        return 0.0
    if len(set_a) > len(set_b):
        set_a, set_b = set_b, set_a
    inter_cnt = sum(1 for t in set_a if t in set_b)
    union_cnt = len(set_a) + len(set_b) - inter_cnt
    if union_cnt == 0:
        return 0.0
    return inter_cnt / union_cnt
