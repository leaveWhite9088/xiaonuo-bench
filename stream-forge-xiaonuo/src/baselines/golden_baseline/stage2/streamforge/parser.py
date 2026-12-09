# -*- coding: utf-8 -*-
"""模块一（Stage 2 黄金基线 · xiaonuo-v5.0）：高性能有界流式协议解析器（支持 SFB1+SFB2 跨版本混合流、深度嵌套/超长行/短前缀防御）。"""
from __future__ import annotations

import json
from pathlib import Path
import re
import struct
from typing import Any, BinaryIO, Iterator
import zlib

HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER_STRUCT.size  # 18 bytes
CRC_SIZE = 4
MAGIC_V1 = b"SFB1"
MAGIC_V2 = b"SFB2"
MAX_PAYLOAD_LEN = 65536
MAX_TENANT_LEN = 64
MAX_DECOMPRESSED_BYTES = 2 * 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_TEXT_LINE_BYTES = 131072
FLAG_GZIP = 0x0001
VALID_MSG_TYPES = (1, 2, 3)
TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class _DecompressionLimitError(ValueError):
    """单帧解压超出协议上限。"""


def _exceeds_json_depth(text: str, max_depth: int = MAX_JSON_DEPTH) -> bool:
    """C-speed 快路径 + 字符串感知 JSON 嵌套深度预检，拦截深度嵌套 JSON 炸弹。"""
    if text.count("{") + text.count("[") <= max_depth:
        return False
    depth = 0
    in_str = False
    escaped = False
    for ch in text:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{" or ch == "[":
            depth += 1
            if depth > max_depth:
                return True
        elif ch == "}" or ch == "]":
            if depth > 0:
                depth -= 1
    return False


def _safe_gzip_decompress(raw: bytes, max_bytes: int = MAX_DECOMPRESSED_BYTES) -> bytes:
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    chunks: list[bytes] = []
    total = 0
    step = 16384
    mv = memoryview(raw)
    try:
        for pos in range(0, len(raw), step):
            remaining = max_bytes - total
            piece = dec.decompress(mv[pos : pos + step], remaining + 1)
            total += len(piece)
            if total > max_bytes or dec.unconsumed_tail:
                raise _DecompressionLimitError(f"decompressed payload exceeded {max_bytes} bytes")
            if piece:
                chunks.append(piece)
        tail = dec.flush(max_bytes - total + 1)
        total += len(tail)
        if total > max_bytes:
            raise _DecompressionLimitError(f"decompressed payload exceeded {max_bytes} bytes")
        if tail:
            chunks.append(tail)
        if not dec.eof:
            raise zlib.error("truncated gzip stream")
    finally:
        mv.release()
    return b"".join(chunks)


def _find_next_magic(buf: bytearray, start: int = 0) -> int:
    i1 = buf.find(MAGIC_V1, start)
    i2 = buf.find(MAGIC_V2, start)
    if i1 < 0:
        return i2
    if i2 < 0:
        return i1
    return i1 if i1 < i2 else i2


def _is_truncated_magic_tail(tail: bytes) -> bool:
    if not tail:
        return False
    if len(tail) <= 3 and (MAGIC_V1.startswith(tail) or MAGIC_V2.startswith(tail)):
        return True
    if tail.endswith(b"SFB"):
        return True
    return False


def parse_kv_line(text: str) -> dict[str, str] | None:
    s = text.strip()
    if not s:
        return None
    if '"' not in s and "\\" not in s:
        out: dict[str, str] = {}
        for tok in s.split():
            eq = tok.find("=")
            if eq <= 0:
                return None
            out[tok[:eq]] = tok[eq + 1 :]
        return out if out else None

    out = {}
    n = len(s)
    i = 0
    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break
        eq = s.find("=", i)
        if eq <= i:
            return None
        key = s[i:eq].strip()
        if not key or any(ch.isspace() for ch in key):
            return None
        i = eq + 1
        if i < n and s[i] == '"':
            i += 1
            chars: list[str] = []
            closed = False
            while i < n:
                ch = s[i]
                if ch == "\\" and i + 1 < n:
                    chars.append(s[i + 1])
                    i += 2
                    continue
                if ch == '"':
                    closed = True
                    i += 1
                    break
                chars.append(ch)
                i += 1
            if not closed:
                return None
            val = "".join(chars)
        else:
            start = i
            while i < n and not s[i].isspace():
                i += 1
            val = s[start:i]
        out[key] = val
    return out if out else None


def _decode_line_bytes(raw: bytes) -> tuple[str, bool]:
    try:
        return raw.decode("utf-8"), False
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gb18030"), True
    except UnicodeDecodeError:
        pass
    return raw.decode("utf-8", errors="replace"), True


def _parse_payload_text(text: str, msg_type: int) -> tuple[dict[str, Any] | None, str | None]:
    stripped = text.strip()
    if msg_type == 1:
        if _exceeds_json_depth(stripped):
            return None, "ERR_INVALID_JSON"
        try:
            obj = json.loads(stripped)
            if not isinstance(obj, dict):
                return None, "ERR_INVALID_JSON"
            return obj, None
        except Exception:
            return None, "ERR_INVALID_JSON"
    if msg_type == 2:
        kv = parse_kv_line(stripped)
        if kv is None:
            return None, "ERR_INVALID_KV"
        return kv, None
    return None, "ERR_UNKNOWN_TYPE"


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
    *,
    start_offset: int = 0,
) -> Iterator[dict[str, Any]]:
    """游标压缩式有界滑动缓冲区流式拆帧器（同时支持 SFB1 与 SFB2 跨版本混合流）。"""
    st = stats if stats is not None else {}
    st.setdefault("total_frames", 0)
    st.setdefault("control_frames", 0)
    st.setdefault("corrupt_frames", 0)
    st.setdefault("data_frames", 0)

    read_size = max(1, min(65536, int(chunk_size)))
    owned_fh: BinaryIO | None = None
    if isinstance(source, (str, Path)):
        owned_fh = open(source, "rb")
        fh: BinaryIO = owned_fh
        if start_offset > 0:
            fh.seek(start_offset)
    else:
        fh = source

    buf = bytearray()
    pos = 0
    buf_base_offset = start_offset
    eof = False

    def _compact() -> None:
        nonlocal pos, buf_base_offset
        if pos > 0:
            del buf[:pos]
            buf_base_offset += pos
            pos = 0

    def _fill(min_bytes: int) -> None:
        nonlocal eof
        if len(buf) - pos >= min_bytes:
            return
        if pos > 0:
            _compact()
        while not eof and len(buf) - pos < min_bytes:
            chunk = fh.read(read_size)
            if not chunk:
                eof = True
                break
            buf.extend(chunk)

    try:
        while True:
            _fill(HEADER_SIZE)
            avail = len(buf) - pos
            if avail <= 0:
                break

            magic_idx = _find_next_magic(buf, pos)
            if magic_idx < 0:
                if eof:
                    tail = bytes(buf[pos:])
                    if _is_truncated_magic_tail(tail):
                        st["corrupt_frames"] += 1
                    pos = len(buf)
                    break
                keep = min(3, avail)
                pos = len(buf) - keep
                _compact()
                continue
            if magic_idx > pos:
                pos = magic_idx
                _fill(HEADER_SIZE)
                if len(buf) - pos < HEADER_SIZE:
                    if eof:
                        st["corrupt_frames"] += 1
                        pos = len(buf)
                        break
                    continue

            magic, version, msg_type, flags, ext_field, seq, payload_len = HEADER_STRUCT.unpack_from(buf, pos)
            if magic == MAGIC_V1:
                if version != 1 or msg_type not in VALID_MSG_TYPES or payload_len > MAX_PAYLOAD_LEN:
                    st["corrupt_frames"] += 1
                    pos += 1
                    if pos >= 32768:
                        _compact()
                    continue
                tenant_len = 0
            elif magic == MAGIC_V2:
                if (
                    version != 2
                    or msg_type not in VALID_MSG_TYPES
                    or ext_field < 1
                    or ext_field > MAX_TENANT_LEN
                    or payload_len > MAX_PAYLOAD_LEN
                ):
                    st["corrupt_frames"] += 1
                    pos += 1
                    if pos >= 32768:
                        _compact()
                    continue
                tenant_len = ext_field
            else:
                st["corrupt_frames"] += 1
                pos += 1
                if pos >= 32768:
                    _compact()
                continue

            body_start = pos + HEADER_SIZE + tenant_len
            crc_start = body_start + payload_len
            total_len = HEADER_SIZE + tenant_len + payload_len + CRC_SIZE
            _fill(total_len)
            if len(buf) - pos < total_len:
                st["corrupt_frames"] += 1
                next_magic = _find_next_magic(buf, pos + 1)
                if next_magic > pos:
                    pos = next_magic
                    continue
                pos = len(buf)
                break

            body_start = pos + HEADER_SIZE + tenant_len
            crc_start = body_start + payload_len
            with memoryview(buf) as mv:
                expected_crc = zlib.crc32(mv[pos:crc_start]) & 0xFFFFFFFF
            actual_crc = struct.unpack_from(">I", buf, crc_start)[0]
            if actual_crc != expected_crc:
                st["corrupt_frames"] += 1
                pos += 1
                if pos >= 32768:
                    _compact()
                continue

            if version == 2:
                try:
                    tenant_id = bytes(buf[pos + HEADER_SIZE : body_start]).decode("utf-8")
                except UnicodeDecodeError:
                    st["corrupt_frames"] += 1
                    pos += 1
                    if pos >= 32768:
                        _compact()
                    continue
                if not TENANT_RE.match(tenant_id):
                    st["corrupt_frames"] += 1
                    pos += 1
                    if pos >= 32768:
                        _compact()
                    continue
            else:
                tenant_id = "default"

            frame_offset = buf_base_offset + pos
            raw_payload_bytes = bytes(buf[body_start:crc_start])
            pos += total_len
            next_offset = buf_base_offset + pos
            if pos >= 32768:
                _compact()

            if msg_type == 3:
                st["total_frames"] += 1
                st["control_frames"] += 1
                continue

            parse_err: str | None = None
            raw_record: dict[str, Any] | None = None
            payload_text = ""
            if flags & FLAG_GZIP:
                try:
                    raw_payload_bytes = _safe_gzip_decompress(raw_payload_bytes, MAX_DECOMPRESSED_BYTES)
                except _DecompressionLimitError:
                    st["corrupt_frames"] += 1
                    continue
                except Exception:
                    parse_err = "ERR_BAD_PAYLOAD"
                    payload_text = raw_payload_bytes[:256].hex()

            st["total_frames"] += 1
            st["data_frames"] += 1
            if parse_err is None:
                try:
                    payload_text, _ = _decode_line_bytes(raw_payload_bytes)
                    raw_record, parse_err = _parse_payload_text(payload_text, msg_type)
                except Exception:
                    parse_err = "ERR_BAD_PAYLOAD"
                    payload_text = raw_payload_bytes[:256].hex()

            yield {
                "raw_record": raw_record,
                "raw_payload": payload_text[:1024],
                "source_offset": frame_offset,
                "next_offset": next_offset,
                "seq": seq,
                "msg_type": msg_type,
                "flags": flags,
                "protocol_version": version,
                "tenant_id": tenant_id,
                "parse_error": parse_err,
            }
    finally:
        if owned_fh is not None:
            owned_fh.close()


def _iter_bounded_lines(fh: BinaryIO, max_line_bytes: int = MAX_TEXT_LINE_BYTES) -> Iterator[tuple[bytes, int, bool]]:
    """有界按块行切分器：对超长无换行垃圾行流式丢弃主体并保留前 1024 字节样本，避免峰值内存暴涨。"""
    buf = bytearray()
    oversized = False
    oversized_sample = b""
    oversized_len = 0

    while True:
        chunk = fh.read(65536)
        if not chunk:
            if oversized:
                if oversized_len > 0:
                    yield oversized_sample, oversized_len, True
            elif buf:
                yield bytes(buf), len(buf), False
            break

        if oversized:
            nl = chunk.find(b"\n")
            if nl < 0:
                oversized_len += len(chunk)
                continue
            oversized_len += nl + 1
            yield oversized_sample, oversized_len, True
            oversized = False
            oversized_sample = b""
            oversized_len = 0
            chunk = chunk[nl + 1 :]
            if not chunk:
                continue

        buf.extend(chunk)
        start = 0
        while True:
            nl = buf.find(b"\n", start)
            if nl < 0:
                rem = len(buf) - start
                if rem > max_line_bytes:
                    oversized = True
                    oversized_sample = bytes(buf[start : start + 1024])
                    oversized_len = rem
                    buf.clear()
                elif start > 0:
                    del buf[:start]
                break
            line_len = nl + 1 - start
            if line_len > max_line_bytes:
                yield bytes(buf[start : start + 1024]), line_len, True
            else:
                yield bytes(buf[start : nl + 1]), line_len, False
            start = nl + 1


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
    *,
    start_offset: int = 0,
    start_lineno: int = 0,
) -> Iterator[dict[str, Any]]:
    st = stats if stats is not None else {}
    st.setdefault("total_lines", 0)
    st.setdefault("encoding_fallbacks", 0)
    st.setdefault("blank_or_comment_lines", 0)
    st.setdefault("parse_errors", 0)

    owned_fh: BinaryIO | None = None
    if isinstance(source, (str, Path)):
        owned_fh = open(source, "rb")
        fh: BinaryIO = owned_fh
        if start_offset > 0:
            fh.seek(start_offset)
    else:
        fh = source

    lineno = int(start_lineno)
    byte_pos = start_offset
    try:
        for raw_line, line_byte_len, is_oversized in _iter_bounded_lines(fh):
            lineno += 1
            byte_pos += line_byte_len
            st["total_lines"] += 1

            if is_oversized:
                text, used_fb = _decode_line_bytes(raw_line)
                if used_fb:
                    st["encoding_fallbacks"] += 1
                st["parse_errors"] += 1
                yield {
                    "raw_record": None,
                    "raw_payload": text.strip()[:1024],
                    "source_offset": lineno,
                    "next_offset": byte_pos,
                    "tenant_id": "default",
                    "parse_error": "ERR_LINE_TOO_LONG",
                }
                continue

            trimmed_b = raw_line.strip()
            if not trimmed_b or trimmed_b.startswith(b"#"):
                st["blank_or_comment_lines"] += 1
                continue

            text, used_fb = _decode_line_bytes(trimmed_b)
            if used_fb:
                st["encoding_fallbacks"] += 1

            stripped = text.strip()
            if not stripped or stripped.startswith("#"):
                st["blank_or_comment_lines"] += 1
                continue

            raw_record: dict[str, Any] | None = None
            parse_err: str | None = None
            if stripped.startswith("{"):
                if _exceeds_json_depth(stripped):
                    parse_err = "ERR_INVALID_JSON"
                else:
                    try:
                        obj = json.loads(stripped)
                        if isinstance(obj, dict):
                            raw_record = obj
                        else:
                            parse_err = "ERR_INVALID_JSON"
                    except Exception:
                        parse_err = "ERR_INVALID_JSON"
            else:
                kv = parse_kv_line(stripped)
                if kv is not None:
                    raw_record = kv
                else:
                    parse_err = "ERR_INVALID_KV"

            if parse_err is not None:
                st["parse_errors"] += 1

            yield {
                "raw_record": raw_record,
                "raw_payload": stripped[:1024],
                "source_offset": lineno,
                "next_offset": byte_pos,
                "tenant_id": "default",
                "parse_error": parse_err,
            }
    finally:
        if owned_fh is not None:
            owned_fh.close()


def discover_source_files(sources: list[str | Path]) -> list[tuple[Path, str]]:
    found: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for src in sources:
        p = Path(src).resolve()
        if p.is_dir():
            candidates = sorted((f for f in p.rglob("*") if f.is_file()), key=lambda x: x.as_posix())
        elif p.is_file():
            candidates = [p]
        else:
            raise FileNotFoundError(f"输入源不存在: {src}")
        for fp in candidates:
            if fp in seen:
                continue
            name_low = fp.name.lower()
            if ".sfb" in name_low:
                seen.add(fp)
                found.append((fp, "binary"))
            elif fp.suffix.lower() in (".log", ".txt", ".ndjson"):
                seen.add(fp)
                found.append((fp, "text"))
    return found


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict[str, Any]]:
    st = stats if stats is not None else {}
    for fp, kind in discover_source_files(sources):
        gen = iter_binary_frames(fp, stats=st) if kind == "binary" else iter_text_records(fp, stats=st)
        for rec in gen:
            rec["source_file"] = fp.name
            yield rec
