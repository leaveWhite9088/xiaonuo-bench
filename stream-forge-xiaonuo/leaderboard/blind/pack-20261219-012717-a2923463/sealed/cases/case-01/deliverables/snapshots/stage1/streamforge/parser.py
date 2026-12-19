# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（streamforge/parser.py）。

实现：
- 自定义二进制帧（SFB1）的任意分片边界流式拆帧、gzip 安全解压（含解压炸弹防护）、
  控制帧跳过统计、损坏帧与流末尾半帧/短魔数前缀的精准重同步；
- 混合编码文本日志（UTF-8 -> GB18030 -> UTF-8 replace）逐行流式解析，
  兼容 JSON 行与支持双引号转义的 key=value 行；
- 目录与多分片的字典序确定性流式遍历（iter_source_records）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import struct
from typing import BinaryIO, Iterator
import zlib

HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER_STRUCT.size  # 18
CRC_SIZE = 4
MIN_FRAME_SIZE = HEADER_SIZE + CRC_SIZE  # 22

MAGIC_SFB1 = b"SFB1"
PROTO_VERSION_1 = 1

MSG_TYPE_JSON = 1
MSG_TYPE_KV = 2
MSG_TYPE_CONTROL = 3
VALID_MSG_TYPES = (MSG_TYPE_JSON, MSG_TYPE_KV, MSG_TYPE_CONTROL)

FLAG_GZIP = 0x0001

MAX_PAYLOAD_LEN = 65536
MAX_DECOMPRESSED_LEN = 2 * 1024 * 1024  # 2,097,152 bytes
MAX_RAW_PAYLOAD_CHARS = 1024

TEXT_SUFFIXES = (".log", ".txt", ".ndjson")


def _truncate(text: str, limit: int = MAX_RAW_PAYLOAD_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit]


def _init_binary_stats(stats: dict | None) -> dict:
    if stats is None:
        return {
            "total_frames": 0,
            "control_frames": 0,
            "corrupt_frames": 0,
            "data_frames": 0,
        }
    stats.setdefault("total_frames", 0)
    stats.setdefault("control_frames", 0)
    stats.setdefault("corrupt_frames", 0)
    stats.setdefault("data_frames", 0)
    return stats


def _init_text_stats(stats: dict | None) -> dict:
    if stats is None:
        return {
            "total_lines": 0,
            "encoding_fallbacks": 0,
            "blank_or_comment_lines": 0,
            "parse_errors": 0,
        }
    stats.setdefault("total_lines", 0)
    stats.setdefault("encoding_fallbacks", 0)
    stats.setdefault("blank_or_comment_lines", 0)
    stats.setdefault("parse_errors", 0)
    return stats


def _safe_gzip_decompress(data: bytes, max_len: int = MAX_DECOMPRESSED_LEN) -> tuple[bytes | None, str | None]:
    """安全解压 gzip 负载，支持多成员流，严格限制解压后总字节数不超过 max_len。

    返回 (decompressed_bytes, error_kind):
      - 成功: (bytes, None)
      - 解压超出协议上限 (解压炸弹): (None, "bomb")
      - 解压数据损坏: (None, "bad")
    """
    if not data:
        return None, "bad"

    out_chunks: list[bytes] = []
    total_out = 0
    remaining_data = data
    limit_plus_one = max_len + 1

    try:
        while remaining_data:
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            budget = limit_plus_one - total_out
            if budget <= 0:
                return None, "bomb"

            chunk = decompressor.decompress(remaining_data, budget)
            total_out += len(chunk)
            if total_out > max_len:
                return None, "bomb"
            if chunk:
                out_chunks.append(chunk)

            while decompressor.unconsumed_tail:
                budget = limit_plus_one - total_out
                if budget <= 0:
                    return None, "bomb"
                chunk = decompressor.decompress(decompressor.unconsumed_tail, budget)
                total_out += len(chunk)
                if total_out > max_len:
                    return None, "bomb"
                if chunk:
                    out_chunks.append(chunk)

            tail = decompressor.flush()
            if tail:
                total_out += len(tail)
                if total_out > max_len:
                    return None, "bomb"
                out_chunks.append(tail)

            if not decompressor.eof:
                return None, "bad"

            remaining_data = decompressor.unused_data
            if remaining_data and remaining_data.strip(b"\x00") == b"":
                break
    except zlib.error:
        return None, "bad"

    return b"".join(out_chunks), None


