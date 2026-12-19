# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取。"""
from __future__ import annotations

import json
from pathlib import Path
import re
import struct
from typing import Any, BinaryIO, Iterator
import zlib

HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER_STRUCT.size  # 18
CRC_SIZE = 4
MAGIC_V1 = b"SFB1"
MAGIC_V2 = b"SFB2"
MAGIC_PREFIX = b"SFB"
MAX_TENANT_LEN = 64
MAX_PAYLOAD_LEN = 65536
MAX_DECOMPRESSED_LEN = 2_097_152
FLAG_GZIP = 0x0001
RAW_PAYLOAD_LIMIT = 1024
TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

TEXT_EXTENSIONS = {".log", ".txt", ".ndjson"}


def parse_kv_line(text: str) -> dict[str, str] | None:
    """解析空格分隔的 key=value 行，支持双引号包裹含空格的值。"""
    s = text.strip()
    if not s:
        return None
    result: dict[str, str] = {}
    n = len(s)
    i = 0
    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break
        eq_pos = s.find("=", i)
        if eq_pos <= i:
            return None
        key = s[i:eq_pos]
        if any(ch.isspace() or ch == '"' for ch in key):
            return None
        i = eq_pos + 1
        if i < n and s[i] == '"':
            i += 1
            val_chars: list[str] = []
            closed = False
            while i < n:
                ch = s[i]
                if ch == "\\" and i + 1 < n:
                    nxt = s[i + 1]
                    if nxt in ('"', "\\"):
                        val_chars.append(nxt)
                        i += 2
                        continue
                if ch == '"':
                    closed = True
                    i += 1
                    break
                val_chars.append(ch)
                i += 1
            if not closed:
                return None
            if i < n and not s[i].isspace():
                return None
            result[key] = "".join(val_chars)
        else:
            start = i
            while i < n and not s[i].isspace():
                i += 1
            result[key] = s[start:i]
    return result if result else None


def _decompress_gzip_bounded(data: bytes, max_len: int) -> tuple[bytes | None, str | None]:
    """受控上限的 gzip 解压，防止压缩炸弹。返回 (bytes, error_kind)。
    error_kind: None 成功, 'overflow' 超出协议上限, 'corrupt' 负载损坏。
    """
    try:
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = dec.decompress(data, max_len + 1)
        if len(out) > max_len or dec.unconsumed_tail:
            return None, "overflow"
        tail = dec.flush(max_len + 1 - len(out))
        if len(out) + len(tail) > max_len or not dec.eof:
            if len(out) + len(tail) > max_len:
                return None, "overflow"
            return None, "corrupt"
        return out + tail, None
    except zlib.error:
        return None, "corrupt"


def _open_binary(source: str | Path | BinaryIO) -> tuple[BinaryIO, bool]:
    if isinstance(source, (str, Path)):
        return open(source, "rb"), True
    return source, False


