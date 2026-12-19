# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（支持 SFB1 + SFB2 跨版本混合流与多编码文本日志）。"""
from __future__ import annotations

from contextlib import contextmanager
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
MAGIC_SFB1 = b"SFB1"
MAGIC_SFB2 = b"SFB2"
MAX_PAYLOAD_LEN = 65536
MAX_UNCOMPRESSED_LEN = 2_097_152
MAX_TENANT_LEN = 64
FLAG_GZIP = 0x0001
FLAG_HIGH_PRIO = 0x0002

TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def is_valid_tenant_id(tenant_id: str) -> bool:
    return bool(isinstance(tenant_id, str) and TENANT_ID_RE.match(tenant_id))


class DecompressedTooLargeError(Exception):
    """解压后超出单帧上限（2,097,152 字节），属于帧协议违规。"""


def _safe_gzip_decompress(data: bytes, max_len: int = MAX_UNCOMPRESSED_LEN) -> bytes:
    """使用增量解压严格限制单帧输出体积，防止 gzip 炸弹撑爆内存。"""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    chunks: list[bytes] = []
    total = 0
    mv = memoryview(data)
    pos = 0
    step = 16384
    while pos < len(mv):
        piece = d.decompress(mv[pos : pos + step], max_len - total + 1)
        total += len(piece)
        if total > max_len:
            raise DecompressedTooLargeError(f"解压体积超出上限 {max_len}")
        if piece:
            chunks.append(piece)
        pos += step
        while d.unconsumed_tail:
            tail = d.unconsumed_tail
            piece = d.decompress(tail, max_len - total + 1)
            total += len(piece)
            if total > max_len:
                raise DecompressedTooLargeError(f"解压体积超出上限 {max_len}")
            if piece:
                chunks.append(piece)
    flush_piece = d.flush(max_len - total + 1)
    total += len(flush_piece)
    if total > max_len or d.unconsumed_tail:
        raise DecompressedTooLargeError(f"解压体积超出上限 {max_len}")
    if flush_piece:
        chunks.append(flush_piece)
    if not d.eof:
        raise ValueError("gzip 流未正常结束（截断）")
    return b"".join(chunks)


def parse_kv_line(text: str) -> dict[str, Any]:
    """解析空格分隔的 key=value 行，支持双引号包裹含空格与转义字符的值。"""
    s = text.strip()
    if not s:
        raise ValueError("空 KV 行")
    result: dict[str, Any] = {}
    n = len(s)
    i = 0
    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break
        eq_idx = s.find("=", i)
        if eq_idx <= i:
            raise ValueError("缺少合法 key=value 结构")
        key_part = s[i:eq_idx]
        if any(ch.isspace() for ch in key_part) or '"' in key_part:
            raise ValueError(f"非法键名: {key_part!r}")
        i = eq_idx + 1
        if i < n and s[i] == '"':
            i += 1
            val_chars: list[str] = []
            closed = False
            while i < n:
                ch = s[i]
                if ch == "\\" and i + 1 < n:
                    nxt = s[i + 1]
                    if nxt == "n":
                        val_chars.append("\n")
                    elif nxt == "r":
                        val_chars.append("\r")
                    elif nxt == "t":
                        val_chars.append("\t")
                    else:
                        val_chars.append(nxt)
                    i += 2
                elif ch == '"':
                    closed = True
                    i += 1
                    break
                else:
                    val_chars.append(ch)
                    i += 1
            if not closed:
                raise ValueError("未闭合的双引号值")
            if i < n and not s[i].isspace():
                raise ValueError("双引号结束后紧跟非法字符")
            val = "".join(val_chars)
        else:
            start_v = i
            while i < n and not s[i].isspace():
                if s[i] == '"':
                    raise ValueError("非引号包裹值内出现未转义引号")
                i += 1
            val = s[start_v:i]
        result[key_part] = val
    if not result:
        raise ValueError("未解析出任何 KV 键值对")
    return result


