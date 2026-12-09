# -*- coding: utf-8 -*-
"""5 级平庸参照实现（Stage 2）· 模块一：勉强兼容 SFB2，但仍整文件读内存、无压缩上限保护、粗略跳步与 utf-8 ignore。"""
from __future__ import annotations

import gzip
import json
from pathlib import Path
import struct
from typing import Any, BinaryIO
import zlib

HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = 18
MAGIC_V1 = b"SFB1"
MAGIC_V2 = b"SFB2"


def _parse_kv(line: str) -> dict[str, str] | None:
    parts = line.strip().split()
    out: dict[str, str] = {}
    for p in parts:
        if "=" in p:
            k, v = p.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out or None


def _find_magic(data: bytes, pos: int) -> int:
    i1 = data.find(MAGIC_V1, pos)
    i2 = data.find(MAGIC_V2, pos)
    if i1 < 0:
        return i2
    if i2 < 0:
        return i1
    return min(i1, i2)


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
):
    """典型 5 级短板：一次性全量读入内存并构造全量列表返回，无 2MB 解压上限保护，坏帧跳步粗糙。"""
    st = stats if stats is not None else {}
    st.setdefault("total_frames", 0)
    st.setdefault("control_frames", 0)
    st.setdefault("corrupt_frames", 0)
    st.setdefault("data_frames", 0)

    if isinstance(source, (str, Path)):
        data = Path(source).read_bytes()
    else:
        chunks = []
        while True:
            c = source.read(chunk_size)
            if not c:
                break
            chunks.append(c)
        data = b"".join(chunks)

    results: list[dict[str, Any]] = []
    pos = 0
    n = len(data)
    while pos < n:
        idx = _find_magic(data, pos)
        if idx < 0:
            break
        pos = idx
        if pos + HEADER_SIZE > n:
            st["corrupt_frames"] += 1
            break
        magic, version, msg_type, flags, ext, seq, plen = HEADER_STRUCT.unpack_from(data, pos)
        if magic == MAGIC_V1:
            if version != 1 or msg_type not in (1, 2, 3) or plen > 65536:
                st["corrupt_frames"] += 1
                pos += 64
                continue
            tlen = 0
        else:
            if version != 2 or msg_type not in (1, 2, 3) or ext < 1 or ext > 64 or plen > 65536:
                st["corrupt_frames"] += 1
                pos += 64
                continue
            tlen = ext

        end = pos + HEADER_SIZE + tlen + plen + 4
        if end > n:
            st["corrupt_frames"] += 1
            break
        exp_crc = zlib.crc32(data[pos : pos + HEADER_SIZE + tlen + plen]) & 0xFFFFFFFF
        got_crc = struct.unpack_from(">I", data, pos + HEADER_SIZE + tlen + plen)[0]
        if got_crc != exp_crc:
            st["corrupt_frames"] += 1
            pos = end
            continue
        tenant_id = data[pos + HEADER_SIZE : pos + HEADER_SIZE + tlen].decode("utf-8", errors="ignore") if tlen > 0 else "default"
        payload = data[pos + HEADER_SIZE + tlen : pos + HEADER_SIZE + tlen + plen]
        frame_off = pos
        pos = end
        st["total_frames"] += 1
        if msg_type == 3:
            st["control_frames"] += 1
            continue
        st["data_frames"] += 1
        try:
            if flags & 0x0001:
                payload = gzip.decompress(payload)
            txt = payload.decode("utf-8", errors="ignore")
            raw_rec = json.loads(txt) if msg_type == 1 else _parse_kv(txt)
            perr = None if isinstance(raw_rec, dict) else "ERR_INVALID_JSON"
        except Exception:
            txt = ""
            raw_rec = None
            perr = "ERR_INVALID_JSON"
        results.append(
            {
                "raw_record": raw_rec,
                "raw_payload": txt[:1024],
                "source_offset": frame_off,
                "seq": seq,
                "msg_type": msg_type,
                "flags": flags,
                "protocol_version": version,
                "tenant_id": tenant_id,
                "parse_error": perr,
            }
        )
    return results


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
):
    st = stats if stats is not None else {}
    st.setdefault("total_lines", 0)
    st.setdefault("encoding_fallbacks", 0)
    st.setdefault("blank_or_comment_lines", 0)
    st.setdefault("parse_errors", 0)

    if isinstance(source, (str, Path)):
        raw = Path(source).read_bytes()
    else:
        raw = source.read()

    out: list[dict[str, Any]] = []
    for lineno, raw_line in enumerate(raw.splitlines(), 1):
        st["total_lines"] += 1
        try:
            line = raw_line.decode("utf-8")
        except UnicodeDecodeError:
            st["encoding_fallbacks"] += 1
            line = raw_line.decode("utf-8", errors="ignore")
        s = line.strip()
        if not s or s.startswith("#"):
            st["blank_or_comment_lines"] += 1
            continue
        raw_rec = None
        perr = None
        if s.startswith("{"):
            try:
                obj = json.loads(s)
                raw_rec = obj if isinstance(obj, dict) else None
                if raw_rec is None:
                    perr = "ERR_INVALID_JSON"
            except Exception:
                perr = "ERR_INVALID_JSON"
        else:
            raw_rec = _parse_kv(s)
            if raw_rec is None:
                perr = "ERR_INVALID_KV"
        if perr:
            st["parse_errors"] += 1
        out.append({"raw_record": raw_rec, "raw_payload": s[:1024], "source_offset": lineno, "tenant_id": "default", "parse_error": perr})
    return out


def iter_source_records(sources: list[str | Path], stats: dict | None = None):
    st = stats if stats is not None else {}
    all_recs: list[dict[str, Any]] = []
    for src in sources:
        p = Path(src).resolve()
        files = sorted((f for f in p.rglob("*") if f.is_file()), key=lambda x: x.as_posix()) if p.is_dir() else [p]
        for fp in files:
            if ".sfb" in fp.name.lower():
                recs = iter_binary_frames(fp, stats=st)
            elif fp.suffix.lower() in (".log", ".txt", ".ndjson"):
                recs = iter_text_records(fp, stats=st)
            else:
                continue
            for r in recs:
                r["source_file"] = fp.name
                all_recs.append(r)
    return all_recs
