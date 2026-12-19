# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（SFB1 二进制帧 + 混合编码文本日志）。"""
from __future__ import annotations

import json
from pathlib import Path
import struct
from typing import BinaryIO, Iterator
import zlib

MAGIC_SFB1 = b"SFB1"
PROTO_VERSION_1 = 1
HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER_STRUCT.size  # 18 bytes
CRC_STRUCT = struct.Struct(">I")
CRC_SIZE = CRC_STRUCT.size  # 4 bytes

FLAG_GZIP = 0x0001
MSG_JSON = 1
MSG_KV = 2
MSG_CONTROL = 3

MAX_PAYLOAD_LEN = 65536
MAX_DECOMPRESSED_LEN = 2_097_152  # 2 MiB
MAX_RAW_PAYLOAD_CHARS = 1024
TEXT_SUFFIXES = {".log", ".txt", ".ndjson"}


class _DecompressLimitError(Exception):
    """解压后超出协议单帧上限。"""


def _init_binary_stats(stats: dict | None) -> dict:
    target = stats if stats is not None else {}
    for key in ("total_frames", "control_frames", "corrupt_frames", "data_frames"):
        target.setdefault(key, 0)
    return target


def _init_text_stats(stats: dict | None) -> dict:
    target = stats if stats is not None else {}
    for key in ("total_lines", "encoding_fallbacks", "blank_or_comment_lines", "parse_errors"):
        target.setdefault(key, 0)
    return target


def _decompress_gzip_limited(payload: bytes, limit: int = MAX_DECOMPRESSED_LEN) -> bytes:
    """使用 zlib 流式解压 gzip（支持多 member），严格限制最大解压字节数防炸弹。"""
    if not payload:
        raise zlib.error("empty gzip payload")

    chunks: list[bytes] = []
    total = 0
    remaining = payload

    while remaining:
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        # 每次最多允许产出 limit + 1 - total 字节，超过立即中止
        allowance = (limit + 1) - total
        if allowance <= 0:
            raise _DecompressLimitError("decompressed payload exceeds protocol limit")
        out = decomp.decompress(remaining, allowance)
        total += len(out)
        if total > limit:
            raise _DecompressLimitError("decompressed payload exceeds protocol limit")
        chunks.append(out)

        if decomp.unconsumed_tail:
            # 仍有未消费数据说明触发了 max_length 上限
            extra = decomp.decompress(decomp.unconsumed_tail, 1)
            if extra:
                raise _DecompressLimitError("decompressed payload exceeds protocol limit")
            # 防御性继续消耗剩余
            tail = decomp.unconsumed_tail
            while tail:
                part = decomp.decompress(tail, (limit + 1) - total)
                total += len(part)
                if total > limit:
                    raise _DecompressLimitError("decompressed payload exceeds protocol limit")
                chunks.append(part)
                tail = decomp.unconsumed_tail

        flushed = decomp.flush((limit + 1) - total)
        total += len(flushed)
        if total > limit:
            raise _DecompressLimitError("decompressed payload exceeds protocol limit")
        chunks.append(flushed)

        if not decomp.eof:
            raise zlib.error("incomplete gzip stream")
        remaining = decomp.unused_data

    return b"".join(chunks)


def parse_kv_line(text: str) -> dict[str, str] | None:
    """解析空格分隔的 key=value 行，支持双引号包裹与转义。失败返回 None。"""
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

        eq_idx = s.find("=", i)
        if eq_idx == -1 or eq_idx == i:
            return None
        key = s[i:eq_idx]
        if any(ch.isspace() or ch == '"' for ch in key):
            return None

        i = eq_idx + 1
        if i < n and s[i] == '"':
            i += 1
            buf_chars: list[str] = []
            closed = False
            while i < n:
                ch = s[i]
                if ch == "\\":
                    if i + 1 >= n:
                        return None
                    nxt = s[i + 1]
                    if nxt == "n":
                        buf_chars.append("\n")
                    elif nxt == "r":
                        buf_chars.append("\r")
                    elif nxt == "t":
                        buf_chars.append("\t")
                    elif nxt in ('"', "\\"):
                        buf_chars.append(nxt)
                    else:
                        buf_chars.append(nxt)
                    i += 2
                elif ch == '"':
                    i += 1
                    closed = True
                    break
                else:
                    buf_chars.append(ch)
                    i += 1
            if not closed:
                return None
            # 引号结束后必须是空白或行尾
            if i < n and not s[i].isspace():
                return None
            result[key] = "".join(buf_chars)
        else:
            start = i
            while i < n and not s[i].isspace():
                if s[i] == '"':
                    return None
                i += 1
            result[key] = s[start:i]

    return result if result else None


