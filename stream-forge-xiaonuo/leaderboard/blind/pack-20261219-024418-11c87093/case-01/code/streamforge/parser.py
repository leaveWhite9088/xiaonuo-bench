# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（SFB1/SFB2 混合二进制帧与混合编码文本日志）。"""
from __future__ import annotations

import json
from pathlib import Path
import re
import struct
from typing import Any, BinaryIO, Callable, Iterator
import zlib

HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER_STRUCT.size  # 18
CRC_SIZE = 4
MIN_FRAME_SIZE = HEADER_SIZE + CRC_SIZE  # 22

MAGIC_SFB1 = b"SFB1"
MAGIC_SFB2 = b"SFB2"
VERSION_SFB1 = 1
VERSION_SFB2 = 2
FLAG_GZIP = 0x0001
FLAG_HIGH_PRIO = 0x0002
MAX_TENANT_LEN = 64
MAX_COMPRESSED_PAYLOAD = 65536
MAX_DECOMPRESSED_PAYLOAD = 2_097_152
MAX_RAW_PAYLOAD_CHARS = 1024

TENANT_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}", re.ASCII)
TEXT_SUFFIXES = (".log", ".txt", ".ndjson")


class _DecompressLimitExceeded(Exception):
    """单帧解压后字节数超出协议上限。"""


def is_valid_tenant_id(value: Any) -> bool:
    return isinstance(value, str) and TENANT_ID_RE.fullmatch(value) is not None


def _init_binary_stats(stats: dict[str, int] | None) -> dict[str, int] | None:
    if stats is not None:
        stats.setdefault("total_frames", 0)
        stats.setdefault("control_frames", 0)
        stats.setdefault("corrupt_frames", 0)
        stats.setdefault("data_frames", 0)
    return stats


def _init_text_stats(stats: dict[str, int] | None) -> dict[str, int] | None:
    if stats is not None:
        stats.setdefault("total_lines", 0)
        stats.setdefault("encoding_fallbacks", 0)
        stats.setdefault("blank_or_comment_lines", 0)
        stats.setdefault("parse_errors", 0)
    return stats


def _safe_gzip_decompress(data: bytes, max_bytes: int = MAX_DECOMPRESSED_PAYLOAD) -> bytes:
    """带解压上限保护的流式 gzip 解压，防止压缩炸弹耗尽内存。"""
    if not data:
        raise zlib.error("empty gzip payload")

    out = bytearray()
    remaining_input = data
    while remaining_input:
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        pending = remaining_input
        while pending:
            allowed = max_bytes - len(out) + 1
            if allowed <= 0:
                raise _DecompressLimitExceeded("decompressed payload exceeds protocol limit")
            chunk = decomp.decompress(pending, allowed)
            out.extend(chunk)
            if len(out) > max_bytes:
                raise _DecompressLimitExceeded("decompressed payload exceeds protocol limit")
            pending = decomp.unconsumed_tail
            if decomp.eof:
                break
        if not decomp.eof:
            raise zlib.error("truncated gzip stream")
        leftover = decomp.unused_data
        if leftover:
            if leftover.startswith(b"\x1f\x8b"):
                remaining_input = leftover
            else:
                raise zlib.error("trailing garbage after gzip stream")
        else:
            break
    return bytes(out)


