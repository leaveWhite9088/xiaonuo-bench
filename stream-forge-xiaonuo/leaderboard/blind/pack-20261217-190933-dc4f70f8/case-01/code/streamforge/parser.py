# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（支持 SFB1/SFB2 跨版本混合二进制帧流、混合编码文本日志与多源目录展开）。"""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
import re
import struct
from typing import BinaryIO, Iterator
import zlib

SFB1_MAGIC = b"SFB1"
SFB2_MAGIC = b"SFB2"
HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER_STRUCT.size  # 18 bytes
CRC_STRUCT = struct.Struct(">I")
CRC_SIZE = CRC_STRUCT.size  # 4 bytes

MAX_PAYLOAD_LEN = 65536
MAX_DECOMPRESSED_LEN = 2_097_152  # 2 MiB
MAX_TENANT_LEN = 64
FLAG_GZIP = 0x0001
FLAG_HIGH_PRIORITY = 0x0002
MAX_RAW_PAYLOAD_CHARS = 1024

DEFAULT_TENANT = "default"
TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

TEXT_EXTENSIONS = frozenset({".log", ".txt", ".ndjson"})

# SFB1 与 SFB2 共享相同 1..3 字节前缀
_MAGIC_PREFIXES = (b"SFB", b"SF", b"S")


class DecompressLimitExceeded(Exception):
    """单帧 gzip 解压后字节数超出协议上限。"""


def is_valid_tenant_id(value: str) -> bool:
    return isinstance(value, str) and bool(TENANT_ID_RE.match(value))


def _bounded_gzip_decompress(data: bytes, max_bytes: int = MAX_DECOMPRESSED_LEN) -> bytes:
    """带严格内存上限的流式 gzip 解压，防御解压炸弹。"""
    chunks: list[bytes] = []
    total = 0
    step = 65536
    with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
        while True:
            to_read = min(step, max_bytes - total + 1)
            piece = gz.read(to_read)
            if not piece:
                break
            total += len(piece)
            if total > max_bytes:
                raise DecompressLimitExceeded(f"decompressed payload exceeds {max_bytes} bytes")
            chunks.append(piece)
    return b"".join(chunks)


def parse_kv_line(text: str) -> dict[str, str] | None:
    """解析空格分隔的 key=value 对，支持双引号包裹含空格与转义字符的值。"""
    s = text.strip()
    if not s:
        return None
    n = len(s)
    i = 0
    result: dict[str, str] = {}
    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break
        k_start = i
        while i < n and s[i] != "=" and not s[i].isspace() and s[i] != '"':
            i += 1
        if i >= n or s[i] != "=" or i == k_start:
            return None
        key = s[k_start:i]
        i += 1  # consume '='
        if i < n and s[i] == '"':
            i += 1  # consume opening '"'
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
                    if nxt == "n":
                        chars.append("\n")
                        i += 2
                        continue
                    if nxt == "t":
                        chars.append("\t")
                        i += 2
                        continue
                if ch == '"':
                    i += 1
                    closed = True
                    break
                chars.append(ch)
                i += 1
            if not closed:
                return None
            if i < n and not s[i].isspace():
                return None
            val = "".join(chars)
        else:
            v_start = i
            while i < n and not s[i].isspace():
                if s[i] == '"':
                    return None
                i += 1
            val = s[v_start:i]
        result[key] = val
    return result if result else None


def _parse_payload_text(msg_type: int, payload_text: str) -> tuple[dict | None, str | None]:
    if msg_type == 1:
        try:
            obj = json.loads(payload_text)
        except Exception:
            return None, "ERR_INVALID_JSON"
        if not isinstance(obj, dict):
            return None, "ERR_INVALID_JSON"
        return obj, None
    if msg_type == 2:
        kv = parse_kv_line(payload_text)
        if kv is None:
            return None, "ERR_INVALID_KV"
        return kv, None
    return None, "ERR_BAD_PAYLOAD"


def _find_next_magic(buf: bytearray, pos: int) -> int:
    """在 buf[pos:] 中查找最早出现的 SFB1 或 SFB2 魔数起点，未找到返回 -1。"""
    i1 = buf.find(SFB1_MAGIC, pos)
    i2 = buf.find(SFB2_MAGIC, pos)
    if i1 == -1:
        return i2
    if i2 == -1:
        return i1
    return i1 if i1 < i2 else i2


