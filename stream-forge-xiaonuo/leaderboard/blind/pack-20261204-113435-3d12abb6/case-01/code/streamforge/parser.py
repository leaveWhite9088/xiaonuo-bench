# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（支持 .sfb 二进制帧与混合编码文本日志）。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import struct
from typing import Any, BinaryIO, Iterator
import zlib

HEADER_STRUCT = struct.Struct(">4sBBHHII")
MAGIC = b"SFB1"
MAGIC_V2 = b"SFB2"
TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
FLAG_GZIP = 0x0001
MAX_PAYLOAD_LEN = 65536
MAX_DECOMPRESSED_LEN = 2_097_152
MAX_RAW_PAYLOAD_PREVIEW = 1024
TEXT_EXTENSIONS = {".log", ".txt", ".ndjson"}


def _inc_stat(stats: dict[str, int] | None, key: str, delta: int = 1) -> None:
    if stats is not None:
        stats[key] = stats.get(key, 0) + delta


def _parse_kv_line(line: str) -> tuple[dict[str, Any] | None, str | None]:
    """解析空格分隔的 key=value 行，支持双引号包裹含空格的值。"""
    n = len(line)
    i = 0
    result: dict[str, Any] = {}

    while i < n:
        while i < n and line[i].isspace():
            i += 1
        if i >= n:
            break

        eq_idx = line.find("=", i)
        if eq_idx == -1 or eq_idx == i:
            return None, "ERR_INVALID_KV"
        key = line[i:eq_idx]
        if any(ch.isspace() for ch in key):
            return None, "ERR_INVALID_KV"

        i = eq_idx + 1
        if i < n and line[i] == '"':
            i += 1
            chars: list[str] = []
            closed = False
            while i < n:
                ch = line[i]
                if ch == "\\" and i + 1 < n:
                    nxt = line[i + 1]
                    if nxt in ('"', "\\"):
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
                return None, "ERR_INVALID_KV"
            if i < n and not line[i].isspace():
                return None, "ERR_INVALID_KV"
            result[key] = "".join(chars)
        else:
            start = i
            while i < n and not line[i].isspace():
                i += 1
            result[key] = line[start:i]

    if not result:
        return None, "ERR_INVALID_KV"
    return result, None


