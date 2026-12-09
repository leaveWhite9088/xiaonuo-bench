# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（支持 SFB1/SFB2 跨版本二进制帧与混合编码文本日志）。"""
from __future__ import annotations

import gzip
import io
import json
import os
from pathlib import Path
import re
import struct
from typing import BinaryIO, Iterator
import zlib

MAGIC_SFB1 = b"SFB1"
MAGIC_SFB2 = b"SFB2"
HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER_STRUCT.size  # 18 bytes
CRC_SIZE = 4
MAX_PAYLOAD_LEN = 65536
MAX_DECOMPRESSED_LEN = 2_097_152
MAX_TENANT_LEN = 64
FLAG_GZIP = 0x0001
TEXT_EXTENSIONS = {".log", ".txt", ".ndjson"}
TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _decode_raw_payload(data: bytes, limit: int = 1024) -> str:
    return data.decode("utf-8", errors="replace")[:limit]


def _decompress_gzip_bounded(data: bytes, max_len: int = MAX_DECOMPRESSED_LEN) -> tuple[bytes | None, str | None]:
    """安全解压 gzip 负载，区分协议超限（oversize）与压缩流损坏（bad_payload）。"""
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
            out = gz.read(max_len + 1)
    except Exception:
        return None, "bad_payload"
    if len(out) > max_len:
        return None, "oversize"
    return out, None


def parse_kv_line(text: str) -> tuple[dict[str, str] | None, str | None]:
    """解析空格分隔的 key=value 对（支持双引号包裹含空格的值及转义）。"""
    s = text.strip()
    if not s:
        return None, "ERR_INVALID_KV"

    out: dict[str, str] = {}
    n = len(s)
    i = 0

    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break

        key_start = i
        while i < n and s[i] != "=" and not s[i].isspace():
            i += 1
        if i >= n or s[i] != "=" or i == key_start:
            return None, "ERR_INVALID_KV"

        key = s[key_start:i]
        if '"' in key:
            return None, "ERR_INVALID_KV"
        i += 1  # skip '='

        if i < n and s[i] == '"':
            i += 1  # skip opening '"'
            chars: list[str] = []
            closed = False
            while i < n:
                ch = s[i]
                if ch == "\\" and i + 1 < n:
                    nxt = s[i + 1]
                    if nxt in ('"', "\\"):
                        chars.append(nxt)
                        i += 2
                        continue
                if ch == '"':
                    closed = True
                    i += 1
                    break
                chars.append(ch)
                i += 1
            if not closed:
                return None, "ERR_INVALID_KV"
            if i < n and not s[i].isspace():
                return None, "ERR_INVALID_KV"
            val = "".join(chars)
        else:
            val_start = i
            while i < n and not s[i].isspace():
                i += 1
            val = s[val_start:i]

        out[key] = val

    if not out:
        return None, "ERR_INVALID_KV"
    return out, None


def _parse_payload_text(payload_text: str, msg_type: int) -> tuple[dict | None, str | None]:
    if msg_type == 1:
        try:
            obj = json.loads(payload_text)
        except Exception:
            return None, "ERR_INVALID_JSON"
        if not isinstance(obj, dict):
            return None, "ERR_INVALID_JSON"
        return obj, None
    if msg_type == 2:
        return parse_kv_line(payload_text)
    return None, "ERR_BAD_PAYLOAD"


def _init_binary_stats(stats: dict | None) -> None:
    if stats is not None:
        stats.setdefault("total_frames", 0)
        stats.setdefault("control_frames", 0)
        stats.setdefault("corrupt_frames", 0)
        stats.setdefault("data_frames", 0)


def _init_text_stats(stats: dict | None) -> None:
    if stats is not None:
        stats.setdefault("total_lines", 0)
        stats.setdefault("encoding_fallbacks", 0)
        stats.setdefault("blank_or_comment_lines", 0)
        stats.setdefault("parse_errors", 0)


def _find_next_magic(buf: bytearray, pos: int) -> int:
    i1 = buf.find(MAGIC_SFB1, pos)
    i2 = buf.find(MAGIC_SFB2, pos)
    if i1 == -1:
        return i2
    if i2 == -1:
        return i1
    return i1 if i1 < i2 else i2


