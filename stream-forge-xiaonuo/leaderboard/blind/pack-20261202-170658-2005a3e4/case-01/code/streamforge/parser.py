# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（Stage 2：支持 SFB1 + SFB2 跨版本混合流）。

支持：
1. 自定义二进制帧流（.sfb / .sfb.*）：
   - SFB1 (version=1)：18 字节大端头 + 变长负载（可选 gzip）+ 4 字节 CRC32；
   - SFB2 (version=2)：18 字节大端头（含 tenant_len）+ tenant_bytes + 变长负载（可选 gzip）+ 4 字节 CRC32；
   支持任意 chunk_size 切分、有界流式解压防压缩炸弹、控制帧跳过与损坏帧精准重同步。
2. 混合编码文本日志（.log / .txt / .ndjson）：UTF-8 -> GB18030 -> UTF-8(replace) 逐行兜底，
   支持 JSON 对象行与带双引号转义的 KV 行。
3. 多文件/目录确定性字典序流式遍历。
"""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
import re
import struct
from typing import Any, BinaryIO, Iterator
import zlib

HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = 18
CRC_SIZE = 4
MAGIC_V1 = b"SFB1"
MAGIC_V2 = b"SFB2"
MAGIC_PREFIX = b"SFB"
MAX_PAYLOAD_LEN = 65536
MAX_TENANT_LEN = 64
MAX_DECOMPRESSED_LEN = 2_097_152
FLAG_GZIP = 0x0001
FLAG_HIGH_PRIORITY = 0x0002
RAW_PAYLOAD_TRUNC = 1024

TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
TEXT_SUFFIXES = frozenset({".log", ".txt", ".ndjson"})


class DecompressionLimitError(Exception):
    """单帧解压后字节数超出协议上限（2,097,152 字节）。"""


def is_valid_tenant_id(tenant_id: Any) -> bool:
    return isinstance(tenant_id, str) and bool(TENANT_ID_RE.match(tenant_id))


def _inc_stat(stats: dict | None, key: str, delta: int = 1) -> None:
    if stats is not None:
        stats[key] = int(stats.get(key, 0)) + delta


def _init_binary_stats(stats: dict | None) -> None:
    if stats is not None:
        for k in ("total_frames", "control_frames", "corrupt_frames", "data_frames"):
            stats.setdefault(k, 0)


def _init_text_stats(stats: dict | None) -> None:
    if stats is not None:
        for k in ("total_lines", "encoding_fallbacks", "blank_or_comment_lines", "parse_errors"):
            stats.setdefault(k, 0)


def _safe_gzip_decompress(data: bytes, max_size: int = MAX_DECOMPRESSED_LEN) -> bytes:
    """流式有界 gzip 解压，防止压缩炸弹耗尽内存。"""
    chunks: list[bytes] = []
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
        while True:
            remaining = max_size - total + 1
            read_sz = min(65536, remaining)
            block = gz.read(read_sz)
            if not block:
                break
            total += len(block)
            if total > max_size:
                raise DecompressionLimitError(f"decompressed payload exceeds {max_size} bytes")
            chunks.append(block)
    return b"".join(chunks)


def parse_kv_line(text: str) -> dict[str, Any] | None:
    """解析空格分隔的 key=value 行，支持双引号包裹含空格与转义字符的值。"""
    s = text.strip()
    if not s:
        return None
    n = len(s)
    i = 0
    result: dict[str, Any] = {}

    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break

        key_start = i
        while i < n and s[i] != "=" and not s[i].isspace():
            i += 1
        if i >= n or s[i] != "=" or i == key_start:
            return None
        key = s[key_start:i]
        i += 1  # skip '='

        if i < n and s[i] == '"':
            i += 1  # skip opening '"'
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
                    elif nxt == "n":
                        val_chars.append("\n")
                        i += 2
                        continue
                    elif nxt == "t":
                        val_chars.append("\t")
                        i += 2
                        continue
                if ch == '"':
                    i += 1
                    closed = True
                    break
                val_chars.append(ch)
                i += 1
            if not closed:
                return None
            if i < n and not s[i].isspace():
                return None
            value = "".join(val_chars)
        else:
            val_start = i
            while i < n and not s[i].isspace():
                i += 1
            value = s[val_start:i]

        result[key] = value

    return result if result else None


def _parse_json_object(text: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(text)
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _find_next_magic(buf: bytearray, start: int) -> int:
    idx1 = buf.find(MAGIC_V1, start)
    idx2 = buf.find(MAGIC_V2, start)
    if idx1 == -1:
        return idx2
    if idx2 == -1:
        return idx1
    return idx1 if idx1 < idx2 else idx2


def _iter_binary_stream(
    stream: BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
    start_offset: int = 0,
    yield_next_offset: bool = False,
) -> Iterator[dict]:
    """内部二进制帧流式解析器，同时支持 SFB1 与 SFB2 混排及断点续读。"""
    _init_binary_stats(stats)
    read_sz = max(1, int(chunk_size))
    buf = bytearray()
    pos = 0
    base_offset = start_offset
    eof = False

    def _fill(min_bytes: int) -> None:
        nonlocal eof, pos, base_offset
        if pos > 0 and (pos >= 65536 or pos >= len(buf)):
            del buf[:pos]
            base_offset += pos
            pos = 0
        while not eof and (len(buf) - pos) < min_bytes:
            chunk = stream.read(read_sz)
            if not chunk:
                eof = True
                break
            buf.extend(chunk)

    while True:
        idx = _find_next_magic(buf, pos)
        while idx == -1:
            if eof:
                # 检查流末尾是否存在被截断的短魔数前缀（S / SF / SFB）
                tail = bytes(buf[pos:])
                if tail:
                    for k in (3, 2, 1):
                        if len(tail) >= k and tail[-k:] == MAGIC_PREFIX[:k]:
                            _inc_stat(stats, "corrupt_frames", 1)
                            break
                return
            keep_from = max(pos, len(buf) - 3)
            if keep_from > 0:
                del buf[:keep_from]
                base_offset += keep_from
                pos = 0
            chunk = stream.read(read_sz)
            if not chunk:
                eof = True
            else:
                buf.extend(chunk)
            idx = _find_next_magic(buf, pos)

        pos = idx

        _fill(HEADER_SIZE)
        if len(buf) - pos < HEADER_SIZE:
            _inc_stat(stats, "corrupt_frames", 1)
            return

        magic, version, msg_type, flags, ext_field, seq, payload_len = HEADER_STRUCT.unpack_from(buf, pos)

        if magic == MAGIC_V1:
            if version != 1 or msg_type not in (1, 2, 3) or payload_len > MAX_PAYLOAD_LEN:
                _inc_stat(stats, "corrupt_frames", 1)
                pos += 4
                continue
            tenant_len = 0
            proto_ver = 1
        elif magic == MAGIC_V2:
            tenant_len = ext_field
            if (
                version != 2
                or msg_type not in (1, 2, 3)
                or tenant_len == 0
                or tenant_len > MAX_TENANT_LEN
                or payload_len > MAX_PAYLOAD_LEN
            ):
                _inc_stat(stats, "corrupt_frames", 1)
                pos += 4
                continue
            proto_ver = 2
        else:
            _inc_stat(stats, "corrupt_frames", 1)
            pos += 4
            continue

        frame_total_len = HEADER_SIZE + tenant_len + payload_len + CRC_SIZE
        _fill(frame_total_len)
        if len(buf) - pos < frame_total_len:
            _inc_stat(stats, "corrupt_frames", 1)
            pos += 4
            continue

        # 校验 CRC32（覆盖 header + tenant_bytes + payload）
        crc_offset = pos + HEADER_SIZE + tenant_len + payload_len
        expected_crc = struct.unpack_from(">I", buf, crc_offset)[0]
        actual_crc = zlib.crc32(memoryview(buf)[pos:crc_offset]) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            _inc_stat(stats, "corrupt_frames", 1)
            pos += 4
            continue

        # 校验 SFB2 的 tenant_id 合法性
        if proto_ver == 2:
            raw_tenant = bytes(memoryview(buf)[pos + HEADER_SIZE : pos + HEADER_SIZE + tenant_len])
            try:
                tenant_id = raw_tenant.decode("utf-8")
            except UnicodeDecodeError:
                _inc_stat(stats, "corrupt_frames", 1)
                pos += 4
                continue
            if not TENANT_ID_RE.match(tenant_id):
                _inc_stat(stats, "corrupt_frames", 1)
                pos += 4
                continue
        else:
            tenant_id = "default"

        frame_offset = base_offset + pos
        payload_start = pos + HEADER_SIZE + tenant_len
        raw_body = bytes(memoryview(buf)[payload_start:crc_offset])
        pos += frame_total_len
        next_offset = base_offset + pos

        decompress_error = False
        if flags & FLAG_GZIP:
            try:
                payload_bytes = _safe_gzip_decompress(raw_body, MAX_DECOMPRESSED_LEN)
            except DecompressionLimitError:
                _inc_stat(stats, "corrupt_frames", 1)
                continue
            except Exception:
                payload_bytes = raw_body
                decompress_error = True
        else:
            payload_bytes = raw_body

        _inc_stat(stats, "total_frames", 1)
        if msg_type == 3:
            _inc_stat(stats, "control_frames", 1)
            continue

        _inc_stat(stats, "data_frames", 1)

        if decompress_error:
            rec: dict[str, Any] = {
                "raw_record": None,
                "raw_payload": raw_body.decode("utf-8", errors="replace")[:RAW_PAYLOAD_TRUNC],
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": "ERR_BAD_PAYLOAD",
                "protocol_version": proto_ver,
                "tenant_id": tenant_id,
                "flags": flags,
            }
            if yield_next_offset:
                rec["_next_offset"] = next_offset
            yield rec
            continue

        try:
            text = payload_bytes.decode("utf-8")
        except UnicodeDecodeError:
            rec = {
                "raw_record": None,
                "raw_payload": payload_bytes.decode("utf-8", errors="replace")[:RAW_PAYLOAD_TRUNC],
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": "ERR_BAD_PAYLOAD",
                "protocol_version": proto_ver,
                "tenant_id": tenant_id,
                "flags": flags,
            }
            if yield_next_offset:
                rec["_next_offset"] = next_offset
            yield rec
            continue

        raw_payload = text[:RAW_PAYLOAD_TRUNC]
        if msg_type == 1:
            parsed = _parse_json_object(text)
            parse_error = None if parsed is not None else "ERR_INVALID_JSON"
        else:
            parsed = parse_kv_line(text)
            parse_error = None if parsed is not None else "ERR_INVALID_KV"

        rec = {
            "raw_record": parsed,
            "raw_payload": raw_payload,
            "source_offset": frame_offset,
            "seq": seq,
            "msg_type": msg_type,
            "parse_error": parse_error,
            "protocol_version": proto_ver,
            "tenant_id": tenant_id,
            "flags": flags,
        }
        if yield_next_offset:
            rec["_next_offset"] = next_offset
        yield rec


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析二进制帧（兼容 SFB1 与 SFB2），支持路径或二进制流对象。"""
    if isinstance(source, (str, Path)):
        with open(source, "rb") as f:
            yield from _iter_binary_stream(f, chunk_size=chunk_size, stats=stats)
    else:
        yield from _iter_binary_stream(source, chunk_size=chunk_size, stats=stats)