def parse_json_payload(text: str) -> dict[str, Any]:
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("JSON 顶层必须是对象")
    return obj


@contextmanager
def _open_binary_source(source: str | Path | BinaryIO) -> Iterator[BinaryIO]:
    if isinstance(source, (str, Path)):
        f = Path(source).open("rb")
        try:
            yield f
        finally:
            f.close()
    else:
        yield source


def _find_next_magic(buf: bytes | bytearray, start: int) -> int:
    """在 buf[start:] 中查找最早出现的 SFB1 或 SFB2 魔数偏移，不存在返回 -1。"""
    i1 = buf.find(MAGIC_SFB1, start)
    i2 = buf.find(MAGIC_SFB2, start)
    if i1 == -1:
        return i2
    if i2 == -1:
        return i1
    return i1 if i1 < i2 else i2


def _trailing_magic_prefix(buf: bytes | bytearray, start: int) -> bool:
    """检查缓冲区末尾残余字节（长度 1..3）是否构成 SFB1/SFB2 魔数的前缀（即流尾截断半帧）。"""
    rem = len(buf) - start
    if 0 < rem < 4:
        tail = bytes(buf[start:])
        return tail == MAGIC_SFB1[:rem] or tail == MAGIC_SFB2[:rem]
    return False


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析 SFB1 与 SFB2 混合二进制帧，支持损坏帧重同步、有界解压与流尾短魔数前缀检测。"""
    if stats is not None:
        stats.setdefault("total_frames", 0)
        stats.setdefault("control_frames", 0)
        stats.setdefault("corrupt_frames", 0)
        stats.setdefault("data_frames", 0)

    read_size = max(4096, int(chunk_size or 65536))
    buf = bytearray()
    buf_base_offset = 0
    pos = 0
    eof = False

    def _compact() -> None:
        nonlocal buf, buf_base_offset, pos
        if pos > 0:
            del buf[:pos]
            buf_base_offset += pos
            pos = 0

    def _fill_at_least(needed: int) -> None:
        nonlocal eof
        if pos >= 65536:
            _compact()
        while not eof and (len(buf) - pos) < needed:
            chunk = stream.read(read_size)
            if not chunk:
                eof = True
                break
            buf.extend(chunk)

    with _open_binary_source(source) as stream:
        while True:
            _fill_at_least(HEADER_SIZE + CRC_SIZE)
            avail = len(buf) - pos
            if avail == 0 and eof:
                break

            idx = _find_next_magic(buf, pos)
            if idx == -1:
                if eof:
                    # 检查末尾 1..3 字节是否是截断的魔数前缀（b"SFB" / b"SF" / b"S"）
                    tail_check_start = max(pos, len(buf) - 3)
                    found_short_prefix = False
                    for s_idx in range(tail_check_start, len(buf)):
                        if _trailing_magic_prefix(buf, s_idx):
                            found_short_prefix = True
                            break
                    if found_short_prefix and stats is not None:
                        stats["corrupt_frames"] = stats.get("corrupt_frames", 0) + 1
                    pos = len(buf)
                    _compact()
                    break
                else:
                    # 保留末尾最多 3 字节以防跨 chunk 边界切分了 SFB1 / SFB2 魔数
                    keep = min(3, len(buf) - pos)
                    pos = len(buf) - keep
                    _compact()
                    chunk = stream.read(read_size)
                    if not chunk:
                        eof = True
                    else:
                        buf.extend(chunk)
                    continue

            # 跳过 idx 之前的无魔数噪声字节
            if idx > pos:
                pos = idx
                if pos >= 65536:
                    _compact()

            # 确保读够 18 字节固定帧头
            _fill_at_least(HEADER_SIZE)
            if (len(buf) - pos) < HEADER_SIZE:
                if stats is not None:
                    stats["corrupt_frames"] = stats.get("corrupt_frames", 0) + 1
                pos = len(buf)
                _compact()
                break

            magic, version, msg_type, flags, ext_field, seq, payload_len = HEADER_STRUCT.unpack_from(buf, pos)

            is_v1 = magic == MAGIC_SFB1 and version == 1
            is_v2 = magic == MAGIC_SFB2 and version == 2

            if (not is_v1 and not is_v2) or msg_type not in (1, 2, 3) or payload_len > MAX_PAYLOAD_LEN:
                if stats is not None:
                    stats["corrupt_frames"] = stats.get("corrupt_frames", 0) + 1
                pos += 1
                continue

            tenant_len = 0
            if is_v2:
                tenant_len = ext_field
                if tenant_len < 1 or tenant_len > MAX_TENANT_LEN:
                    if stats is not None:
                        stats["corrupt_frames"] = stats.get("corrupt_frames", 0) + 1
                    pos += 1
                    continue

            frame_total_len = HEADER_SIZE + tenant_len + payload_len + CRC_SIZE
            _fill_at_least(frame_total_len)
            if (len(buf) - pos) < frame_total_len:
                if stats is not None:
                    stats["corrupt_frames"] = stats.get("corrupt_frames", 0) + 1
                next_magic = _find_next_magic(buf, pos + 1)
                if next_magic != -1:
                    pos = next_magic
                    continue
                pos = len(buf)
                _compact()
                break

            crc_offset = pos + HEADER_SIZE + tenant_len + payload_len
            expected_crc = struct.unpack_from(">I", buf, crc_offset)[0]
            actual_crc = zlib.crc32(memoryview(buf)[pos:crc_offset]) & 0xFFFFFFFF
            if actual_crc != expected_crc:
                if stats is not None:
                    stats["corrupt_frames"] = stats.get("corrupt_frames", 0) + 1
                pos += 1
                continue

            tenant_id = "default"
            if is_v2:
                raw_tbytes = bytes(buf[pos + HEADER_SIZE : pos + HEADER_SIZE + tenant_len])
                try:
                    decoded_tid = raw_tbytes.decode("utf-8", errors="strict")
                except UnicodeDecodeError:
                    if stats is not None:
                        stats["corrupt_frames"] = stats.get("corrupt_frames", 0) + 1
                    pos += 1
                    continue
                if not is_valid_tenant_id(decoded_tid):
                    if stats is not None:
                        stats["corrupt_frames"] = stats.get("corrupt_frames", 0) + 1
                    pos += 1
                    continue
                tenant_id = decoded_tid

            frame_offset = buf_base_offset + pos
            payload_start = pos + HEADER_SIZE + tenant_len
            raw_body = bytes(buf[payload_start:crc_offset])
            pos += frame_total_len
            if pos >= 65536:
                _compact()

            is_gzip = bool(flags & FLAG_GZIP)
            uncompressed_bytes: bytes | None = None
            decompress_err: str | None = None
            if is_gzip:
                try:
                    uncompressed_bytes = _safe_gzip_decompress(raw_body, MAX_UNCOMPRESSED_LEN)
                except DecompressedTooLargeError:
                    if stats is not None:
                        stats["corrupt_frames"] = stats.get("corrupt_frames", 0) + 1
                    continue
                except Exception:
                    decompress_err = "ERR_BAD_PAYLOAD"
            else:
                if len(raw_body) > MAX_UNCOMPRESSED_LEN:
                    if stats is not None:
                        stats["corrupt_frames"] = stats.get("corrupt_frames", 0) + 1
                    continue
                uncompressed_bytes = raw_body

            if msg_type == 3:
                if stats is not None:
                    stats["total_frames"] = stats.get("total_frames", 0) + 1
                    stats["control_frames"] = stats.get("control_frames", 0) + 1
                continue

            # msg_type 为 1 或 2 的业务数据帧
            if stats is not None:
                stats["total_frames"] = stats.get("total_frames", 0) + 1
                stats["data_frames"] = stats.get("data_frames", 0) + 1

            proto_ver = 2 if is_v2 else 1

            if decompress_err is not None or uncompressed_bytes is None:
                preview = raw_body[:512].hex()[:1024]
                yield {
                    "raw_record": None,
                    "raw_payload": preview,
                    "source_offset": frame_offset,
                    "seq": seq,
                    "msg_type": msg_type,
                    "protocol_version": proto_ver,
                    "tenant_id": tenant_id,
                    "flags": flags,
                    "parse_error": "ERR_BAD_PAYLOAD",
                }
                continue

            try:
                text = uncompressed_bytes.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                preview = uncompressed_bytes.decode("utf-8", errors="replace")[:1024]
                yield {
                    "raw_record": None,
                    "raw_payload": preview,
                    "source_offset": frame_offset,
                    "seq": seq,
                    "msg_type": msg_type,
                    "protocol_version": proto_ver,
                    "tenant_id": tenant_id,
                    "flags": flags,
                    "parse_error": "ERR_BAD_PAYLOAD",
                }
                continue

            raw_preview = text[:1024]
            raw_record: dict[str, Any] | None = None
            parse_error: str | None = None
            if msg_type == 1:
                try:
                    raw_record = parse_json_payload(text)
                except Exception:
                    parse_error = "ERR_INVALID_JSON"
            elif msg_type == 2:
                try:
                    raw_record = parse_kv_line(text)
                except Exception:
                    parse_error = "ERR_INVALID_KV"

            yield {
                "raw_record": raw_record,
                "raw_payload": raw_preview,
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "protocol_version": proto_ver,
                "tenant_id": tenant_id,
                "flags": flags,
                "parse_error": parse_error,
            }


def _decode_mixed_line(line_bytes: bytes) -> tuple[str, bool]:
    """按契约顺序逐行解码：1) utf-8 严格；2) gb18030 严格；3) utf-8 replace。返回 (text, used_fallback)。"""
    try:
        return line_bytes.decode("utf-8", errors="strict"), False
    except UnicodeDecodeError:
        pass
    try:
        return line_bytes.decode("gb18030", errors="strict"), True
    except UnicodeDecodeError:
        return line_bytes.decode("utf-8", errors="replace"), True


def _iter_raw_lines(stream: BinaryIO, chunk_size: int = 65536) -> Iterator[bytes]:
    """二进制按 \\n 流式切行（兼容超长行分块与 \\r\\n），不在内存中累积整个文件。"""
    buf = bytearray()
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            if buf:
                line = bytes(buf)
                buf.clear()
                if line.endswith(b"\r"):
                    line = line[:-1]
                yield line
            break
        start = 0
        while True:
            nl = chunk.find(b"\n", start)
            if nl == -1:
                buf.extend(chunk[start:])
                break
            if buf:
                buf.extend(chunk[start:nl])
                line = bytes(buf)
                buf.clear()
            else:
                line = chunk[start:nl]
            if line.endswith(b"\r"):
                line = line[:-1]
            yield line
            start = nl + 1


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合文本日志（UTF-8 / GB18030 / replace 兜底）。"""
    if stats is not None:
        stats.setdefault("total_lines", 0)
        stats.setdefault("encoding_fallbacks", 0)
        stats.setdefault("blank_or_comment_lines", 0)
        stats.setdefault("parse_errors", 0)

    if isinstance(source, io.TextIOBase):
        line_no = 0
        for text_line in source:
            line_no += 1
            if stats is not None:
                stats["total_lines"] = stats.get("total_lines", 0) + 1
            stripped = text_line.strip()
            if not stripped or stripped.startswith("#"):
                if stats is not None:
                    stats["blank_or_comment_lines"] = stats.get("blank_or_comment_lines", 0) + 1
                continue
            raw_preview = stripped[:1024]
            raw_record: dict[str, Any] | None = None
            parse_error: str | None = None
            if stripped.startswith("{"):
                try:
                    raw_record = parse_json_payload(stripped)
                except Exception:
                    parse_error = "ERR_INVALID_JSON"
            else:
                try:
                    raw_record = parse_kv_line(stripped)
                except Exception:
                    parse_error = "ERR_INVALID_KV"
            if parse_error and stats is not None:
                stats["parse_errors"] = stats.get("parse_errors", 0) + 1
            yield {
                "raw_record": raw_record,
                "raw_payload": raw_preview,
                "source_offset": line_no,
                "parse_error": parse_error,
            }
        return

    with _open_binary_source(source) as stream:
        line_no = 0
        for raw_line in _iter_raw_lines(stream):
            line_no += 1
            if stats is not None:
                stats["total_lines"] = stats.get("total_lines", 0) + 1
            decoded, fallback = _decode_mixed_line(raw_line)
            if fallback and stats is not None:
                stats["encoding_fallbacks"] = stats.get("encoding_fallbacks", 0) + 1
            stripped = decoded.lstrip("\ufeff").strip()
            if not stripped or stripped.startswith("#"):
                if stats is not None:
                    stats["blank_or_comment_lines"] = stats.get("blank_or_comment_lines", 0) + 1
                continue

            raw_preview = stripped[:1024]
            raw_record = None
            parse_error = None
            if stripped.startswith("{"):
                try:
                    raw_record = parse_json_payload(stripped)
                except Exception:
                    parse_error = "ERR_INVALID_JSON"
            else:
                try:
                    raw_record = parse_kv_line(stripped)
                except Exception:
                    parse_error = "ERR_INVALID_KV"

            if parse_error is not None and stats is not None:
                stats["parse_errors"] = stats.get("parse_errors", 0) + 1

            yield {
                "raw_record": raw_record,
                "raw_payload": raw_preview,
                "source_offset": line_no,
                "parse_error": parse_error,
            }