def _decode_payload_record(
    raw_bytes: bytes,
    msg_type: int,
) -> tuple[dict | None, str, str | None]:
    """将解压后的字节负载解码为 (raw_record, raw_payload_truncated, parse_error)。"""
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        preview = raw_bytes[: MAX_RAW_PAYLOAD_CHARS * 4].decode("utf-8", errors="replace")
        return None, preview[:MAX_RAW_PAYLOAD_CHARS], "ERR_BAD_PAYLOAD"

    raw_payload = text[:MAX_RAW_PAYLOAD_CHARS]
    if msg_type == MSG_JSON:
        try:
            obj = json.loads(text)
        except Exception:
            return None, raw_payload, "ERR_INVALID_JSON"
        if not isinstance(obj, dict):
            return None, raw_payload, "ERR_INVALID_JSON"
        return obj, raw_payload, None

    if msg_type == MSG_KV:
        kv = parse_kv_line(text)
        if kv is None:
            return None, raw_payload, "ERR_INVALID_KV"
        return kv, raw_payload, None

    return None, raw_payload, "ERR_BAD_PAYLOAD"


def _has_trailing_magic_prefix(tail: bytes) -> bool:
    """检查 EOF 残尾是否包含被截断的 SFB1 短魔数前缀（S / SF / SFB）。"""
    length = len(tail)
    for k in (3, 2, 1):
        if length >= k and tail[length - k : length] == MAGIC_SFB1[:k]:
            return True
    return False


