# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（Stage 2：支持 SFB1 + SFB2 跨版本混合流与多租户扩展帧头）。

支持：
1. 自定义二进制帧流 SFB1（version=1）与 SFB2（version=2，携带变长 UTF-8 tenant_id 与扩展标志位）同流混排拆帧、gzip 受限解压防炸弹、CRC32 校验与损坏帧重同步；
2. 混合编码文本日志（UTF-8 -> GB18030 -> UTF-8 replace）逐行兜底解码与 JSON / KV 解析；
3. 目录与多分片输入源字典序确定性流式展开，并提供精确字节游标供断点续传 O(1) 定位。
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import struct
from typing import Any, BinaryIO, Iterator
import zlib

MAGIC_SFB1 = b"SFB1"
MAGIC_SFB2 = b"SFB2"
MAGIC_PREFIX = b"SFB"

# SFB1: magic(4s), version(B), msg_type(B), flags(H), reserved(H), seq(I), payload_len(I)
# SFB2: magic(4s), version(B), msg_type(B), flags(H), tenant_len(H), seq(I), payload_len(I)
HEADER_FIXED = struct.Struct(">4sBBHHII")  # 18 bytes
CRC_STRUCT = struct.Struct(">I")

MAX_COMPRESSED_PAYLOAD = 65536
MAX_DECOMPRESSED_PAYLOAD = 2_097_152
MAX_TENANT_BYTES = 64
MAX_RAW_PAYLOAD_CHARS = 1024

FLAG_GZIP = 0x0001
FLAG_HIGH_PRIORITY = 0x0002

TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def is_valid_tenant_id(value: Any) -> bool:
    return isinstance(value, str) and bool(TENANT_ID_RE.match(value))


@contextmanager
def _open_binary_source(source: str | Path | BinaryIO, start_offset: int = 0) -> Iterator[BinaryIO]:
    if isinstance(source, (str, Path)):
        f = open(source, "rb")
        try:
            if start_offset > 0:
                f.seek(start_offset)
            yield f
        finally:
            f.close()
    else:
        if start_offset > 0:
            source.seek(start_offset)
        yield source


def _decompress_gzip_bounded(data: bytes, max_bytes: int = MAX_DECOMPRESSED_PAYLOAD) -> tuple[bytes | None, str]:
    """流式受限解压 gzip 数据，严格防御压缩炸弹。"""
    if not data:
        return None, "BAD_GZIP"
    chunks: list[bytes] = []
    total = 0
    rem = memoryview(data)
    limit_plus_one = max_bytes + 1
    try:
        while len(rem) > 0:
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            out = decomp.decompress(rem, limit_plus_one - total)
            total += len(out)
            if total > max_bytes:
                return None, "OVER_LIMIT"
            chunks.append(out)
            while decomp.unconsumed_tail:
                out = decomp.decompress(decomp.unconsumed_tail, limit_plus_one - total)
                total += len(out)
                if total > max_bytes:
                    return None, "OVER_LIMIT"
                chunks.append(out)
            if not decomp.eof:
                return None, "BAD_GZIP"
            tail = decomp.flush()
            if tail:
                total += len(tail)
                if total > max_bytes:
                    return None, "OVER_LIMIT"
                chunks.append(tail)
            unused = decomp.unused_data
            if not unused:
                break
            rem = memoryview(unused)
    except Exception:
        return None, "BAD_GZIP"

    return b"".join(chunks), "OK"


def parse_kv_line(text: str) -> dict[str, Any] | None:
    """解析空格分隔的 key=value 行，支持双引号包裹与转义字符。"""
    s = text.strip()
    if not s:
        return None
    n = len(s)
    i = 0
    result: dict[str, Any] = {}
    while i < n:
        while i < n and s[i] in (" ", "\t"):
            i += 1
        if i >= n:
            break
        key_start = i
        while i < n and s[i] not in ("=", " ", "\t", '"'):
            i += 1
        if i >= n or s[i] != "=" or i == key_start:
            return None
        key = s[key_start:i]
        i += 1
        if i < n and s[i] == '"':
            i += 1
            val_chars: list[str] = []
            closed = False
            while i < n:
                ch = s[i]
                if ch == "\\":
                    if i + 1 >= n:
                        return None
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
                return None
            if i < n and s[i] not in (" ", "\t"):
                return None
            val = "".join(val_chars)
        else:
            val_start = i
            while i < n and s[i] not in (" ", "\t"):
                if s[i] == '"':
                    return None
                i += 1
            val = s[val_start:i]
        result[key] = val
    return result if result else None