def classify_source_file(path: Path) -> str | None:
    """识别支持的文件类型：返回 'binary' | 'text' | None。"""
    name_lower = path.name.lower()
    if ".sfb" in name_lower:
        return "binary"
    for ext in (".log", ".txt", ".ndjson"):
        if name_lower.endswith(ext) or f"{ext}." in name_lower:
            return "text"
    return None


def expand_sources(sources: list[str | Path]) -> list[tuple[Path, str, str]]:
    """按路径字典序确定性展开所有输入文件，返回 [(abs_path, source_file_label, kind), ...]。"""
    resolved_items: list[tuple[Path, str, str]] = []
    seen_paths: set[str] = set()
    for src in sources:
        p = Path(src)
        if p.is_file():
            rp = p.resolve()
            key = str(rp)
            if key in seen_paths:
                continue
            kind = classify_source_file(rp)
            if kind is not None:
                seen_paths.add(key)
                resolved_items.append((rp, p.name, kind))
        elif p.is_dir():
            root_resolved = p.resolve()
            all_files = sorted(
                (child for child in root_resolved.rglob("*") if child.is_file()),
                key=lambda c: c.relative_to(root_resolved).as_posix(),
            )
            for child in all_files:
                rp = child.resolve()
                key = str(rp)
                if key in seen_paths:
                    continue
                kind = classify_source_file(rp)
                if kind is not None:
                    seen_paths.add(key)
                    rel_label = child.relative_to(root_resolved).as_posix()
                    resolved_items.append((rp, rel_label, kind))
    return resolved_items


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一流式遍历文件与目录，附加规范 source_file 字段。"""
    if stats is not None:
        stats.setdefault("total_frames", 0)
        stats.setdefault("control_frames", 0)
        stats.setdefault("corrupt_frames", 0)
        stats.setdefault("data_frames", 0)
        stats.setdefault("total_lines", 0)
        stats.setdefault("encoding_fallbacks", 0)
        stats.setdefault("blank_or_comment_lines", 0)
        stats.setdefault("parse_errors", 0)

    expanded = expand_sources(sources)
    for file_path, label, kind in expanded:
        if kind == "binary":
            for rec in iter_binary_frames(file_path, stats=stats):
                rec["source_file"] = label
                yield rec
        elif kind == "text":
            for rec in iter_text_records(file_path, stats=stats):
                rec["source_file"] = label
                yield rec