def parse_kv_line(text: str) -> tuple[dict[str, str] | None, str | None]:
    """解析空格分隔的 key=value 行，支持双引号包裹与反斜杠转义。"""
    n = len(text)
    i = 0
    result: dict[str, str] = {}

    while i < n:
        while i < n and text[i] in " \t\r\n":
            i += 1
        if i >= n:
            break

        key_start = i
        while i < n and text[i] not in "= \t\r\n":
            i += 1
        key = text[key_start:i]
        if not key or i >= n or text[i] != "=":
            return None, "ERR_INVALID_KV"
        i += 1  # skip '='

        if i < n and text[i] == '"':
            i += 1  # skip opening quote
            buf: list[str] = []
            closed = False
            while i < n:
                ch = text[i]
                if ch == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt in ('"', "\\"):
                        buf.append(nxt)
                    elif nxt == "n":
                        buf.append("\n")
                    elif nxt == "r":
                        buf.append("\r")
                    elif nxt == "t":
                        buf.append("\t")
                    else:
                        buf.append(nxt)
                    i += 2
                elif ch == '"':
                    closed = True
                    i += 1
                    break
                else:
                    buf.append(ch)
                    i += 1
            if not closed:
                return None, "ERR_INVALID_KV"
            if i < n and text[i] not in " \t\r\n":
                return None, "ERR_INVALID_KV"
            result[key] = "".join(buf)
        else:
            val_start = i
            while i < n and text[i] not in " \t\r\n":
                i += 1
            val = text[val_start:i]
            if not val:
                return None, "ERR_INVALID_KV"
            result[key] = val

    if not result:
        return None, "ERR_INVALID_KV"
    return result, None


def _decode_frame_payload(
    msg_type: int,
    flags: int,
    body_bytes: bytes,
) -> tuple[dict[str, Any] | None, str, str | None]:
    """解压并解析 SFB1/SFB2 业务负载，返回 (raw_record, raw_payload, parse_error)。

    若压缩炸弹超出上限，抛出 _DecompressLimitExceeded 交由调用方计入 corrupt_frames。
    """
    if flags & FLAG_GZIP:
        try:
            raw_bytes = _safe_gzip_decompress(body_bytes, MAX_DECOMPRESSED_PAYLOAD)
        except _DecompressLimitExceeded:
            raise
        except (zlib.error, OSError, ValueError):
            preview = body_bytes.decode("utf-8", errors="replace")[:MAX_RAW_PAYLOAD_CHARS]
            return None, preview, "ERR_BAD_PAYLOAD"
    else:
        raw_bytes = body_bytes

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        preview = raw_bytes.decode("utf-8", errors="replace")[:MAX_RAW_PAYLOAD_CHARS]
        return None, preview, "ERR_BAD_PAYLOAD"

    preview = text[:MAX_RAW_PAYLOAD_CHARS]

    if msg_type == 1:
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return None, preview, "ERR_INVALID_JSON"
        if not isinstance(obj, dict):
            return None, preview, "ERR_INVALID_JSON"
        return obj, preview, None

    if msg_type == 2:
        obj_kv, err = parse_kv_line(text.strip())
        if err is not None:
            return None, preview, err
        return obj_kv, preview, None

    return None, preview, "ERR_BAD_PAYLOAD"


def _find_next_magic(buf: bytearray, pos: int) -> int:
    i1 = buf.find(MAGIC_SFB1, pos)
    i2 = buf.find(MAGIC_SFB2, pos)
    if i1 == -1:
        return i2
    if i2 == -1:
        return i1
    return i1 if i1 < i2 else i2


def _has_trailing_magic_prefix(tail: bytes | bytearray) -> bool:
    """检查流尾是否存在被截断的短魔数前缀（S / SF / SFB）。"""
    if not tail:
        return False
    if len(tail) < 4 and (MAGIC_SFB1.startswith(tail) or MAGIC_SFB2.startswith(tail)):
        return True
    if tail.endswith(b"SFB") or tail.endswith(b"SF"):
        return True
    return False


FrameDecoder = Callable[
    [bytearray, int, bool, dict[str, int] | None],
    tuple[str, int, dict[str, Any] | None],
]