def _find_next_magic(buf: bytearray) -> int:
    i1 = buf.find(MAGIC_V1)
    i2 = buf.find(MAGIC_V2)
    if i1 == -1:
        return i2
    if i2 == -1:
        return i1
    return i1 if i1 < i2 else i2


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """流式解析自定义二进制帧（兼容 SFB1 与 SFB2 混排）。"""
    if stats is not None:
        stats.setdefault("total_frames", 0)
        stats.setdefault("control_frames", 0)
        stats.setdefault("corrupt_frames", 0)
        stats.setdefault("data_frames", 0)

    read_size = max(1, int(chunk_size))
    fh, should_close = _open_binary(source)
    buf = bytearray()
    buf_offset = 0
    eof = False

    try:
        while True:
            if not eof and len(buf) < HEADER_SIZE + MAX_TENANT_LEN + MAX_PAYLOAD_LEN + CRC_SIZE:
                chunk = fh.read(read_size)
                if not chunk:
                    eof = True
                else:
                    buf.extend(chunk)

            while True:
                if not buf:
                    break

                idx = _find_next_magic(buf)
                if idx == -1:
                    if eof:
                        # 检查流尾是否存在被截断的短魔数前缀（b"S", b"SF", b"SFB"）
                        for k in (3, 2, 1):
                            if len(buf) >= k and bytes(buf[-k:]) == MAGIC_PREFIX[:k]:
                                if stats is not None:
                                    stats["corrupt_frames"] += 1
                                break
                        buf_offset += len(buf)
                        buf.clear()
                    elif len(buf) > 3:
                        drop = len(buf) - 3
                        del buf[:drop]
                        buf_offset += drop
                    break

                if idx > 0:
                    del buf[:idx]
                    buf_offset += idx

                if len(buf) < HEADER_SIZE:
                    if eof:
                        if stats is not None:
                            stats["corrupt_frames"] += 1
                        del buf[:1]
                        buf_offset += 1
                        continue
                    break

                magic, version, msg_type, flags, field_8, seq, payload_len = HEADER_STRUCT.unpack_from(buf, 0)
                if magic == MAGIC_V1:
                    if version != 1 or msg_type not in (1, 2, 3) or payload_len > MAX_PAYLOAD_LEN:
                        if stats is not None:
                            stats["corrupt_frames"] += 1
                        del buf[:1]
                        buf_offset += 1
                        continue
                    tenant_len = 0
                    protocol_version = 1
                elif magic == MAGIC_V2:
                    if (
                        version != 2
                        or msg_type not in (1, 2, 3)
                        or not (1 <= field_8 <= MAX_TENANT_LEN)
                        or payload_len > MAX_PAYLOAD_LEN
                    ):
                        if stats is not None:
                            stats["corrupt_frames"] += 1
                        del buf[:1]
                        buf_offset += 1
                        continue
                    tenant_len = field_8
                    protocol_version = 2
                else:
                    del buf[:1]
                    buf_offset += 1
                    continue

                header_and_tenant = HEADER_SIZE + tenant_len
                total_len = header_and_tenant + payload_len + CRC_SIZE
                if len(buf) < total_len:
                    if eof:
                        if stats is not None:
                            stats["corrupt_frames"] += 1
                        del buf[:1]
                        buf_offset += 1
                        continue
                    break

                expected_crc = struct.unpack_from(">I", buf, header_and_tenant + payload_len)[0]
                actual_crc = zlib.crc32(memoryview(buf)[: header_and_tenant + payload_len]) & 0xFFFFFFFF
                if actual_crc != expected_crc:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    del buf[:1]
                    buf_offset += 1
                    continue

                if protocol_version == 2:
                    try:
                        tenant_id = bytes(buf[HEADER_SIZE:header_and_tenant]).decode("utf-8")
                    except UnicodeDecodeError:
                        if stats is not None:
                            stats["corrupt_frames"] += 1
                        del buf[:1]
                        buf_offset += 1
                        continue
                    if not TENANT_ID_RE.match(tenant_id):
                        if stats is not None:
                            stats["corrupt_frames"] += 1
                        del buf[:1]
                        buf_offset += 1
                        continue
                else:
                    tenant_id = "default"

                frame_offset = buf_offset
                raw_body = bytes(buf[header_and_tenant : header_and_tenant + payload_len])
                del buf[:total_len]
                buf_offset += total_len

                if flags & FLAG_GZIP:
                    decompressed, err_kind = _decompress_gzip_bounded(raw_body, MAX_DECOMPRESSED_LEN)
                    if err_kind == "overflow":
                        if stats is not None:
                            stats["corrupt_frames"] += 1
                        continue
                    if err_kind == "corrupt":
                        if msg_type == 3:
                            if stats is not None:
                                stats["total_frames"] += 1
                                stats["control_frames"] += 1
                            continue
                        if stats is not None:
                            stats["total_frames"] += 1
                            stats["data_frames"] += 1
                        yield {
                            "raw_record": None,
                            "raw_payload": raw_body[:RAW_PAYLOAD_LIMIT].decode("utf-8", errors="replace"),
                            "source_offset": frame_offset,
                            "seq": seq,
                            "msg_type": msg_type,
                            "parse_error": "ERR_BAD_PAYLOAD",
                            "protocol_version": protocol_version,
                            "tenant_id": tenant_id,
                            "flags": flags,
                        }
                        continue
                    payload_bytes = decompressed if decompressed is not None else b""
                else:
                    payload_bytes = raw_body

                if stats is not None:
                    stats["total_frames"] += 1
                if msg_type == 3:
                    if stats is not None:
                        stats["control_frames"] += 1
                    continue

                if stats is not None:
                    stats["data_frames"] += 1

                try:
                    payload_text = payload_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    yield {
                        "raw_record": None,
                        "raw_payload": payload_bytes[:RAW_PAYLOAD_LIMIT].decode("utf-8", errors="replace"),
                        "source_offset": frame_offset,
                        "seq": seq,
                        "msg_type": msg_type,
                        "parse_error": "ERR_BAD_PAYLOAD",
                        "protocol_version": protocol_version,
                        "tenant_id": tenant_id,
                        "flags": flags,
                    }
                    continue

                raw_payload = payload_text[:RAW_PAYLOAD_LIMIT]
                raw_record: dict[str, Any] | None = None
                parse_error: str | None = None

                if msg_type == 1:
                    try:
                        parsed = json.loads(payload_text)
                        if isinstance(parsed, dict):
                            raw_record = parsed
                        else:
                            parse_error = "ERR_INVALID_JSON"
                    except Exception:
                        parse_error = "ERR_INVALID_JSON"
                elif msg_type == 2:
                    parsed_kv = parse_kv_line(payload_text)
                    if parsed_kv is not None:
                        raw_record = parsed_kv
                    else:
                        parse_error = "ERR_INVALID_KV"

                yield {
                    "raw_record": raw_record,
                    "raw_payload": raw_payload,
                    "source_offset": frame_offset,
                    "seq": seq,
                    "msg_type": msg_type,
                    "parse_error": parse_error,
                    "protocol_version": protocol_version,
                    "tenant_id": tenant_id,
                    "flags": flags,
                }

            if eof and not buf:
                break
    finally:
        if should_close:
            fh.close()