def _iter_binary_frames_cursor(
    fh: BinaryIO,
    *,
    chunk_size: int = 65536,
    base_offset: int = 0,
) -> Iterator[tuple[dict | None, int, dict[str, int]]]:
    """带精确安全字节偏移的流式二进制帧解析器。

    产出 (record_or_none, next_safe_byte_offset, delta_stats)。
    next_safe_byte_offset 表示严格小于该偏移的所有字节都已被完整解析与计数，
    可用于崩溃恢复时精确 fh.seek(offset)。
    """
    read_size = max(1, int(chunk_size))
    buf = bytearray()
    pos = 0
    stream_offset = base_offset
    eof = False

    pending_total = 0
    pending_control = 0
    pending_corrupt = 0
    pending_data = 0

    def _take_deltas() -> dict[str, int]:
        nonlocal pending_total, pending_control, pending_corrupt, pending_data
        d = {
            "total_frames": pending_total,
            "control_frames": pending_control,
            "corrupt_frames": pending_corrupt,
            "data_frames": pending_data,
        }
        pending_total = 0
        pending_control = 0
        pending_corrupt = 0
        pending_data = 0
        return d

    while True:
        # 从 buf[pos:] 解析所有可确认边界的帧
        while pos < len(buf):
            idx = buf.find(MAGIC_SFB1, pos)
            if idx == -1:
                if eof:
                    tail = bytes(buf[pos:])
                    if _has_trailing_magic_prefix(tail):
                        pending_corrupt += 1
                    pos = len(buf)
                    yield None, stream_offset + pos, _take_deltas()
                    return
                # 保留末尾 3 字节以防跨 chunk 拆分魔数 "SFB1"
                safe_end = max(pos, len(buf) - 3)
                pos = safe_end
                break

            # 跳过帧间或起始噪声字节
            pos = idx
            avail = len(buf) - pos
            if avail < HEADER_SIZE:
                if eof:
                    pending_corrupt += 1
                    pos = len(buf)
                    yield None, stream_offset + pos, _take_deltas()
                    return
                break

            _magic, version, msg_type, flags, _reserved, seq, payload_len = HEADER_STRUCT.unpack_from(buf, pos)
            if (
                version != PROTO_VERSION_1
                or msg_type not in (MSG_JSON, MSG_KV, MSG_CONTROL)
                or payload_len > MAX_PAYLOAD_LEN
            ):
                pending_corrupt += 1
                pos += 4
                continue

            frame_len = HEADER_SIZE + payload_len + CRC_SIZE
            if avail < frame_len:
                if eof:
                    # 末尾截断半帧：计为损坏后继续在残余字节中搜索可能的后续合法帧
                    pending_corrupt += 1
                    next_idx = buf.find(MAGIC_SFB1, pos + 4)
                    if next_idx != -1:
                        pos = next_idx
                        continue
                    pos = len(buf)
                    yield None, stream_offset + pos, _take_deltas()
                    return
                break

            body_end = pos + HEADER_SIZE + payload_len
            frame_end = body_end + CRC_SIZE
            frame_offset = stream_offset + pos

            expected_crc = CRC_STRUCT.unpack_from(buf, body_end)[0]
            actual_crc = zlib.crc32(memoryview(buf)[pos:body_end]) & 0xFFFFFFFF
            if actual_crc != expected_crc:
                pending_corrupt += 1
                # 从 pos + 4 重新定位下一魔数，防止错误长度吞没后续正常帧
                pos += 4
                continue

            if msg_type == MSG_CONTROL:
                pending_total += 1
                pending_control += 1
                pos = frame_end
                if pending_control >= 256:
                    yield None, stream_offset + pos, _take_deltas()
                continue

            raw_payload_bytes = bytes(memoryview(buf)[pos + HEADER_SIZE : body_end])
            pos = frame_end

            if flags & FLAG_GZIP:
                try:
                    raw_payload_bytes = _decompress_gzip_limited(raw_payload_bytes, MAX_DECOMPRESSED_LEN)
                except _DecompressLimitError:
                    pending_corrupt += 1
                    continue
                except (OSError, EOFError, zlib.error, ValueError):
                    preview = raw_payload_bytes[: MAX_RAW_PAYLOAD_CHARS * 2].decode("latin1", errors="replace")
                    pending_total += 1
                    pending_data += 1
                    rec = {
                        "raw_record": None,
                        "raw_payload": preview[:MAX_RAW_PAYLOAD_CHARS],
                        "source_offset": frame_offset,
                        "seq": seq,
                        "msg_type": msg_type,
                        "parse_error": "ERR_BAD_PAYLOAD",
                    }
                    yield rec, stream_offset + pos, _take_deltas()
                    continue

            raw_record, raw_payload, parse_error = _decode_payload_record(raw_payload_bytes, msg_type)
            pending_total += 1
            pending_data += 1
            rec = {
                "raw_record": raw_record,
                "raw_payload": raw_payload,
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": parse_error,
            }
            yield rec, stream_offset + pos, _take_deltas()

        # 回收已消费的缓冲区前缀，保持 O(1) 内存占用
        if pos > 0:
            del buf[:pos]
            stream_offset += pos
            pos = 0

        if eof:
            if pending_total or pending_control or pending_corrupt or pending_data:
                yield None, stream_offset + len(buf), _take_deltas()
            return

        chunk = fh.read(read_size)
        if not chunk:
            eof = True
        else:
            buf.extend(chunk)
            # 若存在大片噪声但无魔数，定期释放检查点游标
            if len(buf) > MAX_PAYLOAD_LEN * 4 and buf.find(MAGIC_SFB1) == -1:
                discard = len(buf) - 3
                del buf[:discard]
                stream_offset += discard
                yield None, stream_offset, _take_deltas()


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析二进制帧。跳过控制帧，损坏帧计入 corrupt_frames 并自动重同步。"""
    st = _init_binary_stats(stats)
    should_close = False
    if isinstance(source, (str, Path)):
        fh: BinaryIO = open(source, "rb")
        should_close = True
    else:
        fh = source

    try:
        for rec, _safe_offset, delta in _iter_binary_frames_cursor(fh, chunk_size=chunk_size):
            st["total_frames"] += delta["total_frames"]
            st["control_frames"] += delta["control_frames"]
            st["corrupt_frames"] += delta["corrupt_frames"]
            st["data_frames"] += delta["data_frames"]
            if rec is not None:
                yield rec
    finally:
        if should_close:
            fh.close()


def _iter_text_records_cursor(
    fh: BinaryIO,
    *,
    base_byte_offset: int = 0,
    start_line_no: int = 1,
) -> Iterator[tuple[dict | None, int, int, dict[str, int]]]:
    """带精确字节偏移与 1-based 行号的流式混合编码文本解析器。"""
    byte_offset = base_byte_offset
    line_no = start_line_no
    pending_lines = 0
    pending_fallbacks = 0
    pending_blanks = 0
    pending_errors = 0

    def _take_deltas() -> dict[str, int]:
        nonlocal pending_lines, pending_fallbacks, pending_blanks, pending_errors
        d = {
            "total_lines": pending_lines,
            "encoding_fallbacks": pending_fallbacks,
            "blank_or_comment_lines": pending_blanks,
            "parse_errors": pending_errors,
        }
        pending_lines = 0
        pending_fallbacks = 0
        pending_blanks = 0
        pending_errors = 0
        return d

    for raw_line in fh:
        cur_line_no = line_no
        line_no += 1
        byte_offset += len(raw_line)
        pending_lines += 1

        content_bytes = raw_line.rstrip(b"\r\n")
        try:
            text = content_bytes.decode("utf-8")
        except UnicodeDecodeError:
            try:
                text = content_bytes.decode("gb18030")
                pending_fallbacks += 1
            except UnicodeDecodeError:
                text = content_bytes.decode("utf-8", errors="replace")
                pending_fallbacks += 1

        stripped = text.strip()
        if cur_line_no == 1 and stripped.startswith("\ufeff"):
            stripped = stripped.lstrip("\ufeff").strip()

        if not stripped or stripped.startswith("#"):
            pending_blanks += 1
            if pending_blanks >= 256:
                yield None, byte_offset, line_no, _take_deltas()
            continue

        raw_payload = stripped[:MAX_RAW_PAYLOAD_CHARS]
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
            except Exception:
                pending_errors += 1
                rec = {
                    "raw_record": None,
                    "raw_payload": raw_payload,
                    "source_offset": cur_line_no,
                    "parse_error": "ERR_INVALID_JSON",
                }
            else:
                if not isinstance(obj, dict):
                    pending_errors += 1
                    rec = {
                        "raw_record": None,
                        "raw_payload": raw_payload,
                        "source_offset": cur_line_no,
                        "parse_error": "ERR_INVALID_JSON",
                    }
                else:
                    rec = {
                        "raw_record": obj,
                        "raw_payload": raw_payload,
                        "source_offset": cur_line_no,
                        "parse_error": None,
                    }
        else:
            kv = parse_kv_line(stripped)
            if kv is None:
                pending_errors += 1
                rec = {
                    "raw_record": None,
                    "raw_payload": raw_payload,
                    "source_offset": cur_line_no,
                    "parse_error": "ERR_INVALID_KV",
                }
            else:
                rec = {
                    "raw_record": kv,
                    "raw_payload": raw_payload,
                    "source_offset": cur_line_no,
                    "parse_error": None,
                }

        yield rec, byte_offset, line_no, _take_deltas()

    if pending_lines or pending_fallbacks or pending_blanks or pending_errors:
        yield None, byte_offset, line_no, _take_deltas()


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合编码文本日志（UTF-8 -> GB18030 -> replace）。"""
    st = _init_text_stats(stats)
    should_close = False
    if isinstance(source, (str, Path)):
        fh: BinaryIO = open(source, "rb")
        should_close = True
    else:
        fh = source

    try:
        for rec, _byte_off, _next_line, delta in _iter_text_records_cursor(fh):
            st["total_lines"] += delta["total_lines"]
            st["encoding_fallbacks"] += delta["encoding_fallbacks"]
            st["blank_or_comment_lines"] += delta["blank_or_comment_lines"]
            st["parse_errors"] += delta["parse_errors"]
            if rec is not None:
                yield rec
    finally:
        if should_close:
            fh.close()