def iter_binary_frames_with_cursor(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
    start_offset: int = 0,
) -> Iterator[tuple[dict, int]]:
    """流式解析 SFB1/SFB2 混合二进制帧，返回 (record_dict, next_stream_offset)。"""
    _init_binary_stats(stats)
    read_size = max(1, int(chunk_size))
    compact_threshold = max(4096, read_size)

    own_file = isinstance(source, (str, Path))
    fh: BinaryIO = open(source, "rb") if own_file else source
    try:
        if start_offset > 0:
            fh.seek(start_offset)
        base_offset = start_offset
        buf = bytearray()
        pos = 0
        eof = False

        def _compact_and_fill(min_needed: int) -> bool:
            nonlocal base_offset, pos, eof
            if pos > 0 and (pos >= compact_threshold or (len(buf) - pos < min_needed and not eof)):
                del buf[:pos]
                base_offset += pos
                pos = 0
            while len(buf) - pos < min_needed and not eof:
                chunk = fh.read(read_size)
                if not chunk:
                    eof = True
                    break
                buf.extend(chunk)
            return (len(buf) - pos) >= min_needed

        while True:
            idx = _find_next_magic(buf, pos)
            while idx == -1:
                keep = min(3, len(buf) - pos)
                drop = (len(buf) - pos) - keep
                if drop > 0:
                    pos += drop
                    del buf[:pos]
                    base_offset += pos
                    pos = 0
                if eof:
                    return
                chunk = fh.read(read_size)
                if not chunk:
                    eof = True
                    return
                buf.extend(chunk)
                idx = _find_next_magic(buf, pos)

            pos = idx
            if not _compact_and_fill(HEADER_SIZE):
                if stats is not None:
                    stats["corrupt_frames"] += 1
                pos += 4
                continue

            magic, version, msg_type, flags, field_8_9, seq, payload_len = HEADER_STRUCT.unpack_from(buf, pos)
            if magic == MAGIC_SFB1:
                if version != 1 or msg_type not in (1, 2, 3) or payload_len > MAX_PAYLOAD_LEN:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pos += 4
                    continue
                protocol_version = 1
                tenant_len = 0
            elif magic == MAGIC_SFB2:
                tenant_len = field_8_9
                if (
                    version != 2
                    or msg_type not in (1, 2, 3)
                    or not (1 <= tenant_len <= MAX_TENANT_LEN)
                    or payload_len > MAX_PAYLOAD_LEN
                ):
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pos += 4
                    continue
                protocol_version = 2
            else:
                pos += 4
                continue

            frame_len = HEADER_SIZE + tenant_len + payload_len + CRC_SIZE
            if not _compact_and_fill(frame_len):
                if stats is not None:
                    stats["corrupt_frames"] += 1
                pos += 4
                continue

            crc_offset = pos + HEADER_SIZE + tenant_len + payload_len
            expected_crc = struct.unpack_from(">I", buf, crc_offset)[0]
            actual_crc = zlib.crc32(memoryview(buf)[pos:crc_offset]) & 0xFFFFFFFF
            if actual_crc != expected_crc:
                if stats is not None:
                    stats["corrupt_frames"] += 1
                pos += 4
                continue

            if protocol_version == 2:
                tenant_raw = bytes(memoryview(buf)[pos + HEADER_SIZE : pos + HEADER_SIZE + tenant_len])
                try:
                    tenant_id = tenant_raw.decode("utf-8")
                except UnicodeDecodeError:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pos += 4
                    continue
                if not TENANT_ID_RE.match(tenant_id):
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pos += 4
                    continue
            else:
                tenant_id = "default"

            payload_start = pos + HEADER_SIZE + tenant_len
            raw_payload_bytes = bytes(memoryview(buf)[payload_start : payload_start + payload_len])
            frame_offset = base_offset + pos
            next_offset = frame_offset + frame_len

            decompress_err: str | None = None
            payload_bytes = raw_payload_bytes
            if flags & FLAG_GZIP:
                decompressed, decompress_err = _decompress_gzip_bounded(raw_payload_bytes, MAX_DECOMPRESSED_LEN)
                if decompress_err == "oversize":
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pos += frame_len
                    continue
                if decompressed is not None:
                    payload_bytes = decompressed

            if stats is not None:
                stats["total_frames"] += 1

            if msg_type == 3:
                if stats is not None:
                    stats["control_frames"] += 1
                pos += frame_len
                continue

            if stats is not None:
                stats["data_frames"] += 1
            pos += frame_len

            if decompress_err == "bad_payload":
                yield (
                    {
                        "raw_record": None,
                        "raw_payload": _decode_raw_payload(raw_payload_bytes),
                        "source_offset": frame_offset,
                        "seq": seq,
                        "msg_type": msg_type,
                        "parse_error": "ERR_BAD_PAYLOAD",
                        "protocol_version": protocol_version,
                        "tenant_id": tenant_id,
                        "flags": int(flags),
                    },
                    next_offset,
                )
                continue

            try:
                payload_text = payload_bytes.decode("utf-8")
            except UnicodeDecodeError:
                yield (
                    {
                        "raw_record": None,
                        "raw_payload": _decode_raw_payload(payload_bytes),
                        "source_offset": frame_offset,
                        "seq": seq,
                        "msg_type": msg_type,
                        "parse_error": "ERR_BAD_PAYLOAD",
                        "protocol_version": protocol_version,
                        "tenant_id": tenant_id,
                        "flags": int(flags),
                    },
                    next_offset,
                )
                continue

            raw_record, parse_err = _parse_payload_text(payload_text, msg_type)
            yield (
                {
                    "raw_record": raw_record,
                    "raw_payload": payload_text[:1024],
                    "source_offset": frame_offset,
                    "seq": seq,
                    "msg_type": msg_type,
                    "parse_error": parse_err,
                    "protocol_version": protocol_version,
                    "tenant_id": tenant_id,
                    "flags": int(flags),
                },
                next_offset,
            )
    finally:
        if own_file:
            fh.close()


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析 SFB1/SFB2 二进制帧。每次 yield 一条业务帧（跳过 msg_type==3 的控制帧）。"""
    for item, _cursor in iter_binary_frames_with_cursor(source, chunk_size=chunk_size, stats=stats):
        yield item


def iter_text_records_with_cursor(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
    start_offset: int = 0,
    start_line_no: int = 0,
) -> Iterator[tuple[dict, int]]:
    """逐行流式解析混合文本日志，返回 (record_dict, next_byte_offset)。"""
    _init_text_stats(stats)
    own_file = isinstance(source, (str, Path))
    fh: BinaryIO = open(source, "rb") if own_file else source
    try:
        if start_offset > 0:
            fh.seek(start_offset)
        byte_offset = start_offset
        line_no = start_line_no

        while True:
            raw_line = fh.readline()
            if not raw_line:
                break
            byte_offset += len(raw_line)
            line_no += 1
            if stats is not None:
                stats["total_lines"] += 1

            trimmed_bytes = raw_line.rstrip(b"\r\n")
            try:
                line_text = trimmed_bytes.decode("utf-8")
            except UnicodeDecodeError:
                if stats is not None:
                    stats["encoding_fallbacks"] += 1
                try:
                    line_text = trimmed_bytes.decode("gb18030")
                except UnicodeDecodeError:
                    line_text = trimmed_bytes.decode("utf-8", errors="replace")

            stripped = line_text.strip()
            if not stripped or stripped.startswith("#"):
                if stats is not None:
                    stats["blank_or_comment_lines"] += 1
                continue

            if stripped.startswith("{"):
                raw_record, parse_err = _parse_payload_text(stripped, msg_type=1)
            else:
                raw_record, parse_err = _parse_payload_text(stripped, msg_type=2)

            if parse_err is not None and stats is not None:
                stats["parse_errors"] += 1

            yield (
                {
                    "raw_record": raw_record,
                    "raw_payload": stripped[:1024],
                    "source_offset": line_no,
                    "parse_error": parse_err,
                },
                byte_offset,
            )
    finally:
        if own_file:
            fh.close()


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合文本日志。"""
    for item, _cursor in iter_text_records_with_cursor(source, stats=stats):
        yield item