def _decode_text_line(raw_line: bytes) -> tuple[str, bool]:
    """逐行按 utf-8 -> gb18030 -> utf-8(replace) 顺序解码。返回 (text, fallback_used)。"""
    try:
        return raw_line.decode("utf-8"), False
    except UnicodeDecodeError:
        pass
    try:
        return raw_line.decode("gb18030"), True
    except UnicodeDecodeError:
        pass
    return raw_line.decode("utf-8", errors="replace"), True


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """逐行流式解析混合文本日志。"""
    if stats is not None:
        stats.setdefault("total_lines", 0)
        stats.setdefault("encoding_fallbacks", 0)
        stats.setdefault("blank_or_comment_lines", 0)
        stats.setdefault("parse_errors", 0)

    fh, should_close = _open_binary(source)
    try:
        for line_no, raw_line in enumerate(fh, 1):
            if raw_line.endswith(b"\r\n"):
                raw_line = raw_line[:-2]
            elif raw_line.endswith(b"\n"):
                raw_line = raw_line[:-1]

            text, fallback = _decode_text_line(raw_line)
            if stats is not None:
                stats["total_lines"] += 1
                if fallback:
                    stats["encoding_fallbacks"] += 1

            stripped = text.strip()
            if not stripped or stripped.startswith("#"):
                if stats is not None:
                    stats["blank_or_comment_lines"] += 1
                continue

            raw_record: dict[str, Any] | None = None
            parse_error: str | None = None
            if stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, dict):
                        raw_record = parsed
                    else:
                        parse_error = "ERR_INVALID_JSON"
                except Exception:
                    parse_error = "ERR_INVALID_JSON"
            else:
                parsed_kv = parse_kv_line(stripped)
                if parsed_kv is not None:
                    raw_record = parsed_kv
                else:
                    parse_error = "ERR_INVALID_KV"

            if parse_error is not None and stats is not None:
                stats["parse_errors"] += 1

            yield {
                "raw_record": raw_record,
                "raw_payload": stripped[:RAW_PAYLOAD_LIMIT],
                "source_offset": line_no,
                "parse_error": parse_error,
            }
    finally:
        if should_close:
            fh.close()


def _is_binary_source(path: Path) -> bool:
    return ".sfb" in path.name.lower()


def _is_text_source(path: Path) -> bool:
    return path.suffix.lower() in TEXT_EXTENSIONS


def expand_sources(sources: list[str | Path]) -> list[tuple[Path, str]]:
    """确定性展开文件与目录列表，返回 [(abs_path, source_file_label), ...]。"""
    items: list[tuple[Path, str]] = []
    for src in sources:
        p = Path(src)
        if p.is_dir():
            files = [f for f in p.rglob("*") if f.is_file() and (_is_binary_source(f) or _is_text_source(f))]
            files.sort(key=lambda x: x.relative_to(p).as_posix())
            for f in files:
                items.append((f, f.relative_to(p).as_posix()))
        elif p.is_file():
            if _is_binary_source(p) or _is_text_source(p):
                items.append((p, p.name))
    return items


def iter_source_records(
    sources: list[str | Path],
    stats: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """统一遍历文件与目录，按路径字典序确定性流式产出记录。"""
    for file_path, label in expand_sources(sources):
        if _is_binary_source(file_path):
            for rec in iter_binary_frames(file_path, stats=stats):
                rec["source_file"] = label
                yield rec
        elif _is_text_source(file_path):
            for rec in iter_text_records(file_path, stats=stats):
                rec["source_file"] = label
                yield rec