def parse_kv_line(text: str) -> tuple[dict | None, str | None]:
    """解析空格分隔的 key=value 文本行，支持双引号包裹与反斜杠转义。"""
    s = text.strip()
    if not s:
        return None, "ERR_INVALID_KV"

    result: dict[str, str] = {}
    i = 0
    n = len(s)

    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break

        # 解析 key
        key_start = i
        while i < n and s[i] not in ("=", " ", "\t", "\r", "\n"):
            i += 1
        key = s[key_start:i]
        if not key or i >= n or s[i] != "=":
            return None, "ERR_INVALID_KV"

        # 跳过 '='
        i += 1

        # 解析 value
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
                    elif nxt == "t":
                        chars.append("\t")
                    elif nxt == "r":
                        chars.append("\r")
                    else:
                        chars.append(nxt)
                    i += 2
                elif ch == '"':
                    i += 1
                    closed = True
                    break
                else:
                    chars.append(ch)
                    i += 1
            if not closed:
                return None, "ERR_INVALID_KV"
            if i < n and not s[i].isspace():
                return None, "ERR_INVALID_KV"
            value = "".join(chars)
        else:
            val_start = i
            while i < n and not s[i].isspace():
                i += 1
            value = s[val_start:i]

        result[key] = value

    if not result:
        return None, "ERR_INVALID_KV"
    return result, None


def _parse_json_object(text: str) -> tuple[dict | None, str | None]:
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return None, "ERR_INVALID_JSON"
    if not isinstance(obj, dict):
        return None, "ERR_INVALID_JSON"
    return obj, None


def _trailing_magic_prefix_len(buf: bytearray) -> int:
    """返回 buf 末尾匹配 MAGIC_SFB1 真前缀的最大长度（0..3）。"""
    max_check = min(len(buf), len(MAGIC_SFB1) - 1)
    for k in range(max_check, 0, -1):
        if bytes(buf[-k:]) == MAGIC_SFB1[:k]:
            return k
    return 0


