# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（streamforge/parser.py）。"""
from __future__ import annotations

import json
from pathlib import Path
import re
import struct
from typing import BinaryIO, Iterator
import zlib

MAGIC_V1 = b"SFB1"
MAGIC_V2 = b"SFB2"
MAGIC = MAGIC_V1
TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER_STRUCT.size  # 18
CRC_SIZE = 4
MIN_FRAME_SIZE = HEADER_SIZE + CRC_SIZE  # 22
MAX_PAYLOAD_LEN = 65536
MAX_DECOMPRESSED_SIZE = 2_097_152
FLAG_GZIP = 0x0001
MAX_RAW_PAYLOAD_CHARS = 1024

TEXT_EXTENSIONS = {".log", ".txt", ".ndjson"}


def _truncate_text(text: str, limit: int = MAX_RAW_PAYLOAD_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit]


def _inc(stats: dict | None, key: str, delta: int = 1) -> None:
    if stats is not None:
        stats[key] = stats.get(key, 0) + delta


def _init_binary_stats(stats: dict | None) -> None:
    if stats is None:
        return
    stats.setdefault("total_frames", 0)
    stats.setdefault("control_frames", 0)
    stats.setdefault("corrupt_frames", 0)
    stats.setdefault("data_frames", 0)


def _init_text_stats(stats: dict | None) -> None:
    if stats is None:
        return
    stats.setdefault("total_lines", 0)
    stats.setdefault("encoding_fallbacks", 0)
    stats.setdefault("blank_or_comment_lines", 0)
    stats.setdefault("parse_errors", 0)


def parse_kv_line(text: str) -> dict | None:
    """解析空格分隔的 key=value 行，支持双引号包裹含空格与转义的值。"""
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
        key_start = i
        while i < n and s[i] != "=" and not s[i].isspace():
            i += 1
        key = s[key_start:i]
        if not key or i >= n or s[i] != "=":
            return None
        i += 1  # skip '='
        if i < n and s[i] == '"':
            i += 1
            chars: list[str] = []
            closed = False
            while i < n:
                ch = s[i]
                if ch == "\\" and i + 1 < n:
                    nxt = s[i + 1]
                    if nxt in ('"', "\\"):
                        chars.append(nxt)
                    elif nxt == "n":
                        chars.append("\n")
                    elif nxt == "r":
                        chars.append("\r")
                    elif nxt == "t":
                        chars.append("\t")
                    else:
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
                return None
            if i < n and not s[i].isspace():
                return None
            value = "".join(chars)
        else:
            val_start = i
            while i < n and not s[i].isspace():
                i += 1
            value = s[val_start:i]
        result[key] = value
    return result if result else None


def _decompress_gzip_bounded(payload: bytes, max_size: int = MAX_DECOMPRESSED_SIZE) -> tuple[bytes | None, str | None]:
    """有界 gzip 解压。

    返回 (data, status):
      - status == None: 成功
      - status == "too_large": 超过协议上限，应计入 corrupt_frames
      - status == "bad_payload": 损坏/截断 gzip，应计入 data_frames 并送 DLQ
    """
    try:
        decomp = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
        out = bytearray()
        view = memoryview(payload)
        pos = 0
        step = 16384
        while pos < len(view):
            chunk = view[pos : pos + step]
            pos += step
            remaining = max_size + 1 - len(out)
            if remaining <= 0:
                return None, "too_large"
            part = decomp.decompress(chunk, remaining)
            out.extend(part)
            if len(out) > max_size:
                return None, "too_large"
            if decomp.unconsumed_tail:
                return None, "too_large"
        remaining = max_size + 1 - len(out)
        if remaining <= 0:
            return None, "too_large"
        tail = decomp.flush(remaining)
        out.extend(tail)
        if len(out) > max_size:
            return None, "too_large"
        if not decomp.eof:
            return None, "bad_payload"
        return bytes(out), None
    except zlib.error:
        return None, "bad_payload"


def _parse_frame_payload(
    msg_type: int,
    flags: int,
    payload: bytes,
) -> tuple[dict | None, str, str | None, bool]:
    """解析合法帧负载。

    返回 (raw_record, raw_payload_text, parse_error, is_corrupt_bomb)。
    """
    if flags & FLAG_GZIP:
        data, status = _decompress_gzip_bounded(payload, MAX_DECOMPRESSED_SIZE)
        if status == "too_large":
            return None, "", None, True
        if status == "bad_payload" or data is None:
            raw_preview = _truncate_text(payload.decode("utf-8", errors="replace"))
            return None, raw_preview, "ERR_BAD_PAYLOAD", False
    else:
        data = payload

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raw_preview = _truncate_text(data.decode("utf-8", errors="replace"))
        return None, raw_preview, "ERR_BAD_PAYLOAD", False

    raw_preview = _truncate_text(text)

    if msg_type == 1:
        try:
            obj = json.loads(text)
        except Exception:
            return None, raw_preview, "ERR_INVALID_JSON", False
        if not isinstance(obj, dict):
            return None, raw_preview, "ERR_INVALID_JSON", False
        return obj, raw_preview, None, False

    if msg_type == 2:
        obj = parse_kv_line(text)
        if obj is None:
            return None, raw_preview, "ERR_INVALID_KV", False
        return obj, raw_preview, None, False

    return None, raw_preview, "ERR_BAD_PAYLOAD", False