def _decompress_gzip_bounded(data: bytes, max_len: int) -> tuple[bytes | None, str | None]:
    """受限 gzip 解压：防止压缩炸弹 OOM。
    返回 (payload_bytes, error_kind):
      - (bytes, None): 解压成功
      - (None, "OVERFLOW"): 解压后超过协议上限
      - (None, "BAD_GZIP"): 解压失败（损坏压缩流）
    """
    try:
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out = dec.decompress(data, max_len + 1)
        if len(out) > max_len:
            return None, "OVERFLOW"
        tail = dec.flush()
        if len(out) + len(tail) > max_len:
            return None, "OVERFLOW"
        if not dec.eof:
            return None, "BAD_GZIP"
        return out + tail, None
    except zlib.error:
        return None, "BAD_GZIP"


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析二进制帧（跳过 msg_type == 3 的控制帧）。"""
    if chunk_size < 4096:
        chunk_size = 4096

    own_file = False
    if isinstance(source, (str, Path)):
        fh: BinaryIO = Path(source).open("rb")
        own_file = True
    else:
        fh = source

    try:
        buf = bytearray()
        pos = 0
        base_offset = 0  # buf[0] 在整个流中的起始字节偏移
        eof = False

        def compact_to(new_pos: int) -> None:
            nonlocal pos, base_offset
            if new_pos > 0:
                del buf[:new_pos]
                base_offset += new_pos
                pos = 0

        def fill_at_least(needed: int) -> bool:
            nonlocal eof
            while (len(buf) - pos) < needed and not eof:
                chunk = fh.read(chunk_size)
                if not chunk:
                    eof = True
                    break
                buf.extend(chunk)
            return (len(buf) - pos) >= needed

        while True:
            # 1. 查找下一处 MAGIC (SFB1 或 SFB2)
            while True:
                idx1 = buf.find(MAGIC, pos)
                idx2 = buf.find(MAGIC_V2, pos)
                if idx1 != -1 and idx2 != -1:
                    pos = min(idx1, idx2)
                    break
                if idx1 != -1:
                    pos = idx1
                    break
                if idx2 != -1:
                    pos = idx2
                    break
                if eof:
                    pos = len(buf)
                    break
                # 未找到 MAGIC：保留最后最多 3 字节以防跨 chunk 边界
                keep = min(3, len(buf) - pos)
                drop = len(buf) - keep
                if drop > 0:
                    compact_to(drop)
                chunk = fh.read(chunk_size)
                if not chunk:
                    eof = True
                    break
                buf.extend(chunk)

            if pos >= len(buf):
                break

            # 定期压缩缓冲区前缀，控制内存
            if pos > 65536:
                compact_to(pos)

            # 2. 读取 18 字节帧头
            if not fill_at_least(HEADER_STRUCT.size):
                _inc_stat(stats, "corrupt_frames", 1)
                pos += 1
                continue

            frame_offset = base_offset + pos
            magic, version, msg_type, flags, field_8_9, seq, payload_len = HEADER_STRUCT.unpack_from(buf, pos)

            # 3. 校验帧头合法性（区分 SFB1 与 SFB2）
            if magic == MAGIC:
                if version != 1 or msg_type not in (1, 2, 3) or payload_len > MAX_PAYLOAD_LEN:
                    _inc_stat(stats, "corrupt_frames", 1)
                    pos += 1
                    continue
                tenant_len = 0
                protocol_version = 1
            elif magic == MAGIC_V2:
                tenant_len = field_8_9
                if (
                    version != 2
                    or msg_type not in (1, 2, 3)
                    or not (1 <= tenant_len <= 64)
                    or payload_len > MAX_PAYLOAD_LEN
                ):
                    _inc_stat(stats, "corrupt_frames", 1)
                    pos += 1
                    continue
                protocol_version = 2
            else:
                _inc_stat(stats, "corrupt_frames", 1)
                pos += 1
                continue

            payload_start_rel = HEADER_STRUCT.size + tenant_len
            frame_len = payload_start_rel + payload_len + 4
            if not fill_at_least(frame_len):
                _inc_stat(stats, "corrupt_frames", 1)
                pos += 1
                continue

            # 4. 校验 CRC32
            crc_offset = pos + payload_start_rel + payload_len
            expected_crc = struct.unpack_from(">I", buf, crc_offset)[0]
            actual_crc = zlib.crc32(memoryview(buf)[pos:crc_offset]) & 0xFFFFFFFF
            if actual_crc != expected_crc:
                _inc_stat(stats, "corrupt_frames", 1)
                pos += 1
                continue

            # 校验 SFB2 tenant_bytes
            tenant_id = "default"
            if protocol_version == 2:
                t_raw = bytes(buf[pos + HEADER_STRUCT.size : pos + payload_start_rel])
                try:
                    tenant_id = t_raw.decode("utf-8")
                except UnicodeDecodeError:
                    _inc_stat(stats, "corrupt_frames", 1)
                    pos += 1
                    continue
                if not TENANT_RE.match(tenant_id):
                    _inc_stat(stats, "corrupt_frames", 1)
                    pos += 1
                    continue

            # 5. 帧边界与 CRC 合法，提取负载并推进指针
            raw_payload_bytes = bytes(buf[pos + payload_start_rel : crc_offset])
            pos += frame_len
            if stats is not None:
                stats["_last_end_offset"] = base_offset + pos

            if msg_type == 3:
                _inc_stat(stats, "total_frames", 1)
                _inc_stat(stats, "control_frames", 1)
                continue

            # 6. 处理可选 gzip 解压
            parse_error: str | None = None
            payload_bytes = raw_payload_bytes
            if flags & FLAG_GZIP:
                decompressed, err_kind = _decompress_gzip_bounded(raw_payload_bytes, MAX_DECOMPRESSED_LEN)
                if err_kind == "OVERFLOW":
                    _inc_stat(stats, "corrupt_frames", 1)
                    continue
                if err_kind == "BAD_GZIP" or decompressed is None:
                    parse_error = "ERR_BAD_PAYLOAD"
                else:
                    payload_bytes = decompressed

            _inc_stat(stats, "total_frames", 1)
            _inc_stat(stats, "data_frames", 1)

            if parse_error is not None:
                raw_preview = raw_payload_bytes[:MAX_RAW_PAYLOAD_PREVIEW].decode("utf-8", errors="replace")
                yield {
                    "raw_record": None,
                    "raw_payload": raw_preview,
                    "source_offset": frame_offset,
                    "seq": seq,
                    "msg_type": msg_type,
                    "parse_error": parse_error,
                    "protocol_version": protocol_version,
                    "tenant_id": tenant_id,
                    "flags": flags,
                }
                continue

            # 7. UTF-8 解码与 JSON/KV 解析
            try:
                text = payload_bytes.decode("utf-8")
            except UnicodeDecodeError:
                raw_preview = payload_bytes[:MAX_RAW_PAYLOAD_PREVIEW].decode("utf-8", errors="replace")
                yield {
                    "raw_record": None,
                    "raw_payload": raw_preview,
                    "source_offset": frame_offset,
                    "seq": seq,
                    "msg_type": msg_type,
                    "parse_error": "ERR_BAD_PAYLOAD",
                    "protocol_version": protocol_version,
                    "tenant_id": tenant_id,
                    "flags": flags,
                }
                continue

            raw_preview = text[:MAX_RAW_PAYLOAD_PREVIEW]
            raw_record: dict[str, Any] | None = None

            if msg_type == 1:
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        raw_record = parsed
                    else:
                        parse_error = "ERR_INVALID_JSON"
                except Exception:
                    parse_error = "ERR_INVALID_JSON"
            else:  # msg_type == 2
                raw_record, parse_error = _parse_kv_line(text.strip())

            yield {
                "raw_record": raw_record,
                "raw_payload": raw_preview,
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": parse_error,
                "protocol_version": protocol_version,
                "tenant_id": tenant_id,
                "flags": flags,
            }
    finally:
        if own_file:
            fh.close()


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合编码文本日志（UTF-8 -> GB18030 -> UTF-8 replace）。"""
    own_file = False
    if isinstance(source, (str, Path)):
        fh: BinaryIO = Path(source).open("rb")
        own_file = True
    else:
        fh = source

    try:
        for line_no, raw_line in enumerate(fh, start=1):
            _inc_stat(stats, "total_lines", 1)
            line_bytes = raw_line.rstrip(b"\r\n")

            try:
                text = line_bytes.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    text = line_bytes.decode("gb18030")
                    _inc_stat(stats, "encoding_fallbacks", 1)
                except UnicodeDecodeError:
                    text = line_bytes.decode("utf-8", errors="replace")
                    _inc_stat(stats, "encoding_fallbacks", 1)

            stripped = text.strip()
            if not stripped or stripped.startswith("#"):
                _inc_stat(stats, "blank_or_comment_lines", 1)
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
                raw_record, parse_error = _parse_kv_line(stripped)

            if parse_error is not None:
                _inc_stat(stats, "parse_errors", 1)

            yield {
                "raw_record": raw_record,
                "raw_payload": stripped[:MAX_RAW_PAYLOAD_PREVIEW],
                "source_offset": line_no,
                "parse_error": parse_error,
            }
    finally:
        if own_file:
            fh.close()