def parse_json_object(text: str) -> dict[str, Any] | None:
    """解析单条 JSON 对象记录，非 dict 类型视为非法。"""
    try:
        obj = json.loads(text)
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    return obj


def _find_next_magic(buf: bytearray, start: int) -> int:
    """在缓冲区中查找最早出现的 SFB1 或 SFB2 魔数偏移。"""
    i1 = buf.find(MAGIC_SFB1, start)
    i2 = buf.find(MAGIC_SFB2, start)
    if i1 < 0:
        return i2
    if i2 < 0:
        return i1
    return i1 if i1 < i2 else i2


def _decode_valid_sfb2_tenant(buf: bytearray, tenant_start: int, tenant_len: int) -> str | None:
    if not (1 <= tenant_len <= MAX_TENANT_BYTES):
        return None
    if tenant_start + tenant_len > len(buf):
        return None
    try:
        t_str = bytes(buf[tenant_start : tenant_start + tenant_len]).decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    return t_str if TENANT_ID_RE.match(t_str) else None


def _has_valid_frame_header_at(buf: bytearray, pos: int) -> bool:
    if pos + HEADER_FIXED.size > len(buf):
        return False
    magic, version, msg_type, _flags, aux_len, _seq, payload_len = HEADER_FIXED.unpack_from(buf, pos)
    if msg_type not in (1, 2, 3) or payload_len > MAX_COMPRESSED_PAYLOAD:
        return False
    if magic == MAGIC_SFB1:
        return version == 1
    if magic == MAGIC_SFB2:
        if version != 2 or not (1 <= aux_len <= MAX_TENANT_BYTES):
            return False
        if pos + HEADER_FIXED.size + aux_len <= len(buf):
            return _decode_valid_sfb2_tenant(buf, pos + HEADER_FIXED.size, aux_len) is not None
        return True
    return False


def _trailing_partial_magic_len(tail: bytes | bytearray) -> int:
    """检查缓冲区末尾是否以 SFB1 / SFB2 共用的 1..3 字节前缀（S / SF / SFB）结尾。"""
    max_k = min(3, len(tail))
    for k in range(max_k, 0, -1):
        if MAGIC_PREFIX.startswith(tail[-k:]):
            return k
    return 0