def _find_next_magic(buf: bytearray, start: int) -> int:
    idx1 = buf.find(MAGIC_V1, start)
    idx2 = buf.find(MAGIC_V2, start)
    if idx1 == -1:
        return idx2
    if idx2 == -1:
        return idx1
    return idx1 if idx1 < idx2 else idx2


def _has_short_magic_prefix(data: bytes) -> bool:
    for k in range(min(3, len(data)), 0, -1):
        tail = data[-k:]
        if MAGIC_V1.startswith(tail) or MAGIC_V2.startswith(tail):
            return True
    return False


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析自定义二进制帧（同时支持 SFB1 与 SFB2 混合流）。"""
    _init_binary_stats(stats)
    should_close = False
    if isinstance(source, (str, Path)):
        fh: BinaryIO = open(source, "rb")
        should_close = True
    else:
        fh = source

    eff_chunk = max(4096, int(chunk_size or 65536))
    buf = bytearray()
    base_offset = 0
    pos = 0
    eof = False

    try:
        while True:
            # 及时压缩已消费的前缀，确保内存有界
            if pos >= 65536 or (pos > 0 and pos * 2 >= len(buf)):
                del buf[:pos]
                base_offset += pos
                pos = 0

            # 确保缓冲尽量足够解析当前帧
            while not eof and (len(buf) - pos) < HEADER_SIZE:
                chunk = fh.read(eff_chunk)
                if not chunk:
                    eof = True
                    break
                buf.extend(chunk)

            avail = len(buf) - pos
            if avail == 0:
                break

            if avail < 4:
                rem = bytes(buf[pos:])
                if _has_short_magic_prefix(rem):
                    _inc(stats, "corrupt_frames")
                break

            idx = _find_next_magic(buf, pos)
            if idx == -1:
                if eof:
                    tail = bytes(buf[max(pos, len(buf) - 3) :])
                    if _has_short_magic_prefix(tail):
                        _inc(stats, "corrupt_frames")
                    break
                # 保留末尾 3 字节以防魔数跨 chunk 边界
                keep_from = max(pos, len(buf) - 3)
                pos = keep_from
                chunk = fh.read(eff_chunk)
                if not chunk:
                    eof = True
                    continue
                buf.extend(chunk)
                continue

            # 跳过魔数前的噪声字节
            pos = idx
            avail = len(buf) - pos
            while not eof and avail < HEADER_SIZE:
                chunk = fh.read(eff_chunk)
                if not chunk:
                    eof = True
                    break
                buf.extend(chunk)
                avail = len(buf) - pos

            if avail < HEADER_SIZE:
                _inc(stats, "corrupt_frames")
                break

            magic, version, msg_type, flags, ext_field, seq, payload_len = HEADER_STRUCT.unpack_from(buf, pos)
            if magic == MAGIC_V1:
                if version != 1 or msg_type not in (1, 2, 3) or payload_len > MAX_PAYLOAD_LEN:
                    _inc(stats, "corrupt_frames")
                    pos += 1
                    continue
                tenant_len = 0
                proto_ver = 1
            elif magic == MAGIC_V2:
                tenant_len = ext_field
                if (
                    version != 2
                    or msg_type not in (1, 2, 3)
                    or not (1 <= tenant_len <= 64)
                    or payload_len > MAX_PAYLOAD_LEN
                ):
                    _inc(stats, "corrupt_frames")
                    pos += 1
                    continue
                proto_ver = 2
            else:
                _inc(stats, "corrupt_frames")
                pos += 1
                continue

            frame_len = HEADER_SIZE + tenant_len + payload_len + CRC_SIZE
            while not eof and (len(buf) - pos) < frame_len:
                need = frame_len - (len(buf) - pos)
                chunk = fh.read(max(eff_chunk, need))
                if not chunk:
                    eof = True
                    break
                buf.extend(chunk)

            if (len(buf) - pos) < frame_len:
                _inc(stats, "corrupt_frames")
                pos += 1
                continue

            frame_offset = base_offset + pos
            tenant_start = pos + HEADER_SIZE
            payload_start = tenant_start + tenant_len
            payload_end = payload_start + payload_len
            expected_crc = struct.unpack_from(">I", buf, payload_end)[0]
            actual_crc = zlib.crc32(memoryview(buf)[pos:payload_end]) & 0xFFFFFFFF

            if actual_crc != expected_crc:
                _inc(stats, "corrupt_frames")
                pos += 1
                continue

            if proto_ver == 2:
                try:
                    tenant_id = bytes(buf[tenant_start:payload_start]).decode("utf-8")
                except UnicodeDecodeError:
                    _inc(stats, "corrupt_frames")
                    pos += 1
                    continue
                if not TENANT_ID_RE.match(tenant_id):
                    _inc(stats, "corrupt_frames")
                    pos += 1
                    continue
            else:
                tenant_id = "default"

            payload_bytes = bytes(buf[payload_start:payload_end])
            pos += frame_len

            if msg_type == 3:
                _inc(stats, "total_frames")
                _inc(stats, "control_frames")
                continue

            raw_record, raw_preview, parse_error, is_bomb = _parse_frame_payload(
                msg_type, flags, payload_bytes
            )
            if is_bomb:
                _inc(stats, "corrupt_frames")
                continue

            _inc(stats, "total_frames")
            _inc(stats, "data_frames")
            yield {
                "raw_record": raw_record,
                "raw_payload": raw_preview,
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": parse_error,
                "protocol_version": proto_ver,
                "tenant_id": tenant_id,
                "flags": flags,
            }
    finally:
        if should_close:
            fh.close()


def _decode_text_line(raw_line: bytes) -> tuple[str, bool]:
    """逐行按 utf-8 -> gb18030 -> utf-8(replace) 顺序解码。"""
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
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合文本日志（.log / .txt / .ndjson）。"""
    _init_text_stats(stats)
    should_close = False
    if isinstance(source, (str, Path)):
        fh: BinaryIO = open(source, "rb")
        should_close = True
    else:
        fh = source

    line_no = 0
    try:
        for raw_line in fh:
            line_no += 1
            _inc(stats, "total_lines")
            stripped_bytes = raw_line.rstrip(b"\r\n")
            text, used_fallback = _decode_text_line(stripped_bytes)
            if used_fallback:
                _inc(stats, "encoding_fallbacks")

            stripped = text.strip()
            if not stripped or stripped.startswith("#"):
                _inc(stats, "blank_or_comment_lines")
                continue

            raw_preview = _truncate_text(stripped)
            if stripped.startswith("{"):
                try:
                    obj = json.loads(stripped)
                except Exception:
                    _inc(stats, "parse_errors")
                    yield {
                        "raw_record": None,
                        "raw_payload": raw_preview,
                        "source_offset": line_no,
                        "parse_error": "ERR_INVALID_JSON",
                    }
                    continue
                if not isinstance(obj, dict):
                    _inc(stats, "parse_errors")
                    yield {
                        "raw_record": None,
                        "raw_payload": raw_preview,
                        "source_offset": line_no,
                        "parse_error": "ERR_INVALID_JSON",
                    }
                    continue
                yield {
                    "raw_record": obj,
                    "raw_payload": raw_preview,
                    "source_offset": line_no,
                    "parse_error": None,
                }
            else:
                obj = parse_kv_line(stripped)
                if obj is None:
                    _inc(stats, "parse_errors")
                    yield {
                        "raw_record": None,
                        "raw_payload": raw_preview,
                        "source_offset": line_no,
                        "parse_error": "ERR_INVALID_KV",
                    }
                    continue
                yield {
                    "raw_record": obj,
                    "raw_payload": raw_preview,
                    "source_offset": line_no,
                    "parse_error": None,
                }
    finally:
        if should_close:
            fh.close()