def _trailing_magic_prefix_len(buf: bytearray, pos: int) -> int:
    """计算 buf[pos:] 末尾与魔数前缀（S/SF/SFB）匹配的最长字节数（0..3）。"""
    rem = len(buf) - pos
    if rem <= 0:
        return 0
    for prefix in _MAGIC_PREFIXES:
        plen = len(prefix)
        if rem >= plen and buf[len(buf) - plen :] == prefix:
            return plen
    return 0


def iter_binary_frames_with_state(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
    start_offset: int = 0,
    cursor_state: dict | None = None,
) -> Iterator[dict]:
    """带字节偏移游标追踪的跨版本（SFB1/SFB2）流式二进制帧解析器。"""
    if chunk_size <= 0:
        chunk_size = 65536

    if stats is not None:
        stats.setdefault("total_frames", 0)
        stats.setdefault("control_frames", 0)
        stats.setdefault("corrupt_frames", 0)
        stats.setdefault("data_frames", 0)

    own_fh = False
    if isinstance(source, (str, Path)):
        fh: BinaryIO = open(source, "rb")
        own_fh = True
    else:
        fh = source

    if start_offset > 0:
        fh.seek(start_offset)

    if cursor_state is not None:
        cursor_state["next_offset"] = start_offset

    buf = bytearray()
    stream_offset = start_offset  # 绝对流偏移对应 buf[0]
    pos = 0
    eof = False
    in_eof_truncation_resync = False

    def _compact() -> None:
        nonlocal stream_offset, pos
        if pos > 0:
            del buf[:pos]
            stream_offset += pos
            pos = 0

    def _fill_at_least(needed: int) -> bool:
        nonlocal eof
        while (len(buf) - pos) < needed and not eof:
            if pos >= 65536:
                _compact()
            chunk = fh.read(chunk_size)
            if not chunk:
                eof = True
                break
            buf.extend(chunk)
        return (len(buf) - pos) >= needed

    try:
        while True:
            idx = _find_next_magic(buf, pos)
            if idx == -1:
                keep = _trailing_magic_prefix_len(buf, pos)
                advance_to = len(buf) - keep
                if advance_to > pos:
                    pos = advance_to
                if cursor_state is not None:
                    cursor_state["next_offset"] = stream_offset + pos

                if eof:
                    # 流尾残留短魔数前缀（S / SF / SFB）且非已计数截断帧重同步残留，计入损坏帧
                    if keep > 0 and not in_eof_truncation_resync:
                        if stats is not None:
                            stats["corrupt_frames"] += 1
                    pos = len(buf)
                    if cursor_state is not None:
                        cursor_state["next_offset"] = stream_offset + pos
                    break

                _compact()
                chunk = fh.read(chunk_size)
                if not chunk:
                    eof = True
                else:
                    buf.extend(chunk)
                continue

            # 找到 SFB1/SFB2 魔数候选起点，跳过帧间/起始噪声
            pos = idx
            if not _fill_at_least(HEADER_SIZE):
                if stats is not None:
                    stats["corrupt_frames"] += 1
                in_eof_truncation_resync = True
                pos += 1
                if cursor_state is not None:
                    cursor_state["next_offset"] = stream_offset + pos
                continue

            magic, version, msg_type, flags, ext_field, seq, payload_len = HEADER_STRUCT.unpack_from(buf, pos)

            # 校验固定帧头（区分 SFB1 与 SFB2）
            if magic == SFB1_MAGIC:
                if version != 1 or msg_type not in (1, 2, 3) or payload_len > MAX_PAYLOAD_LEN:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pos += 1
                    if cursor_state is not None:
                        cursor_state["next_offset"] = stream_offset + pos
                    continue
                tenant_len = 0
                proto_version = 1
            elif magic == SFB2_MAGIC:
                tenant_len = ext_field
                if (
                    version != 2
                    or msg_type not in (1, 2, 3)
                    or tenant_len < 1
                    or tenant_len > MAX_TENANT_LEN
                    or payload_len > MAX_PAYLOAD_LEN
                ):
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pos += 1
                    if cursor_state is not None:
                        cursor_state["next_offset"] = stream_offset + pos
                    continue
                proto_version = 2
            else:
                if stats is not None:
                    stats["corrupt_frames"] += 1
                pos += 1
                if cursor_state is not None:
                    cursor_state["next_offset"] = stream_offset + pos
                continue

            frame_len = HEADER_SIZE + tenant_len + payload_len + CRC_SIZE
            if not _fill_at_least(frame_len):
                if stats is not None:
                    stats["corrupt_frames"] += 1
                in_eof_truncation_resync = True
                pos += 1
                if cursor_state is not None:
                    cursor_state["next_offset"] = stream_offset + pos
                continue

            # _fill_at_least 可能触发 _compact()，必须基于当前 pos 切片
            frame_start_abs = stream_offset + pos
            tenant_start = pos + HEADER_SIZE
            payload_start = tenant_start + tenant_len
            payload_end = payload_start + payload_len
            expected_crc = CRC_STRUCT.unpack_from(buf, payload_end)[0]
            actual_crc = zlib.crc32(memoryview(buf)[pos:payload_end]) & 0xFFFFFFFF
            if actual_crc != expected_crc:
                if stats is not None:
                    stats["corrupt_frames"] += 1
                pos += 1
                if cursor_state is not None:
                    cursor_state["next_offset"] = stream_offset + pos
                continue

            # CRC32 校验通过：帧边界已确定
            in_eof_truncation_resync = False
            frame_end_pos = payload_end + CRC_SIZE

            if proto_version == 2:
                tenant_bytes = bytes(memoryview(buf)[tenant_start:payload_start])
                try:
                    tenant_id = tenant_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pos = frame_end_pos
                    if cursor_state is not None:
                        cursor_state["next_offset"] = stream_offset + pos
                    continue
                if not TENANT_ID_RE.match(tenant_id):
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pos = frame_end_pos
                    if cursor_state is not None:
                        cursor_state["next_offset"] = stream_offset + pos
                    continue
            else:
                tenant_id = DEFAULT_TENANT

            raw_payload_bytes = bytes(memoryview(buf)[payload_start:payload_end])
            pos = frame_end_pos
            if cursor_state is not None:
                cursor_state["next_offset"] = stream_offset + pos

            is_compressed = bool(flags & FLAG_GZIP)
            decompressed_bytes = raw_payload_bytes
            decompress_error = False

            if is_compressed:
                try:
                    decompressed_bytes = _bounded_gzip_decompress(raw_payload_bytes, MAX_DECOMPRESSED_LEN)
                except DecompressLimitExceeded:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    continue
                except Exception:
                    decompress_error = True

            if msg_type == 3:
                if stats is not None:
                    stats["total_frames"] += 1
                    stats["control_frames"] += 1
                continue

            if stats is not None:
                stats["total_frames"] += 1
                stats["data_frames"] += 1

            if decompress_error:
                raw_preview = raw_payload_bytes.decode("utf-8", errors="replace")[:MAX_RAW_PAYLOAD_CHARS]
                yield {
                    "raw_record": None,
                    "raw_payload": raw_preview,
                    "source_offset": frame_start_abs,
                    "seq": seq,
                    "msg_type": msg_type,
                    "parse_error": "ERR_BAD_PAYLOAD",
                    "protocol_version": proto_version,
                    "tenant_id": tenant_id,
                    "flags": flags,
                }
                continue

            try:
                payload_text = decompressed_bytes.decode("utf-8")
            except UnicodeDecodeError:
                raw_preview = decompressed_bytes.decode("utf-8", errors="replace")[:MAX_RAW_PAYLOAD_CHARS]
                yield {
                    "raw_record": None,
                    "raw_payload": raw_preview,
                    "source_offset": frame_start_abs,
                    "seq": seq,
                    "msg_type": msg_type,
                    "parse_error": "ERR_BAD_PAYLOAD",
                    "protocol_version": proto_version,
                    "tenant_id": tenant_id,
                    "flags": flags,
                }
                continue

            raw_record, parse_error = _parse_payload_text(msg_type, payload_text)
            yield {
                "raw_record": raw_record,
                "raw_payload": payload_text[:MAX_RAW_PAYLOAD_CHARS],
                "source_offset": frame_start_abs,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": parse_error,
                "protocol_version": proto_version,
                "tenant_id": tenant_id,
                "flags": flags,
            }
    finally:
        if own_fh:
            fh.close()


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析二进制帧（同时支持 SFB1 与 SFB2，跳过 msg_type==3 的控制帧）。"""
    yield from iter_binary_frames_with_state(source, chunk_size=chunk_size, stats=stats)


def iter_text_records_with_state(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
    start_byte_offset: int = 0,
    start_line_no: int = 0,
    cursor_state: dict | None = None,
) -> Iterator[dict]:
    """带字节与行号游标追踪的混合编码文本日志流式解析器。"""
    if stats is not None:
        stats.setdefault("total_lines", 0)
        stats.setdefault("encoding_fallbacks", 0)
        stats.setdefault("blank_or_comment_lines", 0)
        stats.setdefault("parse_errors", 0)

    own_fh = False
    if isinstance(source, (str, Path)):
        fh: BinaryIO = open(source, "rb")
        own_fh = True
    else:
        fh = source

    if start_byte_offset > 0:
        fh.seek(start_byte_offset)

    byte_offset = start_byte_offset
    line_no = start_line_no
    if cursor_state is not None:
        cursor_state["next_byte_offset"] = byte_offset
        cursor_state["next_line_no"] = line_no

    try:
        while True:
            raw_line = fh.readline()
            if not raw_line:
                break
            byte_offset += len(raw_line)
            line_no += 1
            if cursor_state is not None:
                cursor_state["next_byte_offset"] = byte_offset
                cursor_state["next_line_no"] = line_no

            if stats is not None:
                stats["total_lines"] += 1

            trimmed = raw_line.rstrip(b"\r\n")
            if line_no == 1 and trimmed.startswith(b"\xef\xbb\xbf"):
                trimmed = trimmed[3:]

            stripped_bytes = trimmed.strip()
            if not stripped_bytes or stripped_bytes.startswith(b"#"):
                if stats is not None:
                    stats["blank_or_comment_lines"] += 1
                continue

            try:
                line_text = trimmed.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    line_text = trimmed.decode("gb18030")
                    if stats is not None:
                        stats["encoding_fallbacks"] += 1
                except UnicodeDecodeError:
                    line_text = trimmed.decode("utf-8", errors="replace")
                    if stats is not None:
                        stats["encoding_fallbacks"] += 1

            stripped = line_text.strip()
            if not stripped or stripped.startswith("#"):
                if stats is not None:
                    stats["blank_or_comment_lines"] += 1
                continue

            if stripped.startswith("{"):
                try:
                    obj = json.loads(stripped)
                    if isinstance(obj, dict):
                        raw_record: dict | None = obj
                        parse_error: str | None = None
                    else:
                        raw_record = None
                        parse_error = "ERR_INVALID_JSON"
                except Exception:
                    raw_record = None
                    parse_error = "ERR_INVALID_JSON"
            else:
                kv = parse_kv_line(stripped)
                if kv is not None:
                    raw_record = kv
                    parse_error = None
                else:
                    raw_record = None
                    parse_error = "ERR_INVALID_KV"

            if parse_error is not None and stats is not None:
                stats["parse_errors"] += 1

            yield {
                "raw_record": raw_record,
                "raw_payload": line_text[:MAX_RAW_PAYLOAD_CHARS],
                "source_offset": line_no,
                "parse_error": parse_error,
            }
    finally:
        if own_fh:
            fh.close()


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合编码文本日志。"""
    yield from iter_text_records_with_state(source, stats=stats)