def _decode_sfb1_at(
    buf: bytearray,
    pos: int,
    eof: bool,
    stats: dict[str, int] | None,
) -> tuple[str, int, dict[str, Any] | None]:
    avail = len(buf) - pos
    if avail < HEADER_SIZE:
        if eof:
            if stats is not None:
                stats["corrupt_frames"] += 1
            return "skip_eof", 1, None
        return "need_more", 0, None

    magic, version, msg_type, flags, _reserved, seq, payload_len = HEADER_STRUCT.unpack_from(buf, pos)
    if (
        magic != MAGIC_SFB1
        or version != VERSION_SFB1
        or msg_type not in (1, 2, 3)
        or payload_len > MAX_COMPRESSED_PAYLOAD
    ):
        if stats is not None:
            stats["corrupt_frames"] += 1
        return "skip", 1, None

    frame_len = HEADER_SIZE + payload_len + CRC_SIZE
    if avail < frame_len:
        if eof:
            if stats is not None:
                stats["corrupt_frames"] += 1
            return "skip_eof", 1, None
        return "need_more", 0, None

    crc_end = pos + HEADER_SIZE + payload_len
    expected_crc = struct.unpack_from(">I", buf, crc_end)[0]
    actual_crc = zlib.crc32(memoryview(buf)[pos:crc_end]) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        if stats is not None:
            stats["corrupt_frames"] += 1
        return "skip", 1, None

    if msg_type == 3:
        if stats is not None:
            stats["total_frames"] += 1
            stats["control_frames"] += 1
        return "control", frame_len, None

    body_bytes = bytes(memoryview(buf)[pos + HEADER_SIZE:crc_end])
    try:
        raw_record, raw_payload, parse_error = _decode_frame_payload(msg_type, flags, body_bytes)
    except _DecompressLimitExceeded:
        if stats is not None:
            stats["corrupt_frames"] += 1
        return "skip", frame_len, None

    if stats is not None:
        stats["total_frames"] += 1
        stats["data_frames"] += 1

    rec = {
        "raw_record": raw_record,
        "raw_payload": raw_payload,
        "source_offset": 0,
        "seq": seq,
        "msg_type": msg_type,
        "parse_error": parse_error,
        "protocol_version": VERSION_SFB1,
        "tenant_id": "default",
        "flags": flags,
    }
    return "data", frame_len, rec


def _decode_sfb2_at(
    buf: bytearray,
    pos: int,
    eof: bool,
    stats: dict[str, int] | None,
) -> tuple[str, int, dict[str, Any] | None]:
    avail = len(buf) - pos
    if avail < HEADER_SIZE:
        if eof:
            if stats is not None:
                stats["corrupt_frames"] += 1
            return "skip_eof", 1, None
        return "need_more", 0, None

    magic, version, msg_type, flags, tenant_len, seq, payload_len = HEADER_STRUCT.unpack_from(buf, pos)
    if (
        magic != MAGIC_SFB2
        or version != VERSION_SFB2
        or msg_type not in (1, 2, 3)
        or not (1 <= tenant_len <= MAX_TENANT_LEN)
        or payload_len > MAX_COMPRESSED_PAYLOAD
    ):
        if stats is not None:
            stats["corrupt_frames"] += 1
        return "skip", 1, None

    frame_len = HEADER_SIZE + tenant_len + payload_len + CRC_SIZE
    if avail < frame_len:
        if eof:
            if stats is not None:
                stats["corrupt_frames"] += 1
            return "skip_eof", 1, None
        return "need_more", 0, None

    crc_end = pos + HEADER_SIZE + tenant_len + payload_len
    expected_crc = struct.unpack_from(">I", buf, crc_end)[0]
    actual_crc = zlib.crc32(memoryview(buf)[pos:crc_end]) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        if stats is not None:
            stats["corrupt_frames"] += 1
        return "skip", 1, None

    tenant_start = pos + HEADER_SIZE
    tenant_end = tenant_start + tenant_len
    try:
        tenant_id = bytes(memoryview(buf)[tenant_start:tenant_end]).decode("utf-8")
    except UnicodeDecodeError:
        if stats is not None:
            stats["corrupt_frames"] += 1
        return "skip", 1, None

    if not is_valid_tenant_id(tenant_id):
        if stats is not None:
            stats["corrupt_frames"] += 1
        return "skip", 1, None

    if msg_type == 3:
        if stats is not None:
            stats["total_frames"] += 1
            stats["control_frames"] += 1
        return "control", frame_len, None

    body_bytes = bytes(memoryview(buf)[tenant_end:crc_end])
    try:
        raw_record, raw_payload, parse_error = _decode_frame_payload(msg_type, flags, body_bytes)
    except _DecompressLimitExceeded:
        if stats is not None:
            stats["corrupt_frames"] += 1
        return "skip", frame_len, None

    if stats is not None:
        stats["total_frames"] += 1
        stats["data_frames"] += 1

    rec = {
        "raw_record": raw_record,
        "raw_payload": raw_payload,
        "source_offset": 0,
        "seq": seq,
        "msg_type": msg_type,
        "parse_error": parse_error,
        "protocol_version": VERSION_SFB2,
        "tenant_id": tenant_id,
        "flags": flags,
    }
    return "data", frame_len, rec