def is_binary_sfb_path(path: Path) -> bool:
    return ".sfb" in path.name.lower()


def is_supported_source_path(path: Path) -> bool:
    return is_binary_sfb_path(path) or path.suffix.lower() in TEXT_EXTENSIONS


def expand_sources(sources: list[str | Path]) -> list[tuple[Path, str]]:
    """确定性展开文件与目录列表，返回 (实际文件路径, 规范 source_file 名称) 列表。"""
    entries: list[tuple[Path, str]] = []
    for raw_src in sources:
        p = Path(raw_src)
        if not p.exists():
            raise FileNotFoundError(f"Source path does not exist: {raw_src}")
        if p.is_file():
            entries.append((p, p.name))
        elif p.is_dir():
            collected: list[tuple[str, Path]] = []
            for root, dirs, files in os.walk(p):
                dirs.sort()
                files.sort()
                root_path = Path(root)
                for fname in files:
                    fp = root_path / fname
                    if is_supported_source_path(fp):
                        rel = fp.relative_to(p).as_posix()
                        collected.append((rel, fp))
            collected.sort(key=lambda item: item[0])
            for rel, fp in collected:
                entries.append((fp, rel))
    return entries


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录（按路径字典序确定性展开）。"""
    _init_binary_stats(stats)
    _init_text_stats(stats)
    for file_path, source_label in expand_sources(sources):
        if is_binary_sfb_path(file_path):
            for rec in iter_binary_frames(file_path, stats=stats):
                rec["source_file"] = source_label
                yield rec
        elif file_path.suffix.lower() in TEXT_EXTENSIONS:
            for rec in iter_text_records(file_path, stats=stats):
                rec["source_file"] = source_label
                yield rec