def iter_binary_frames_stream(
    fh: BinaryIO,
    *,
    chunk_size: int = 65536,
    stats: dict | None = None,
    start_offset: int = 0,
    include_cursor: bool = False,
) -> Iterator[dict]:
    """从已打开的二进制流解析 SFB1 帧（支持指定 start_offset 续读）。"""
    st = _init_binary_stats(stats)
    buf = bytearray()
    base_offset = max(0, int(start_offset))
    read_size = max(1, int(chunk_size))
    eof = False

    if base_offset > 0 and fh.seekable():
        fh.seek(base_offset)

    while True:
        # 尽量从流中补充字节直到缓冲区足以判断下一帧
        while not eof and len(buf) < MIN_FRAME_SIZE:
            chunk = fh.read(read_size)
            if not chunk:
                eof = True
                break
            buf.extend(chunk)

        if not buf:
            break

        idx = buf.find(MAGIC_SFB1)
        if idx == -1:
            if not eof:
                keep = _trailing_magic_prefix_len(buf)
                drop = len(buf) - keep
                if drop > 0:
                    del buf[:drop]
                    base_offset += drop
                # 继续读取
                chunk = fh.read(read_size)
                if not chunk:
                    eof = True
                else:
                    buf.extend(chunk)
                continue
            else:
                # EOF：检查末尾是否存在被截断的短魔数前缀（S / SF / SFB）
                # 1) 整个剩余缓冲均为魔数真前缀（如正常帧后紧跟 S / SF / SFB）
                # 2) 噪声末尾紧跟长度 >=2 的魔数前缀（SF / SFB），避免误伤普通英文噪声词尾字母 'S'
                keep = _trailing_magic_prefix_len(buf)
                if keep > 0 and (len(buf) < len(MAGIC_SFB1) and keep == len(buf) or keep >= 2):
                    st["corrupt_frames"] += 1
                break

        if idx > 0:
            del buf[:idx]
            base_offset += idx

        # 确保至少有固定帧头
        while not eof and len(buf) < HEADER_SIZE:
            chunk = fh.read(read_size)
            if not chunk:
                eof = True
                break
            buf.extend(chunk)

        if len(buf) < HEADER_SIZE:
            # 流末尾截断帧头
            st["corrupt_frames"] += 1
            next_idx = buf.find(MAGIC_SFB1, 1)
            if next_idx != -1:
                del buf[:next_idx]
                base_offset += next_idx
                continue
            break

        _magic, version, msg_type, flags, _reserved, seq, payload_len = HEADER_STRUCT.unpack_from(buf, 0)
        if version != PROTO_VERSION_1 or msg_type not in VALID_MSG_TYPES or payload_len > MAX_PAYLOAD_LEN:
            st["corrupt_frames"] += 1
            del buf[:1]
            base_offset += 1
            continue

        frame_len = HEADER_SIZE + payload_len + CRC_SIZE
        while not eof and len(buf) < frame_len:
            chunk = fh.read(read_size)
            if not chunk:
                eof = True
                break
            buf.extend(chunk)

        if len(buf) < frame_len:
            # 流末尾截断半帧
            st["corrupt_frames"] += 1
            next_idx = buf.find(MAGIC_SFB1, 4)
            if next_idx != -1:
                del buf[:next_idx]
                base_offset += next_idx
                continue
            break

        expected_crc = struct.unpack_from(">I", buf, HEADER_SIZE + payload_len)[0]
        actual_crc = zlib.crc32(memoryview(buf)[: HEADER_SIZE + payload_len]) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            st["corrupt_frames"] += 1
            del buf[:1]
            base_offset += 1
            continue

        frame_offset = base_offset
        payload_bytes = bytes(buf[HEADER_SIZE : HEADER_SIZE + payload_len])
        del buf[:frame_len]
        base_offset += frame_len

        # 若置位 gzip 标志，先执行受限安全解压
        decompressed: bytes | None = payload_bytes
        decompress_err: str | None = None
        if flags & FLAG_GZIP:
            decompressed, err_kind = _safe_gzip_decompress(payload_bytes, MAX_DECOMPRESSED_LEN)
            if err_kind == "bomb":
                # 契约 §1.1：单帧解压超限计入 corrupt_frames，不产出业务记录
                st["corrupt_frames"] += 1
                continue
            if err_kind is not None:
                decompress_err = "ERR_BAD_PAYLOAD"

        if msg_type == MSG_TYPE_CONTROL:
            st["total_frames"] += 1
            st["control_frames"] += 1
            continue

        st["total_frames"] += 1
        st["data_frames"] += 1

        if decompress_err is not None or decompressed is None:
            raw_text = _truncate(payload_bytes.decode("utf-8", errors="replace"))
            item: dict = {
                "raw_record": None,
                "raw_payload": raw_text,
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": "ERR_BAD_PAYLOAD",
            }
            if include_cursor:
                item["next_offset"] = base_offset
            yield item
            continue

        try:
            text = decompressed.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raw_text = _truncate(decompressed.decode("utf-8", errors="replace"))
            item = {
                "raw_record": None,
                "raw_payload": raw_text,
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": "ERR_BAD_PAYLOAD",
            }
            if include_cursor:
                item["next_offset"] = base_offset
            yield item
            continue

        if msg_type == MSG_TYPE_JSON:
            parsed, parse_error = _parse_json_object(text)
        else:
            parsed, parse_error = parse_kv_line(text)

        item = {
            "raw_record": parsed,
            "raw_payload": _truncate(text),
            "source_offset": frame_offset,
            "seq": seq,
            "msg_type": msg_type,
            "parse_error": parse_error,
        }
        if include_cursor:
            item["next_offset"] = base_offset
        yield item


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析二进制帧（CONTRACT.md §1.3）。"""
    if isinstance(source, (str, Path)):
        with Path(source).open("rb") as fh:
            yield from iter_binary_frames_stream(fh, chunk_size=chunk_size, stats=stats)
    else:
        yield from iter_binary_frames_stream(source, chunk_size=chunk_size, stats=stats)


def iter_text_records_stream(
    fh: BinaryIO,
    *,
    stats: dict | None = None,
    start_byte_offset: int = 0,
    start_line_no: int = 0,
    include_cursor: bool = False,
) -> Iterator[dict]:
    """逐行流式解析混合编码文本日志（支持从字节偏移与行号续读）。"""
    st = _init_text_stats(stats)
    byte_offset = max(0, int(start_byte_offset))
    line_no = max(0, int(start_line_no))

    if byte_offset > 0 and fh.seekable():
        fh.seek(byte_offset)

    while True:
        raw_line = fh.readline()
        if not raw_line:
            break
        byte_offset += len(raw_line)
        line_no += 1
        st["total_lines"] += 1

        content_bytes = raw_line.rstrip(b"\r\n")

        # 逐行编码解码顺序：UTF-8 -> GB18030 -> UTF-8 replace
        try:
            text = content_bytes.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            try:
                text = content_bytes.decode("gb18030", errors="strict")
                st["encoding_fallbacks"] += 1
            except UnicodeDecodeError:
                text = content_bytes.decode("utf-8", errors="replace")
                st["encoding_fallbacks"] += 1

        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            st["blank_or_comment_lines"] += 1
            continue

        if stripped.startswith("{"):
            parsed, parse_error = _parse_json_object(stripped)
        else:
            parsed, parse_error = parse_kv_line(stripped)

        if parse_error is not None:
            st["parse_errors"] += 1

        item: dict = {
            "raw_record": parsed,
            "raw_payload": _truncate(text),
            "source_offset": line_no,
            "parse_error": parse_error,
        }
        if include_cursor:
            item["next_byte_offset"] = byte_offset
            item["next_line_no"] = line_no
        yield item


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合文本日志（CONTRACT.md §1.3）。"""
    if isinstance(source, (str, Path)):
        with Path(source).open("rb") as fh:
            yield from iter_text_records_stream(fh, stats=stats)
    else:
        yield from iter_text_records_stream(source, stats=stats)


