# -*- coding: utf-8 -*-
"""内容指纹：对请求体做规范化 JSON 后取 SHA-256，用于事件幂等比对。"""
from __future__ import annotations

import hashlib
import json


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def content_hash(value: object, *, exclude: tuple[str, ...] = ()) -> str:
    """计算业务内容指纹；exclude 列出参与幂等但不影响业务语义的字段（如 event_id / recorded_at）。"""
    if isinstance(value, dict) and exclude:
        value = {key: item for key, item in value.items() if key not in exclude}
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()