def _is_binary_source(path: Path) -> bool:
    return ".sfb" in path.name.lower()


def _is_text_source(path: Path) -> bool:
    return path.suffix.lower() in TEXT_EXTENSIONS


def expand_sources(sources: list[str | Path]) -> list[tuple[Path, str]]:
    """按路径字典序确定性展开文件与目录，返回 (绝对路径, source_file 标签)。"""
    results: list[tuple[Path, str]] = []
    seen: set[str] = set()

    for src in sources:
        p = Path(src)
        if not p.exists():
            continue
        if p.is_file():
            key = str(p.resolve())
            if key not in seen and (_is_binary_source(p) or _is_text_source(p)):
                seen.add(key)
                results.append((p.resolve(), p.name))
        elif p.is_dir():
            children = sorted(
                (c for c in p.rglob("*") if c.is_file()),
                key=lambda x: str(x.relative_to(p)).replace("\\", "/"),
            )
            for child in children:
                key = str(child.resolve())
                if key not in seen and (_is_binary_source(child) or _is_text_source(child)):
                    seen.add(key)
                    rel = str(child.relative_to(p)).replace("\\", "/")
                    results.append((child.resolve(), rel))
    return results


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录，流式产出带 source_file 的记录。"""
    for file_path, label in expand_sources(sources):
        if _is_binary_source(file_path):
            for rec in iter_binary_frames(file_path, stats=stats):
                rec["source_file"] = label
                yield rec
        elif _is_text_source(file_path):
            for rec in iter_text_records(file_path, stats=stats):
                rec["source_file"] = label
                yield rec
