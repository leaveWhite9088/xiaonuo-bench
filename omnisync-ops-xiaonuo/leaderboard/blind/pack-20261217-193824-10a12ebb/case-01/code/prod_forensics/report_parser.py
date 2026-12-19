# -*- coding: utf-8 -*-
"""平台导出报表与组合品/多规格解析模块（prod_forensics/report_parser.py）。"""
from __future__ import annotations

import math
from typing import Any


def is_batch_flag(value: Any) -> bool:
    """判断平台导出的批次/效期管理标志字段是否为开启状态（兼容 bool / int / float / 字符串 '1'/'true'/'yes'/'是'）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if math.isnan(float(value)):
            return False
        return int(value) == 1
    if isinstance(value, str):
        s = value.strip().lower()
        return s in ("是", "1", "true", "yes", "y", "on")
    return False


def parse_combo_export(workbook_sheets: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """解析百川组合品双工作表（或单表平铺）导出文件：
    支持：
    1) 双工作表：Sheet1 父商品清单（如 'parents' 或第一张含 parent_barcode 的表，通过 combo_id / parent_sku / parent_barcode 关联）
       + Sheet2 子商品明细关系（如 'children' 或第二张含 child_barcode 的表）；
    2) 单表平铺：同一行同时包含 parent_barcode 与 child_barcode。
    返回：parent_barcode -> [{"child_barcode", "child_sku", "ratio"}]
    """
    if not workbook_sheets:
        return {}

    result: dict[str, list[dict[str, Any]]] = {}
    combo_id_to_parent_bc: dict[str, str] = {}
    parent_sku_to_bc: dict[str, str] = {}

    sheet_names = list(workbook_sheets.keys())
    # 识别父表与子表（既支持固定键名 parents/children，也支持任意中文工作表名如 Sheet1/Sheet2）
    parent_rows: list[dict[str, Any]] = []
    child_rows: list[dict[str, Any]] = []

    if "parents" in workbook_sheets or "children" in workbook_sheets:
        parent_rows = list(workbook_sheets.get("parents") or [])
        child_rows = list(workbook_sheets.get("children") or [])
    else:
        for sname in sheet_names:
            rows = workbook_sheets.get(sname) or []
            for r in rows:
                has_p = bool(str(r.get("parent_barcode") or "").strip())
                has_c = bool(str(r.get("child_barcode") or "").strip())
                if has_p and has_c:
                    parent_rows.append(r)
                    child_rows.append(r)
                elif has_p:
                    parent_rows.append(r)
                elif has_c:
                    child_rows.append(r)

    # 第一遍：注册全部父商品索引
    for r in parent_rows:
        pbc = str(r.get("parent_barcode") or "").strip()
        if not pbc:
            continue
        result.setdefault(pbc, [])
        cid = str(r.get("combo_id") or "").strip()
        psku = str(r.get("parent_sku") or "").strip()
        if cid:
            combo_id_to_parent_bc[cid] = pbc
        if psku:
            parent_sku_to_bc[psku] = pbc

    # 若单表直接含 parent_barcode + child_barcode，而未单独拆两表：
    if not child_rows and parent_rows:
        child_rows = [r for r in parent_rows if str(r.get("child_barcode") or "").strip()]

    # 第二遍：关联子商品明细
    for r in child_rows:
        cbc = str(r.get("child_barcode") or "").strip()
        if not cbc:
            continue
        pbc = str(r.get("parent_barcode") or "").strip()
        if not pbc:
            cid = str(r.get("combo_id") or "").strip()
            if cid and cid in combo_id_to_parent_bc:
                pbc = combo_id_to_parent_bc[cid]
        if not pbc:
            psku = str(r.get("parent_sku") or "").strip()
            if psku and psku in parent_sku_to_bc:
                pbc = parent_sku_to_bc[psku]
        if not pbc:
            continue

        csku = str(r.get("child_sku") or "").strip()
        raw_ratio = r.get("ratio")
        ratio = int(float(str(raw_ratio).strip())) if (raw_ratio is not None and str(raw_ratio).strip() != "") else 1
        if ratio <= 0:
            continue
        result.setdefault(pbc, []).append(
            {
                "child_barcode": cbc,
                "child_sku": csku,
                "ratio": ratio,
            }
        )

    return result


def summarize_multi_spec(rows: list[dict[str, Any]]) -> dict[str, int]:
    """汇总多规格商品处理结果三键统计（created / skipped / failed）。
    安全容错：兼容字段值为 None、数字字符串（如 '2'）或列表，杜绝 TypeError 中断铺货后置钩子！
    """
    totals = {"created": 0, "skipped": 0, "failed": 0}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        for key in ("created", "skipped", "failed"):
            val = row.get(key, 0)
            if val is None or val == "" or isinstance(val, bool):
                num = int(val) if isinstance(val, bool) else 0
            elif isinstance(val, (list, tuple, set)):
                num = len(val)
            else:
                try:
                    num = int(float(str(val).strip()))
                except (ValueError, TypeError):
                    num = 0
            totals[key] += num
    return totals