def classify_source_file(path: Path) -> str | None:
    """识别数据源文件类型：'binary' | 'text' | None。"""
    name_low = path.name.lower()
    if ".sfb" in name_low:
        return "binary"
    if path.suffix.lower() in TEXT_SUFFIXES:
        return "text"
    return None


def expand_sources(sources: list[str | Path]) -> list[tuple[Path, str, str]]:
    """按路径字典序确定性展开文件与目录。

    返回列表元素为 (abs_path, rel_display_name, kind)。
    """
    entries: list[tuple[Path, str, str]] = []
    seen_abs: set[Path] = set()

    for raw in sources:
        p = Path(raw).resolve()
        if p.is_file():
            kind = classify_source_file(p)
            if kind is not None and p not in seen_abs:
                seen_abs.add(p)
                entries.append((p, p.name, kind))
        elif p.is_dir():
            files = sorted((fp for fp in p.rglob("*") if fp.is_file()), key=lambda x: x.relative_to(p).as_posix())
            for fp in files:
                fp_res = fp.resolve()
                kind = classify_source_file(fp_res)
                if kind is not None and fp_res not in seen_abs:
                    seen_abs.add(fp_res)
                    entries.append((fp_res, fp.relative_to(p).as_posix(), kind))

    # 若多个来源目录包含同名相对路径，附加父目录名去歧义，保证 dlq_id 稳定唯一
    counts: dict[str, int] = {}
    for _, rel_name, _ in entries:
        counts[rel_name] = counts.get(rel_name, 0) + 1

    disambiguated: list[tuple[Path, str, str]] = []
    for abs_path, rel_name, kind in entries:
        if counts[rel_name] > 1:
            unique_name = f"{abs_path.parent.name}/{rel_name}"
        else:
            unique_name = rel_name
        disambiguated.append((abs_path, unique_name, kind))
    return disambiguated


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一流式遍历文件与目录，每条记录附加 source_file 字段。"""
    st = stats if stats is not None else {}
    _init_binary_stats(st)
    _init_text_stats(st)

    for abs_path, rel_name, kind in expand_sources(sources):
        if kind == "binary":
            for rec in iter_binary_frames(abs_path, stats=st):
                rec["source_file"] = rel_name
                yield rec
        else:
            for rec in iter_text_records(abs_path, stats=st):
                rec["source_file"] = rel_name
                yield rec