def iter_binary_frames_with_cursor(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict[str, Any] | None = None,
    start_offset: int = 0,
) -> Iterator[tuple[dict[str, Any], int]]:
    """流式解析 SFB1 / SFB2 混合二进制帧，每次产出 (record_dict, next_stream_byte_offset)。"""
    if stats is not None:
        stats.setdefault("total_frames", 0)
        stats.setdefault("control_frames", 0)
        stats.setdefault("corrupt_frames", 0)
        stats.setdefault("data_frames", 0)

    read_size = max(1, int(chunk_size))
    min_frame_window = (
        HEADER_FIXED.size + MAX_TENANT_BYTES + MAX_COMPRESSED_PAYLOAD + CRC_STRUCT.size + HEADER_FIXED.size + MAX_TENANT_BYTES
    )

    with _open_binary_source(source, start_offset=start_offset) as stream:
        buf = bytearray()
        buf_base_offset = start_offset
        pos = 0
        eof = False
        in_truncated_tail = False

        def refill(min_needed_from_pos: int) -> None:
            nonlocal buf_base_offset, pos, eof
            if pos >= 65536 or (pos > 0 and len(buf) - pos < min_needed_from_pos):
                del buf[:pos]
                buf_base_offset += pos
                pos = 0
            while not eof and (len(buf) - pos) < min_needed_from_pos:
                chunk = stream.read(read_size)
                if not chunk:
                    eof = True
                    break
                buf.extend(chunk)

        while True:
            refill(HEADER_FIXED.size + MAX_TENANT_BYTES)
            if pos >= len(buf) and eof:
                break

            idx = _find_next_magic(buf, pos)
            if idx < 0:
                rem_len = len(buf) - pos
                if not eof:
                    keep = _trailing_partial_magic_len(buf[pos:])
                    drop_to = len(buf) - keep
                    if drop_to > pos:
                        in_truncated_tail = False
                    del buf[:drop_to]
                    buf_base_offset += drop_to
                    pos = 0
                    chunk = stream.read(read_size)
                    if not chunk:
                        eof = True
                        if len(buf) == 0:
                            break
                        continue
                    buf.extend(chunk)
                    continue
                else:
                    if not in_truncated_tail and rem_len > 0:
                        tail_slice = bytes(buf[pos:])
                        if (1 <= rem_len <= 3 and MAGIC_PREFIX.startswith(tail_slice)) or (
                            rem_len > 3 and (tail_slice.endswith(b"SF") or tail_slice.endswith(b"SFB"))
                        ):
                            if stats is not None:
                                stats["corrupt_frames"] += 1
                    break

            if idx > pos:
                pos = idx
                in_truncated_tail = False

            if len(buf) - pos < HEADER_FIXED.size:
                refill(HEADER_FIXED.size)
                if len(buf) - pos < HEADER_FIXED.size:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    in_truncated_tail = True
                    pos += 4
                    continue

            magic, version, msg_type, flags, aux_field, seq, payload_len = HEADER_FIXED.unpack_from(buf, pos)
            is_v2 = magic == MAGIC_SFB2
            expected_ver = 2 if is_v2 else 1
            tenant_len = aux_field if is_v2 else 0

            if (
                version != expected_ver
                or msg_type not in (1, 2, 3)
                or payload_len > MAX_COMPRESSED_PAYLOAD
                or (is_v2 and not (1 <= tenant_len <= MAX_TENANT_BYTES))
            ):
                if stats is not None:
                    stats["corrupt_frames"] += 1
                in_truncated_tail = False
                pos += 4
                continue

            # SFB2 需先确保扩展头中的 tenant_bytes 可读并合法
            if is_v2:
                if len(buf) - pos < HEADER_FIXED.size + tenant_len:
                    refill(HEADER_FIXED.size + tenant_len)
                    if len(buf) - pos < HEADER_FIXED.size + tenant_len:
                        if stats is not None:
                            stats["corrupt_frames"] += 1
                        in_truncated_tail = True
                        pos += 4
                        continue
                frame_tenant = _decode_valid_sfb2_tenant(buf, pos + HEADER_FIXED.size, tenant_len)
                if frame_tenant is None:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    cand_frame_end = pos + HEADER_FIXED.size + tenant_len + payload_len + CRC_STRUCT.size
                    refill(min_frame_window)
                    resync_pos = -1
                    scan_limit = min(len(buf), cand_frame_end)
                    scan_cursor = pos + 4
                    while True:
                        cand = _find_next_magic(buf, scan_cursor)
                        if cand < 0 or cand >= scan_limit:
                            break
                        if _has_valid_frame_header_at(buf, cand):
                            resync_pos = cand
                            break
                        scan_cursor = cand + 4
                    pos = resync_pos if resync_pos >= 0 else min(len(buf), cand_frame_end)
                    in_truncated_tail = False
                    continue
            else:
                frame_tenant = "default"

            full_frame_len = HEADER_FIXED.size + tenant_len + payload_len + CRC_STRUCT.size
            if len(buf) - pos < full_frame_len:
                refill(min_frame_window)
                if len(buf) - pos < full_frame_len:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    resync_pos = -1
                    scan_cursor = pos + 4
                    while True:
                        cand = _find_next_magic(buf, scan_cursor)
                        if cand < 0:
                            break
                        if _has_valid_frame_header_at(buf, cand):
                            resync_pos = cand
                            break
                        scan_cursor = cand + 4
                    if resync_pos >= 0:
                        pos = resync_pos
                        in_truncated_tail = False
                        continue
                    break

            frame_start_offset = buf_base_offset + pos
            payload_start = pos + HEADER_FIXED.size + tenant_len
            payload_end = payload_start + payload_len
            frame_end = payload_end + CRC_STRUCT.size

            expected_crc = CRC_STRUCT.unpack_from(buf, payload_end)[0]
            actual_crc = zlib.crc32(memoryview(buf)[pos:payload_end]) & 0xFFFFFFFF
            if actual_crc != expected_crc:
                if stats is not None:
                    stats["corrupt_frames"] += 1
                refill(min_frame_window)
                resync_pos = -1
                scan_cursor = pos + 4
                while True:
                    cand = _find_next_magic(buf, scan_cursor)
                    if cand < 0 or cand >= frame_end:
                        break
                    if _has_valid_frame_header_at(buf, cand) or (eof and cand + HEADER_FIXED.size > len(buf)):
                        resync_pos = cand
                        break
                    scan_cursor = cand + 4
                if resync_pos >= 0:
                    pos = resync_pos
                    in_truncated_tail = False
                else:
                    pos = frame_end
                    in_truncated_tail = False
                continue

            raw_bytes = bytes(buf[payload_start:payload_end])
            is_compressed = bool(flags & FLAG_GZIP)
            decompress_failed = False

            if is_compressed:
                decompressed, status = _decompress_gzip_bounded(raw_bytes, MAX_DECOMPRESSED_PAYLOAD)
                if status == "OVER_LIMIT":
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pos = frame_end
                    in_truncated_tail = False
                    continue
                if status != "OK" or decompressed is None:
                    decompress_failed = True
                else:
                    raw_bytes = decompressed

            pos = frame_end
            in_truncated_tail = False
            next_stream_offset = buf_base_offset + pos

            if msg_type == 3:
                if stats is not None:
                    stats["total_frames"] += 1
                    stats["control_frames"] += 1
                continue

            if stats is not None:
                stats["total_frames"] += 1
                stats["data_frames"] += 1

            if decompress_failed:
                raw_preview = raw_bytes.decode("utf-8", errors="replace")[:MAX_RAW_PAYLOAD_CHARS]
                yield (
                    {
                        "raw_record": None,
                        "raw_payload": raw_preview,
                        "source_offset": frame_start_offset,
                        "seq": seq,
                        "msg_type": msg_type,
                        "protocol_version": expected_ver,
                        "tenant_id": frame_tenant,
                        "flags": flags,
                        "parse_error": "ERR_BAD_PAYLOAD",
                    },
                    next_stream_offset,
                )
                continue

            try:
                text = raw_bytes.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                raw_preview = raw_bytes.decode("utf-8", errors="replace")[:MAX_RAW_PAYLOAD_CHARS]
                yield (
                    {
                        "raw_record": None,
                        "raw_payload": raw_preview,
                        "source_offset": frame_start_offset,
                        "seq": seq,
                        "msg_type": msg_type,
                        "protocol_version": expected_ver,
                        "tenant_id": frame_tenant,
                        "flags": flags,
                        "parse_error": "ERR_BAD_PAYLOAD",
                    },
                    next_stream_offset,
                )
                continue

            raw_payload = text[:MAX_RAW_PAYLOAD_CHARS]
            if msg_type == 1:
                parsed = parse_json_object(text)
                err = None if parsed is not None else "ERR_INVALID_JSON"
            else:
                parsed = parse_kv_line(text)
                err = None if parsed is not None else "ERR_INVALID_KV"

            yield (
                {
                    "raw_record": parsed,
                    "raw_payload": raw_payload,
                    "source_offset": frame_start_offset,
                    "seq": seq,
                    "msg_type": msg_type,
                    "protocol_version": expected_ver,
                    "tenant_id": frame_tenant,
                    "flags": flags,
                    "parse_error": err,
                },
                next_stream_offset,
            )


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析 SFB1 / SFB2 二进制帧（CONTRACT.md & CONTRACT_STAGE2.md §1）。"""
    for rec, _next_offset in iter_binary_frames_with_cursor(
        source=source,
        chunk_size=chunk_size,
        stats=stats,
        start_offset=0,
    ):
        yield rec


def iter_text_records_with_cursor(
    source: str | Path | BinaryIO,
    stats: dict[str, Any] | None = None,
    start_offset: int = 0,
    start_line_no: int = 0,
) -> Iterator[tuple[dict[str, Any], int, int]]:
    """逐行流式解析混合文本日志，每次产出 (record_dict, next_byte_offset, line_no)。"""
    if stats is not None:
        stats.setdefault("total_lines", 0)
        stats.setdefault("encoding_fallbacks", 0)
        stats.setdefault("blank_or_comment_lines", 0)
        stats.setdefault("parse_errors", 0)

    with _open_binary_source(source, start_offset=start_offset) as stream:
        byte_offset = start_offset
        line_no = start_line_no
        while True:
            raw_line = stream.readline()
            if not raw_line:
                break
            if isinstance(raw_line, str):
                raw_bytes = raw_line.encode("utf-8")
            else:
                raw_bytes = raw_line

            byte_offset += len(raw_bytes)
            line_no += 1
            if stats is not None:
                stats["total_lines"] += 1

            stripped_eol = raw_bytes.rstrip(b"\r\n")
            if line_no == 1 and stripped_eol.startswith(b"\xef\xbb\xbf"):
                stripped_eol = stripped_eol[3:]

            trimmed_ws = stripped_eol.strip()
            if not trimmed_ws or trimmed_ws.startswith(b"#"):
                if stats is not None:
                    stats["blank_or_comment_lines"] += 1
                continue

            try:
                text = stripped_eol.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                if stats is not None:
                    stats["encoding_fallbacks"] += 1
                try:
                    text = stripped_eol.decode("gb18030", errors="strict")
                except UnicodeDecodeError:
                    text = stripped_eol.decode("utf-8", errors="replace")

            stripped_text = text.strip()
            if not stripped_text or stripped_text.startswith("#"):
                if stats is not None:
                    stats["blank_or_comment_lines"] += 1
                continue

            raw_payload = text[:MAX_RAW_PAYLOAD_CHARS]
            if stripped_text.startswith("{"):
                parsed = parse_json_object(stripped_text)
                err = None if parsed is not None else "ERR_INVALID_JSON"
            else:
                parsed = parse_kv_line(stripped_text)
                err = None if parsed is not None else "ERR_INVALID_KV"

            if err is not None and stats is not None:
                stats["parse_errors"] += 1

            yield (
                {
                    "raw_record": parsed,
                    "raw_payload": raw_payload,
                    "source_offset": line_no,
                    "parse_error": err,
                },
                byte_offset,
                line_no,
            )


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合文本日志（CONTRACT.md §1.2 & §1.3）。"""
    for rec, _next_offset, _line_no in iter_text_records_with_cursor(
        source=source,
        stats=stats,
        start_offset=0,
        start_line_no=0,
    ):
        yield rec


