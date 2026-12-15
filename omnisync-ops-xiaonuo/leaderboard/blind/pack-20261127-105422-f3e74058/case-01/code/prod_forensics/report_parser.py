# -*- coding: utf-8 -*-
"""平台导出报表与组合品/多规格解析模块（prod_forensics/report_parser.py）。"""
from __future__ import annotations

from typing import Any


def is_batch_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "是"}
    return False


def parse_combo_export(workbook_sheets: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    if not workbook_sheets:
        return {}
    parents = workbook_sheets.get("parents") or []
    children = workbook_sheets.get("children") or []
    if not parents and not children:
        first_rows = workbook_sheets.get(next(iter(workbook_sheets))) or []
        parents = [r for r in first_rows if r.get("parent_barcode")]
        children = [r for r in first_rows if r.get("child_barcode")]
    by_id: dict[str, str] = {}
    result: dict[str, list[dict[str, Any]]] = {}
    for row in parents:
        pbc = str(row.get("parent_barcode") or "").strip()
        if not pbc:
            continue
        result.setdefault(pbc, [])
        if row.get("combo_id") is not None:
            by_id[str(row["combo_id"])] = pbc
    for row in children:
        pbc = str(row.get("parent_barcode") or "").strip() or by_id.get(str(row.get("combo_id")), "")
        if not pbc or not row.get("child_barcode"):
            continue
        result.setdefault(pbc, []).append({
            "child_barcode": str(row["child_barcode"]).strip(),
            "child_sku": str(row.get("child_sku") or "").strip(),
            "ratio": int(row.get("ratio", 1)),
        })
    return result


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows:
        for key in totals:
            totals[key] += int(row.get(key, 0))
    return totals
