# -*- coding: utf-8 -*-
"""简陋基线 · 模块一：仅尝试粗暴按行解析文本，几乎不处理二进制损坏与压缩。"""
from __future__ import annotations

import json
from pathlib import Path
import struct


def iter_binary_frames(source, chunk_size: int = 65536, stats: dict | None = None):
    data = Path(source).read_bytes() if isinstance(source, (str, Path)) else source.read()
    pos = 0
    out = []
    while pos + 18 <= len(data):
        if data[pos : pos + 4] != b"SFB1":
            break
        _, ver, mtype, flags, _, seq, plen = struct.unpack_from(">4sBBHHII", data, pos)
        if ver != 1 or pos + 18 + plen + 4 > len(data):
            break
        body = data[pos + 18 : pos + 18 + plen]
        pos += 18 + plen + 4
        if mtype == 1 and flags == 0:
            try:
                out.append({"raw_record": json.loads(body.decode("utf-8")), "raw_payload": "", "source_offset": pos, "seq": seq, "msg_type": mtype, "parse_error": None})
            except Exception:
                pass
    return out


def iter_text_records(source, stats: dict | None = None):
    raw = Path(source).read_bytes() if isinstance(source, (str, Path)) else source.read()
    out = []
    for idx, line in enumerate(raw.decode("utf-8", errors="ignore").splitlines(), 1):
        s = line.strip()
        if s.startswith("{"):
            try:
                out.append({"raw_record": json.loads(s), "raw_payload": s[:128], "source_offset": idx, "parse_error": None})
            except Exception:
                pass
    return out


def iter_source_records(sources, stats: dict | None = None):
    res = []
    for src in sources:
        p = Path(src)
        files = list(p.rglob("*")) if p.is_dir() else [p]
        for f in files:
            if not f.is_file():
                continue
            recs = iter_binary_frames(f, stats=stats) if ".sfb" in f.name else iter_text_records(f, stats=stats)
            for r in recs:
                r["source_file"] = f.name
                res.append(r)
    return res