def classify_source_kind(path: Path) -> str | None:
    name_lower = path.name.lower()
    if ".sfb" in name_lower:
        return "binary"
    if name_lower.endswith((".log", ".txt", ".ndjson")) or any(
        tag in name_lower for tag in (".log.", ".txt.", ".ndjson.")
    ):
        return "text"
    return None


def expand_sources(sources: list[str | Path]) -> list[tuple[str, Path, str]]:
    """按确定性字典序展开输入文件与目录，返回 [(source_file_label, resolved_path, kind), ...]。"""
    discovered: list[tuple[str, Path, str]] = []
    seen_paths: set[str] = set()

    for raw_src in sources:
        p = Path(raw_src)
        resolved = p.resolve()
        if resolved.is_file():
            norm_key = os.path.normcase(str(resolved))
            if norm_key in seen_paths:
                continue
            kind = classify_source_kind(resolved)
            if kind is None:
                try:
                    with resolved.open("rb") as f:
                        head = f.read(4)
                    kind = "binary" if head in (MAGIC_SFB1, MAGIC_SFB2) else "text"
                except OSError:
                    kind = "text"
            seen_paths.add(norm_key)
            discovered.append((resolved.name, resolved, kind))
        elif resolved.is_dir():
            dir_items: list[tuple[str, Path, str]] = []
            for child in resolved.rglob("*"):
                if not child.is_file():
                    continue
                kind = classify_source_kind(child)
                if kind is None:
                    continue
                child_resolved = child.resolve()
                norm_key = os.path.normcase(str(child_resolved))
                if norm_key in seen_paths:
                    continue
                seen_paths.add(norm_key)
                rel_label = child.relative_to(p).as_posix()
                dir_items.append((rel_label, child_resolved, kind))
            dir_items.sort(key=lambda item: item[0])
            discovered.extend(dir_items)

    label_counts: dict[str, int] = {}
    for label, _, _ in discovered:
        label_counts[label] = label_counts.get(label, 0) + 1

    if any(cnt > 1 for cnt in label_counts.values()) and len(discovered) > 1:
        try:
            common = Path(os.path.commonpath([str(item[1]) for item in discovered]))
            disambiguated: list[tuple[str, Path, str]] = []
            for label, full_path, kind in discovered:
                if label_counts[label] > 1:
                    rel = full_path.relative_to(common).as_posix()
                    disambiguated.append((rel, full_path, kind))
                else:
                    disambiguated.append((label, full_path, kind))
            discovered = disambiguated
        except ValueError:
            discovered = [
                (f"src{idx:03d}/{label}" if label_counts[label] > 1 else label, full_path, kind)
                for idx, (label, full_path, kind) in enumerate(discovered)
            ]

    return discovered


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录并流式产出记录（支持 SFB1、SFB2 与混合文本日志）。"""
    expanded = expand_sources(sources)
    for source_label, file_path, kind in expanded:
        if kind == "binary":
            for rec in iter_binary_frames(file_path, stats=stats):
                rec["source_file"] = source_label
                yield rec
        else:
            for rec in iter_text_records(file_path, stats=stats):
                rec["source_file"] = source_label
                yield rec
