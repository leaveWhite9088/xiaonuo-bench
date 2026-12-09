# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（支持 SFB1 + SFB2 跨版本混合解析与混合编码文本日志）。"""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
import re
import struct
from typing import Any, BinaryIO, Iterator
import zlib

MAGIC_PREFIX = b"SFB"
MAGIC_SFB1 = b"SFB1"
MAGIC_SFB2 = b"SFB2"
HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER_STRUCT.size  # 18 bytes
CRC_STRUCT = struct.Struct(">I")
CRC_SIZE = CRC_STRUCT.size  # 4 bytes

MAX_COMPRESSED_PAYLOAD = 65536
MAX_UNCOMPRESSED_PAYLOAD = 2_097_152
MAX_TENANT_LEN = 64
MAX_RAW_PAYLOAD_CHARS = 1024

FLAG_GZIP = 0x0001
FLAG_HIGH_PRIO = 0x0002
VALID_MSG_TYPES = (1, 2, 3)

TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}\Z")


def is_valid_tenant_id(value: str) -> bool:
    return bool(TENANT_ID_RE.fullmatch(value))


def parse_kv_line(line: str) -> dict[str, Any] | None:
    """解析空格分隔的 key=value 行，支持双引号包裹含空格与转义字符的值。失败返回 None。"""
    s = line.strip()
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

        if i >= n:
            result[key] = ""
            break

        if s[i] == '"':
            i += 1
            chars: list[str] = []
            closed = False
            while i < n:
                ch = s[i]
                if ch == "\\":
                    i += 1
                    if i >= n:
                        return None
                    esc = s[i]
                    if esc == "n":
                        chars.append("\n")
                    elif esc == "r":
                        chars.append("\r")
                    elif esc == "t":
                        chars.append("\t")
                    elif esc in ('"', "\\"):
                        chars.append(esc)
                    else:
                        chars.append("\\" + esc)
                    i += 1
                elif ch == '"':
                    closed = True
                    i += 1
                    break
                else:
                    chars.append(ch)
                    i += 1
            if not closed:
                return None
            if i < n and s[i] not in (" ", "\t"):
                return None
            result[key] = "".join(chars)
        else:
            val_start = i
            while i < n and s[i] not in (" ", "\t"):
                if s[i] == '"':
                    return None
                i += 1
            result[key] = s[val_start:i]

    return result if result else None


def _decompress_gzip_bounded(data: bytes, limit: int = MAX_UNCOMPRESSED_PAYLOAD) -> tuple[bytes | None, str | None]:
    """安全流式解压 gzip 负载，防御压缩炸弹。"""
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz:
            chunks: list[bytes] = []
            total = 0
            while True:
                piece = gz.read(65536)
                if not piece:
                    break
                total += len(piece)
                if total > limit:
                    return None, "OVER_LIMIT"
                chunks.append(piece)
            return b"".join(chunks), None
    except (EOFError, gzip.BadGzipFile, zlib.error, OSError, ValueError):
        return None, "ERR_BAD_PAYLOAD"


def _parse_frame_payload(
    payload_bytes: bytes,
    msg_type: int,
    flags: int,
) -> tuple[dict[str, Any] | None, str, str | None, bool]:
    """解析业务帧负载。返回 (raw_record, raw_payload_preview, parse_error, over_uncompressed_limit)。"""
    if flags & FLAG_GZIP:
        raw_bytes, err_kind = _decompress_gzip_bounded(payload_bytes, MAX_UNCOMPRESSED_PAYLOAD)
        if err_kind == "OVER_LIMIT":
            return None, "", None, True
        if err_kind is not None or raw_bytes is None:
            preview = payload_bytes[:2048].decode("utf-8", errors="replace")[:MAX_RAW_PAYLOAD_CHARS]
            return None, preview, "ERR_BAD_PAYLOAD", False
    else:
        if len(payload_bytes) > MAX_UNCOMPRESSED_PAYLOAD:
            return None, "", None, True
        raw_bytes = payload_bytes

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        preview = raw_bytes[:4096].decode("utf-8", errors="replace")[:MAX_RAW_PAYLOAD_CHARS]
        return None, preview, "ERR_BAD_PAYLOAD", False

    preview = text[:MAX_RAW_PAYLOAD_CHARS]
    stripped = text.strip()

    if msg_type == 1:
        if not stripped.startswith("{"):
            return None, preview, "ERR_INVALID_JSON", False
        try:
            obj = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            return None, preview, "ERR_INVALID_JSON", False
        if not isinstance(obj, dict):
            return None, preview, "ERR_INVALID_JSON", False
        return obj, preview, None, False

    if msg_type == 2:
        kv = parse_kv_line(stripped)
        if kv is None:
            return None, preview, "ERR_INVALID_KV", False
        return kv, preview, None, False

    return None, preview, "ERR_BAD_PAYLOAD", False