def classify_source_file(path: Path) -> str | None:
    """判断输入文件类型：'binary'、'text' 或 None（忽略非目标文件）。"""
    name_lower = path.name.lower()
    if ".sfb" in name_lower:
        return "binary"
    if any(name_lower.endswith(suf) for suf in TEXT_SUFFIXES):
        return "text"
    return None


def expand_sources(sources: list[str | Path]) -> list[tuple[Path, str, str]]:
    """按路径字典序确定性展开文件与目录。

    返回 [(resolved_path, source_file_label, file_type), ...]。
    """
    seen: set[str] = set()
    entries: list[tuple[str, Path, str, str]] = []

    for raw in sources:
        p = Path(raw)
        if p.is_dir():
            root_resolved = p.resolve()
            found: list[Path] = []
            for dirpath, dirnames, filenames in os.walk(root_resolved):
                dirnames.sort()
                for fn in sorted(filenames):
                    fp = Path(dirpath) / fn
                    ftype = classify_source_file(fp)
                    if ftype is not None:
                        found.append(fp)
            found.sort(key=lambda x: x.relative_to(root_resolved).as_posix())
            for fp in found:
                fp_res = fp.resolve()
                key = str(fp_res)
                if key in seen:
                    continue
                seen.add(key)
                rel_label = fp_res.relative_to(root_resolved).as_posix()
                ftype = classify_source_file(fp_res)
                if ftype is not None:
                    entries.append((key, fp_res, rel_label, ftype))
        elif p.is_file():
            fp_res = p.resolve()
            ftype = classify_source_file(fp_res)
            if ftype is None:
                continue
            key = str(fp_res)
            if key in seen:
                continue
            seen.add(key)
            entries.append((key, fp_res, fp_res.name, ftype))

    entries.sort(key=lambda item: item[0])
    return [(fp, label, ftype) for _key, fp, label, ftype in entries]


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录，按路径字典序确定性产出记录并附加 source_file。"""
    expanded = expand_sources(sources)
    for fp, label, ftype in expanded:
        if ftype == "binary":
            for rec in iter_binary_frames(fp, stats=stats):
                rec["source_file"] = label
                yield rec
        else:
            for rec in iter_text_records(fp, stats=stats):
                rec["source_file"] = label
                yield rec