def iter_binary_frames_from_offset(
    path: str | Path,
    start_offset: int = 0,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """从指定字节偏移续读二进制帧，产出记录额外附带 _next_offset 供检查点持久化。"""
    with open(path, "rb") as f:
        if start_offset > 0:
            f.seek(start_offset)
        yield from _iter_binary_stream(
            f,
            chunk_size=chunk_size,
            stats=stats,
            start_offset=start_offset,
            yield_next_offset=True,
        )


def _decode_text_line(raw_line: bytes, stats: dict | None) -> str:
    try:
        return raw_line.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        text = raw_line.decode("gb18030")
        _inc_stat(stats, "encoding_fallbacks", 1)
        return text
    except UnicodeDecodeError:
        _inc_stat(stats, "encoding_fallbacks", 1)
        return raw_line.decode("utf-8", errors="replace")


def _iter_text_stream(
    stream: BinaryIO,
    stats: dict | None = None,
    start_line_no: int = 1,
    yield_next_pos: bool = False,
) -> Iterator[dict]:
    _init_text_stats(stats)
    line_no = start_line_no - 1
    while True:
        raw_line = stream.readline()
        if not raw_line:
            break
        line_no += 1
        _inc_stat(stats, "total_lines", 1)
        next_byte_pos = stream.tell() if yield_next_pos else 0

        if raw_line.endswith(b"\r\n"):
            raw_line = raw_line[:-2]
        elif raw_line.endswith(b"\n"):
            raw_line = raw_line[:-1]

        text = _decode_text_line(raw_line, stats)
        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            _inc_stat(stats, "blank_or_comment_lines", 1)
            continue

        if stripped.startswith("{"):
            parsed = _parse_json_object(stripped)
            parse_error = None if parsed is not None else "ERR_INVALID_JSON"
        else:
            parsed = parse_kv_line(stripped)
            parse_error = None if parsed is not None else "ERR_INVALID_KV"

        if parse_error is not None:
            _inc_stat(stats, "parse_errors", 1)

        rec: dict[str, Any] = {
            "raw_record": parsed,
            "raw_payload": stripped[:RAW_PAYLOAD_TRUNC],
            "source_offset": line_no,
            "parse_error": parse_error,
        }
        if yield_next_pos:
            rec["_next_byte_offset"] = next_byte_pos
            rec["_next_line_no"] = line_no + 1
        yield rec


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合编码文本日志。"""
    if isinstance(source, (str, Path)):
        with open(source, "rb") as f:
            yield from _iter_text_stream(f, stats=stats)
    else:
        yield from _iter_text_stream(source, stats=stats)


def iter_text_records_from_offset(
    path: str | Path,
    start_byte_offset: int = 0,
    start_line_no: int = 1,
    stats: dict | None = None,
) -> Iterator[dict]:
    """从指定字节偏移与行号续读文本日志，供检查点断点续跑。"""
    with open(path, "rb") as f:
        if start_byte_offset > 0:
            f.seek(start_byte_offset)
        yield from _iter_text_stream(
            f,
            stats=stats,
            start_line_no=start_line_no,
            yield_next_pos=True,
        )


def is_binary_source(path: Path) -> bool:
    return ".sfb" in path.name.lower()


def is_text_source(path: Path) -> bool:
    return path.suffix.lower() in TEXT_SUFFIXES


def resolve_sources(sources: list[str | Path]) -> list[tuple[Path, str]]:
    """按路径字典序确定性展开文件与目录，返回 [(绝对路径, 规范source_file名)]。"""
    entries: list[tuple[Path, str]] = []
    seen_paths: set[Path] = set()

    for src in sources:
        p = Path(src).resolve()
        if p.is_dir():
            sub_files: list[Path] = []
            for fp in p.rglob("*"):
                if fp.is_file() and (is_binary_source(fp) or is_text_source(fp)):
                    sub_files.append(fp.resolve())
            sub_files.sort(key=lambda x: x.as_posix())
            for fp in sub_files:
                if fp not in seen_paths:
                    seen_paths.add(fp)
                    rel = fp.relative_to(p).as_posix()
                    entries.append((fp, rel))
        elif p.is_file():
            if p not in seen_paths and (is_binary_source(p) or is_text_source(p)):
                seen_paths.add(p)
                entries.append((p, p.name))

    entries.sort(key=lambda item: item[0].as_posix())
    return entries


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录，按路径字典序确定性流式产出记录。"""
    for fp, source_file in resolve_sources(sources):
        if is_binary_source(fp):
            for rec in iter_binary_frames(fp, stats=stats):
                rec["source_file"] = source_file
                yield rec
        elif is_text_source(fp):
            for rec in iter_text_records(fp, stats=stats):
                rec["source_file"] = source_file
                yield rec