FRAME_DECODERS: dict[bytes, FrameDecoder] = {
    MAGIC_SFB1: _decode_sfb1_at,
    MAGIC_SFB2: _decode_sfb2_at,
}


def iter_binary_frames_with_pos(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict[str, int] | None = None,
    start_offset: int = 0,
    on_progress: Callable[[int], None] | None = None,
) -> Iterator[tuple[dict[str, Any], int]]:
    """内部跨版本（SFB1/SFB2）流式二进制帧生成器，产出 (record_dict, next_byte_offset)。"""
    _init_binary_stats(stats)
    read_size = max(1, int(chunk_size))
    owned = False
    fh: BinaryIO
    if isinstance(source, (str, Path)):
        fh = open(source, "rb")
        owned = True
    else:
        fh = source

    try:
        if start_offset > 0:
            fh.seek(start_offset)
        buf = bytearray()
        buf_offset = start_offset
        pos = 0
        eof = False
        saw_truncated_magic = False

        while True:
            while pos < len(buf):
                head4 = bytes(buf[pos:pos + 4])
                decoder = FRAME_DECODERS.get(head4)
                if decoder is None:
                    nxt = _find_next_magic(buf, pos)
                    if nxt == -1:
                        if not eof:
                            keep = min(3, len(buf) - pos)
                            pos = len(buf) - keep
                            break
                        tail = buf[pos:]
                        if not saw_truncated_magic and _has_trailing_magic_prefix(tail):
                            if stats is not None:
                                stats["corrupt_frames"] += 1
                        pos = len(buf)
                        break
                    pos = nxt
                    decoder = FRAME_DECODERS[bytes(buf[pos:pos + 4])]

                action, advance, rec = decoder(buf, pos, eof, stats)
                if action == "need_more":
                    break
                frame_start = buf_offset + pos
                if action == "skip_eof":
                    saw_truncated_magic = True
                    pos += advance
                    continue
                if action == "skip":
                    pos += advance
                    if on_progress is not None:
                        on_progress(buf_offset + pos)
                    continue
                pos += advance
                next_off = buf_offset + pos
                if on_progress is not None:
                    on_progress(next_off)
                if action == "data" and rec is not None:
                    rec["source_offset"] = frame_start
                    yield rec, next_off

            if pos > 0:
                if pos >= len(buf):
                    buf_offset += len(buf)
                    buf.clear()
                    pos = 0
                elif pos >= 65536 or pos * 2 >= len(buf):
                    buf_offset += pos
                    del buf[:pos]
                    pos = 0

            if eof:
                if on_progress is not None:
                    on_progress(buf_offset + len(buf))
                break

            chunk = fh.read(read_size)
            if not chunk:
                eof = True
            else:
                buf.extend(chunk)
    finally:
        if owned:
            fh.close()


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析 SFB1/SFB2 混合二进制帧（跳过 msg_type==3 的控制帧）。"""
    for rec, _next_off in iter_binary_frames_with_pos(source, chunk_size=chunk_size, stats=stats):
        yield rec


def iter_text_records_with_pos(
    source: str | Path | BinaryIO,
    stats: dict[str, int] | None = None,
    start_byte_offset: int = 0,
    start_line_no: int = 0,
    on_progress: Callable[[int, int], None] | None = None,
) -> Iterator[tuple[dict[str, Any], int, int]]:
    """内部流式文本日志生成器，产出 (record_dict, next_byte_offset, line_no)。"""
    _init_text_stats(stats)
    owned = False
    fh: BinaryIO
    if isinstance(source, (str, Path)):
        fh = open(source, "rb")
        owned = True
    else:
        fh = source

    try:
        if start_byte_offset > 0:
            fh.seek(start_byte_offset)
        cur_byte = start_byte_offset
        line_no = start_line_no

        while True:
            raw_line = fh.readline()
            if not raw_line:
                if on_progress is not None:
                    on_progress(cur_byte, line_no)
                break
            cur_byte += len(raw_line)
            line_no += 1
            if stats is not None:
                stats["total_lines"] += 1

            stripped_bytes = raw_line.strip()
            if not stripped_bytes or stripped_bytes.startswith(b"#"):
                if stats is not None:
                    stats["blank_or_comment_lines"] += 1
                if on_progress is not None:
                    on_progress(cur_byte, line_no)
                continue

            try:
                decoded = raw_line.decode("utf-8")
            except UnicodeDecodeError:
                if stats is not None:
                    stats["encoding_fallbacks"] += 1
                try:
                    decoded = raw_line.decode("gb18030")
                except UnicodeDecodeError:
                    decoded = raw_line.decode("utf-8", errors="replace")

            text = decoded.strip()
            preview = text[:MAX_RAW_PAYLOAD_CHARS]
            raw_record: dict[str, Any] | None = None
            parse_error: str | None = None

            if text.startswith("{"):
                try:
                    obj = json.loads(text)
                    if isinstance(obj, dict):
                        raw_record = obj
                    else:
                        parse_error = "ERR_INVALID_JSON"
                except (json.JSONDecodeError, ValueError):
                    parse_error = "ERR_INVALID_JSON"
            else:
                obj_kv, err = parse_kv_line(text)
                if err is not None:
                    parse_error = err
                else:
                    raw_record = obj_kv

            if parse_error is not None and stats is not None:
                stats["parse_errors"] += 1

            rec = {
                "raw_record": raw_record,
                "raw_payload": preview,
                "source_offset": line_no,
                "parse_error": parse_error,
            }
            if on_progress is not None:
                on_progress(cur_byte, line_no)
            yield rec, cur_byte, line_no
    finally:
        if owned:
            fh.close()


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合文本日志。"""
    for rec, _next_byte, _line_no in iter_text_records_with_pos(source, stats=stats):
        yield rec