def _find_next_frame_magic(buf: bytearray, start: int) -> int:
    """在缓冲区中定位最早出现的合法魔数 b'SFB1' 或 b'SFB2'；不存在返回 -1。"""
    i1 = buf.find(MAGIC_SFB1, start)
    i2 = buf.find(MAGIC_SFB2, start)
    if i1 == -1:
        return i2
    if i2 == -1:
        return i1
    return i1 if i1 < i2 else i2


def _ensure_binary_stats(stats: dict[str, Any] | None) -> None:
    if stats is not None:
        for k in ("total_frames", "control_frames", "corrupt_frames", "data_frames"):
            stats.setdefault(k, 0)


def _ensure_text_stats(stats: dict[str, Any] | None) -> None:
    if stats is not None:
        for k in ("total_lines", "encoding_fallbacks", "blank_or_comment_lines", "parse_errors"):
            stats.setdefault(k, 0)


def _iter_binary_core(
    fh: BinaryIO,
    start_offset: int = 0,
    chunk_size: int = 65536,
) -> Iterator[dict[str, Any]]:
    """统一驱动 SFB1 / SFB2 混合二进制帧解析与精确偏移追踪的核心生成器。"""
    read_size = max(int(chunk_size), 1)
    delta = {"total_frames": 0, "control_frames": 0, "corrupt_frames": 0, "encoding_fallbacks": 0}

    def _take_delta() -> dict[str, int]:
        nonlocal delta
        snap = delta
        delta = {"total_frames": 0, "control_frames": 0, "corrupt_frames": 0, "encoding_fallbacks": 0}
        return snap

    buf = bytearray()
    base_offset = start_offset
    pos = 0
    eof = False
    in_sync = True

    def _fill_until(min_avail: int) -> None:
        nonlocal buf, base_offset, pos, eof
        if pos >= 65536 and pos >= (len(buf) // 2):
            del buf[:pos]
            base_offset += pos
            pos = 0
        while not eof and (len(buf) - pos) < min_avail:
            chunk = fh.read(read_size)
            if not chunk:
                eof = True
                break
            buf.extend(chunk)

    while True:
        _fill_until(HEADER_SIZE + CRC_SIZE)
        avail = len(buf) - pos
        if avail == 0 and eof:
            break

        idx = _find_next_frame_magic(buf, pos)
        if idx == -1:
            if not eof:
                keep = min(avail, 3)
                skip = avail - keep
                if skip > 0:
                    pos += skip
                    in_sync = False
                _fill_until(keep + read_size)
                continue
            else:
                tail = bytes(buf[pos:])
                if tail:
                    if in_sync and len(tail) <= 3 and MAGIC_PREFIX.startswith(tail):
                        delta["corrupt_frames"] += 1
                    elif len(tail) >= 2 and (tail.endswith(b"SFB") or tail.endswith(b"SF")):
                        delta["corrupt_frames"] += 1
                pos = len(buf)
                break

        if idx > pos:
            pos = idx
            in_sync = False

        _fill_until(HEADER_SIZE)
        avail = len(buf) - pos
        if avail < HEADER_SIZE:
            delta["corrupt_frames"] += 1
            next_idx = _find_next_frame_magic(buf, pos + 4)
            if next_idx != -1:
                pos = next_idx
                in_sync = False
                continue
            pos = len(buf)
            break

        magic, version, msg_type, flags, reserved_or_tlen, seq, payload_len = HEADER_STRUCT.unpack_from(buf, pos)

        if magic == MAGIC_SFB1:
            if version != 1 or msg_type not in VALID_MSG_TYPES or payload_len > MAX_COMPRESSED_PAYLOAD:
                delta["corrupt_frames"] += 1
                pos += 4
                in_sync = False
                continue
            proto_ver = 1
            tenant_len = 0
        elif magic == MAGIC_SFB2:
            if (
                version != 2
                or msg_type not in VALID_MSG_TYPES
                or reserved_or_tlen < 1
                or reserved_or_tlen > MAX_TENANT_LEN
                or payload_len > MAX_COMPRESSED_PAYLOAD
            ):
                delta["corrupt_frames"] += 1
                pos += 4
                in_sync = False
                continue
            proto_ver = 2
            tenant_len = reserved_or_tlen
        else:
            delta["corrupt_frames"] += 1
            pos += 4
            in_sync = False
            continue

        total_frame_size = HEADER_SIZE + tenant_len + payload_len + CRC_SIZE
        _fill_until(total_frame_size)
        avail = len(buf) - pos
        if avail < total_frame_size:
            delta["corrupt_frames"] += 1
            next_idx = _find_next_frame_magic(buf, pos + 4)
            if next_idx != -1:
                pos = next_idx
                in_sync = False
                continue
            pos = len(buf)
            break

        crc_offset = pos + HEADER_SIZE + tenant_len + payload_len
        (expected_crc,) = CRC_STRUCT.unpack_from(buf, crc_offset)
        actual_crc = zlib.crc32(memoryview(buf)[pos:crc_offset]) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            delta["corrupt_frames"] += 1
            pos += 4
            in_sync = False
            continue

        # SFB2 校验扩展头中的 tenant_bytes
        if proto_ver == 2:
            raw_tbytes = bytes(buf[pos + HEADER_SIZE : pos + HEADER_SIZE + tenant_len])
            try:
                frame_tenant_id = raw_tbytes.decode("utf-8")
            except UnicodeDecodeError:
                delta["corrupt_frames"] += 1
                pos += 4
                in_sync = False
                continue
            if not is_valid_tenant_id(frame_tenant_id):
                delta["corrupt_frames"] += 1
                pos += 4
                in_sync = False
                continue
        else:
            frame_tenant_id = "default"

        frame_offset = base_offset + pos
        payload_start = pos + HEADER_SIZE + tenant_len
        payload_bytes = bytes(buf[payload_start:crc_offset])

        if msg_type == 3:
            if flags & FLAG_GZIP:
                _, err_kind = _decompress_gzip_bounded(payload_bytes, MAX_UNCOMPRESSED_PAYLOAD)
                if err_kind == "OVER_LIMIT":
                    delta["corrupt_frames"] += 1
                    pos += total_frame_size
                    in_sync = True
                    continue
            elif len(payload_bytes) > MAX_UNCOMPRESSED_PAYLOAD:
                delta["corrupt_frames"] += 1
                pos += total_frame_size
                in_sync = True
                continue

            delta["total_frames"] += 1
            delta["control_frames"] += 1
            pos += total_frame_size
            in_sync = True
            continue

        raw_record, raw_payload, parse_error, over_limit = _parse_frame_payload(
            payload_bytes, msg_type, flags
        )
        if over_limit:
            delta["corrupt_frames"] += 1
            pos += total_frame_size
            in_sync = True
            continue

        delta["total_frames"] += 1
        pos += total_frame_size
        in_sync = True

        yield {
            "kind": "record",
            "record": {
                "raw_record": raw_record,
                "raw_payload": raw_payload,
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": parse_error,
                "protocol_version": proto_ver,
                "tenant_id": frame_tenant_id,
                "flags": flags,
            },
            "next_offset": base_offset + pos,
            "next_line": 0,
            "delta": _take_delta(),
        }

    yield {
        "kind": "eof",
        "record": None,
        "next_offset": base_offset + pos,
        "next_line": 0,
        "delta": _take_delta(),
    }


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """流式解析 SFB1 / SFB2 二进制帧，支持任意读取边界重组、压缩炸弹防御与损坏帧重同步。"""
    _ensure_binary_stats(stats)

    should_close = False
    if isinstance(source, (str, Path)):
        fh: BinaryIO = Path(source).open("rb")
        should_close = True
    else:
        fh = source

    try:
        for ev in _iter_binary_core(fh, start_offset=0, chunk_size=chunk_size):
            if stats is not None:
                d = ev["delta"]
                stats["total_frames"] += d["total_frames"]
                stats["control_frames"] += d["control_frames"]
                stats["corrupt_frames"] += d["corrupt_frames"]
            if ev["kind"] == "record":
                if stats is not None:
                    stats["data_frames"] += 1
                yield ev["record"]
    finally:
        if should_close:
            fh.close()


def iter_binary_stream_events(
    source: str | Path,
    start_offset: int = 0,
    chunk_size: int = 65536,
) -> Iterator[dict[str, Any]]:
    """支持断点续传偏移追踪的 SFB1 / SFB2 二进制流事件生成器。"""
    p = Path(source)
    with p.open("rb") as fh:
        if start_offset > 0:
            fh.seek(start_offset)
        yield from _iter_binary_core(fh, start_offset=start_offset, chunk_size=chunk_size)


def _decode_text_line(raw_line: bytes) -> tuple[str, bool]:
    """按 UTF-8 -> GB18030 -> UTF-8(replace) 顺序解码单行字节，返回 (text, used_fallback)。"""
    cleaned = raw_line.rstrip(b"\r\n")
    try:
        return cleaned.decode("utf-8"), False
    except UnicodeDecodeError:
        pass
    try:
        return cleaned.decode("gb18030"), True
    except UnicodeDecodeError:
        return cleaned.decode("utf-8", errors="replace"), True


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """逐行流式解析混合编码文本日志（.log / .txt / .ndjson）。"""
    _ensure_text_stats(stats)

    should_close = False
    if isinstance(source, (str, Path)):
        fh: Any = Path(source).open("rb")
        should_close = True
    else:
        fh = source

    try:
        for line_no, raw in enumerate(fh, start=1):
            if stats is not None:
                stats["total_lines"] += 1

            if isinstance(raw, bytes):
                line_text, used_fallback = _decode_text_line(raw)
                if used_fallback and stats is not None:
                    stats["encoding_fallbacks"] += 1
            else:
                line_text = str(raw).rstrip("\r\n")

            stripped = line_text.strip()
            if not stripped or stripped.startswith("#"):
                if stats is not None:
                    stats["blank_or_comment_lines"] += 1
                continue

            preview = stripped[:MAX_RAW_PAYLOAD_CHARS]
            if stripped.startswith("{"):
                try:
                    obj = json.loads(stripped)
                except (json.JSONDecodeError, ValueError):
                    if stats is not None:
                        stats["parse_errors"] += 1
                    yield {
                        "raw_record": None,
                        "raw_payload": preview,
                        "source_offset": line_no,
                        "parse_error": "ERR_INVALID_JSON",
                    }
                    continue

                if not isinstance(obj, dict):
                    if stats is not None:
                        stats["parse_errors"] += 1
                    yield {
                        "raw_record": None,
                        "raw_payload": preview,
                        "source_offset": line_no,
                        "parse_error": "ERR_INVALID_JSON",
                    }
                    continue

                yield {
                    "raw_record": obj,
                    "raw_payload": preview,
                    "source_offset": line_no,
                    "parse_error": None,
                }
            else:
                kv = parse_kv_line(stripped)
                if kv is None:
                    if stats is not None:
                        stats["parse_errors"] += 1
                    yield {
                        "raw_record": None,
                        "raw_payload": preview,
                        "source_offset": line_no,
                        "parse_error": "ERR_INVALID_KV",
                    }
                    continue

                yield {
                    "raw_record": kv,
                    "raw_payload": preview,
                    "source_offset": line_no,
                    "parse_error": None,
                }
    finally:
        if should_close:
            fh.close()


def iter_text_stream_events(
    source: str | Path,
    start_offset: int = 0,
    start_line: int = 0,
) -> Iterator[dict[str, Any]]:
    """支持字节级 seek 断点续传的混合编码文本日志流事件生成器。"""
    p = Path(source)
    delta = {"total_frames": 0, "control_frames": 0, "corrupt_frames": 0, "encoding_fallbacks": 0}

    def _take_delta() -> dict[str, int]:
        nonlocal delta
        snap = delta
        delta = {"total_frames": 0, "control_frames": 0, "corrupt_frames": 0, "encoding_fallbacks": 0}
        return snap

    with p.open("rb") as fh:
        if start_offset > 0:
            fh.seek(start_offset)
        line_no = start_line

        while True:
            raw = fh.readline()
            if not raw:
                break
            line_no += 1
            next_offset = fh.tell()

            line_text, used_fallback = _decode_text_line(raw)
            if used_fallback:
                delta["encoding_fallbacks"] += 1

            stripped = line_text.strip()
            if not stripped or stripped.startswith("#"):
                continue

            preview = stripped[:MAX_RAW_PAYLOAD_CHARS]
            if stripped.startswith("{"):
                try:
                    obj = json.loads(stripped)
                    if not isinstance(obj, dict):
                        rec = {
                            "raw_record": None,
                            "raw_payload": preview,
                            "source_offset": line_no,
                            "parse_error": "ERR_INVALID_JSON",
                        }
                    else:
                        rec = {
                            "raw_record": obj,
                            "raw_payload": preview,
                            "source_offset": line_no,
                            "parse_error": None,
                        }
                except (json.JSONDecodeError, ValueError):
                    rec = {
                        "raw_record": None,
                        "raw_payload": preview,
                        "source_offset": line_no,
                        "parse_error": "ERR_INVALID_JSON",
                    }
            else:
                kv = parse_kv_line(stripped)
                if kv is None:
                    rec = {
                        "raw_record": None,
                        "raw_payload": preview,
                        "source_offset": line_no,
                        "parse_error": "ERR_INVALID_KV",
                    }
                else:
                    rec = {
                        "raw_record": kv,
                        "raw_payload": preview,
                        "source_offset": line_no,
                        "parse_error": None,
                    }

            yield {
                "kind": "record",
                "record": rec,
                "next_offset": next_offset,
                "next_line": line_no,
                "delta": _take_delta(),
            }

        yield {
            "kind": "eof",
            "record": None,
            "next_offset": fh.tell(),
            "next_line": line_no,
            "delta": _take_delta(),
        }


def classify_source_file(path: Path) -> str | None:
    """根据文件名识别解析器类型：'binary' | 'text' | None。"""
    lower = path.name.lower()
    if lower.endswith(".sfb") or ".sfb." in lower:
        return "binary"
    if lower.endswith((".log", ".txt", ".ndjson")) or any(
        token in lower for token in (".log.", ".txt.", ".ndjson.")
    ):
        return "text"
    return None


def expand_sources(sources: list[str | Path]) -> list[tuple[Path, str, str]]:
    """按路径字典序确定性展开所有输入文件，返回 [(abs_path, source_file_label, kind), ...]。"""
    raw_entries: list[tuple[str, Path, str, str]] = []
    seen_files: set[Path] = set()

    for src in sources:
        p = Path(src).resolve()
        if p.is_file():
            kind = classify_source_file(p)
            if kind is not None and p not in seen_files:
                seen_files.add(p)
                raw_entries.append((p.as_posix(), p, p.name, kind))
        elif p.is_dir():
            dir_files = sorted(
                (child for child in p.rglob("*") if child.is_file()),
                key=lambda c: c.relative_to(p).as_posix(),
            )
            for child in dir_files:
                resolved = child.resolve()
                kind = classify_source_file(resolved)
                if kind is not None and resolved not in seen_files:
                    seen_files.add(resolved)
                    rel_label = child.relative_to(p).as_posix()
                    raw_entries.append((resolved.as_posix(), resolved, rel_label, kind))

    raw_entries.sort(key=lambda item: item[0])

    label_counts: dict[str, int] = {}
    for _, _, label, _ in raw_entries:
        label_counts[label] = label_counts.get(label, 0) + 1

    expanded: list[tuple[Path, str, str]] = []
    used_labels: set[str] = set()
    for _, abs_path, label, kind in raw_entries:
        final_label = label
        if label_counts[label] > 1 or final_label in used_labels:
            candidate = f"{abs_path.parent.name}/{label}"
            if candidate in used_labels:
                candidate = abs_path.as_posix()
            final_label = candidate
        used_labels.add(final_label)
        expanded.append((abs_path, final_label, kind))

    return expanded


def iter_source_records(
    sources: list[str | Path],
    stats: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """统一流式遍历文件与目录，为每条产出记录附加确定性 source_file。"""
    _ensure_binary_stats(stats)
    _ensure_text_stats(stats)

    for abs_path, source_label, kind in expand_sources(sources):
        if kind == "binary":
            for rec in iter_binary_frames(abs_path, stats=stats):
                rec["source_file"] = source_label
                yield rec
        elif kind == "text":
            for rec in iter_text_records(abs_path, stats=stats):
                rec["source_file"] = source_label
                yield rec