def classify_source_file(path: Path) -> str | None:
    """判定输入文件类型：'binary'、'text' 或 None（不支持）。"""
    name_low = path.name.lower()
    if ".sfb" in name_low:
        return "binary"
    if path.suffix.lower() in TEXT_EXTENSIONS:
        return "text"
    return None


def expand_sources(sources: list[str | Path]) -> list[tuple[Path, str, str]]:
    """按路径字典序确定性展开文件与目录，返回 [(abs_path, source_file_label, kind), ...]。"""
    raw_entries: list[tuple[str, Path, str, str]] = []
    seen_paths: set[str] = set()

    for src in sources:
        p = Path(src).resolve()
        if p.is_file():
            kind = classify_source_file(p)
            if kind is None:
                continue
            key = p.as_posix()
            if key not in seen_paths:
                seen_paths.add(key)
                raw_entries.append((key, p, p.name, kind))
        elif p.is_dir():
            for child in p.rglob("*"):
                if not child.is_file():
                    continue
                kind = classify_source_file(child)
                if kind is None:
                    continue
                resolved = child.resolve()
                key = resolved.as_posix()
                if key not in seen_paths:
                    seen_paths.add(key)
                    rel = resolved.relative_to(p).as_posix()
                    raw_entries.append((key, resolved, rel, kind))

    raw_entries.sort(key=lambda item: item[0])

    label_counts: dict[str, int] = {}
    for _, _, label, _ in raw_entries:
        label_counts[label] = label_counts.get(label, 0) + 1

    result: list[tuple[Path, str, str]] = []
    for key, abs_path, label, kind in raw_entries:
        final_label = key if label_counts[label] > 1 else label
        result.append((abs_path, final_label, kind))
    return result


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录（按路径字典序确定性展开）。"""
    for abs_path, source_label, kind in expand_sources(sources):
        if kind == "binary":
            for rec in iter_binary_frames(abs_path, stats=stats):
                rec["source_file"] = source_label
                yield rec
        else:
            for rec in iter_text_records(abs_path, stats=stats):
                rec["source_file"] = source_label
                yield rec