def classify_source_file(path: Path) -> str | None:
    name_low = path.name.lower()
    if ".sfb" in name_low:
        return "binary"
    if name_low.endswith(TEXT_SUFFIXES):
        return "text"
    return None


def expand_sources(sources: list[str | Path]) -> list[tuple[str, Path, str]]:
    """按路径字典序确定性展开文件与目录，返回 [(source_file, abs_path, kind), ...]。"""
    multi_root = len(sources) > 1
    out: list[tuple[str, Path, str]] = []
    for raw in sources:
        p = Path(raw).resolve()
        if p.is_file():
            kind = classify_source_file(p)
            if kind is not None:
                out.append((p.name, p, kind))
        elif p.is_dir():
            candidates = [c for c in p.rglob("*") if c.is_file()]
            candidates.sort(key=lambda c: str(c.relative_to(p)).replace("\\", "/"))
            for c in candidates:
                kind = classify_source_file(c)
                if kind is None:
                    continue
                rel = str(c.relative_to(p)).replace("\\", "/")
                source_file = f"{p.name}/{rel}" if multi_root else rel
                out.append((source_file, c, kind))
    return out


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录（按路径字典序确定性展开），兼容 SFB1/SFB2 与混合文本。"""
    _init_binary_stats(stats)
    _init_text_stats(stats)
    for source_file, abs_path, kind in expand_sources(sources):
        gen = (
            iter_binary_frames(abs_path, stats=stats)
            if kind == "binary"
            else iter_text_records(abs_path, stats=stats)
        )
        for rec in gen:
            rec["source_file"] = source_file
            yield rec