def _is_binary_source(path: Path) -> bool:
    return ".sfb" in path.name.lower()


def _is_text_source(path: Path) -> bool:
    return path.suffix.lower() in TEXT_EXTENSIONS


def expand_sources(sources: list[str | Path]) -> list[tuple[Path, str]]:
    """按路径字典序确定性展开文件与目录，返回 [(绝对路径, 规范source_file名称)]。"""
    discovered: list[tuple[Path, str]] = []
    seen_resolved: set[Path] = set()

    normalized_inputs = sorted((Path(s) for s in sources), key=lambda p: str(p))
    for src in normalized_inputs:
        if src.is_dir():
            files = sorted(
                (p for p in src.rglob("*") if p.is_file() and (_is_binary_source(p) or _is_text_source(p))),
                key=lambda p: p.relative_to(src).as_posix(),
            )
            for f in files:
                res = f.resolve()
                if res in seen_resolved:
                    continue
                seen_resolved.add(res)
                discovered.append((f, f.relative_to(src).as_posix()))
        elif src.is_file():
            res = src.resolve()
            if res in seen_resolved:
                continue
            seen_resolved.add(res)
            discovered.append((src, src.name))

    # 若存在同名 source_file 冲突，回退使用完整规范路径避免冲突
    name_counts: dict[str, int] = {}
    for _, sf in discovered:
        name_counts[sf] = name_counts.get(sf, 0) + 1

    final_list: list[tuple[Path, str]] = []
    for path, sf in discovered:
        if name_counts.get(sf, 0) > 1:
            final_list.append((path, str(path.resolve()).replace(os.sep, "/")))
        else:
            final_list.append((path, sf))
    return final_list


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录，按路径字典序确定性流式产出记录。"""
    for path, source_file in expand_sources(sources):
        if _is_binary_source(path):
            for item in iter_binary_frames(path, stats=stats):
                item["source_file"] = source_file
                yield item
        elif _is_text_source(path):
            for item in iter_text_records(path, stats=stats):
                item["source_file"] = source_file
                yield item
