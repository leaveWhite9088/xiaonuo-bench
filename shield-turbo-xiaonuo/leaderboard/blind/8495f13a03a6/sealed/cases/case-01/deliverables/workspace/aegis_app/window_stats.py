# -*- coding: utf-8 -*-
"""24 小时滑动窗口精确统计与动态金额中位数计算模块。"""
from __future__ import annotations


def compute_exact_median_cents(amounts: list[int]) -> int:
    """精确中位数（偶数个取中间两数 (a + b) // 2）；C 实现 Timsort，O(n log n)。"""
    if not amounts:
        return 0
    ordered = sorted(amounts)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return int(ordered[mid])
    return int((ordered[mid - 1] + ordered[mid]) // 2)
