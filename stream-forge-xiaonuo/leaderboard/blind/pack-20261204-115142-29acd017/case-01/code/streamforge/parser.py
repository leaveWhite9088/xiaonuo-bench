# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取（streamforge.parser）。

Stage 2 在线演进：
- 完整兼容 Stage 1 二进制帧 SFB1（version=1，默认归属 default 租户）
- 新增支持协议 v2 二进制帧 SFB2（version=2，帧扩展头携带 tenant_len + UTF-8 tenant_id 及高优先级标志位）
- 支持同一文件/流内 SFB1 与 SFB2 混合交替解析、边界损坏重同步、单帧 2 MiB 解压防炸弹上限与流尾短魔数前缀检测
- 混合字符编码文本日志（UTF-8/GB18030/replace 兜底）与多源目录确定性流式遍历
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import struct
from typing import Any, BinaryIO, Iterator
import zlib

MAGIC_SFB1 = b"SFB1"
MAGIC_SFB2 = b"SFB2"
HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER_STRUCT.size  # 18 bytes
CRC_STRUCT = struct.Struct(">I")
CRC_SIZE = CRC_STRUCT.size  # 4 bytes

FLAG_GZIP = 0x0001
FLAG_HIGH_PRIORITY = 0x0002
MAX_PAYLOAD_LEN = 65536
MAX_TENANT_LEN = 64
MAX_DECOMPRESSED_BYTES = 2 * 1024 * 1024  # 2,097,152 bytes
RAW_PAYLOAD_LIMIT = 1024

TENANT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
TEXT_EXTENSIONS = {".log", ".txt", ".ndjson"}


class DecompressLimitError(Exception):
    """单帧 gzip 解压结果超过协议 2 MiB 上限时抛出。"""


class BadCompressedPayloadError(Exception):
    """合法帧内 gzip 压缩流损坏或截断时抛出。"""


def is_valid_tenant_id(tenant_id: Any) -> bool:
    return isinstance(tenant_id, str) and bool(TENANT_ID_RE.match(tenant_id))


def _decompress_gzip_bounded(payload: bytes, limit: int = MAX_DECOMPRESSED_BYTES) -> bytes:
    """以严格内存上限流式解压 gzip 负载，支持多成员 gzip 并防御压缩炸弹。"""
    if not payload:
        raise BadCompressedPayloadError("empty gzip payload")

    out = bytearray()
    remaining_data = payload

    while remaining_data:
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            budget = (limit + 1) - len(out)
            if budget <= 0:
                raise DecompressLimitError("decompressed payload exceeds protocol limit")
            piece = decomp.decompress(remaining_data, budget)
            out.extend(piece)
            if len(out) > limit or decomp.unconsumed_tail:
                raise DecompressLimitError("decompressed payload exceeds protocol limit")

            rem_budget = (limit + 1) - len(out)
            tail = decomp.flush(rem_budget)
            out.extend(tail)
            if len(out) > limit:
                raise DecompressLimitError("decompressed payload exceeds protocol limit")
        except zlib.error as exc:
            raise BadCompressedPayloadError(f"gzip decode error: {exc}") from exc

        if not decomp.eof:
            raise BadCompressedPayloadError("truncated gzip stream")

        remaining_data = decomp.unused_data

    return bytes(out)


def parse_kv_line(text: str) -> dict[str, Any] | None:
    """解析空格分隔的 key=value 文本行，支持双引号包裹含空格与转义字符的值。"""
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
        i += 1  # consume '='

        if i < n and s[i] == '"':
            i += 1  # consume opening '"'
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
                    if nxt == "n":
                        val_chars.append("\n")
                        i += 2
                        continue
                    if nxt == "t":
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
            if i < n and s[i] not in (" ", "\t"):
                return None
            value = "".join(val_chars)
        else:
            val_start = i
            while i < n and s[i] not in (" ", "\t"):
                i += 1
            value = s[val_start:i]

        result[key] = value

    return result if result else None


def _parse_payload_bytes(payload_bytes: bytes, msg_type: int) -> tuple[dict[str, Any] | None, str, str | None]:
    """解析已解压的帧负载字节，返回 (raw_record, raw_payload_preview, parse_error)。"""
    try:
        text = payload_bytes.decode("utf-8")
    except UnicodeDecodeError:
        preview = payload_bytes.decode("utf-8", errors="replace")[:RAW_PAYLOAD_LIMIT]
        return None, preview, "ERR_BAD_PAYLOAD"

    preview = text[:RAW_PAYLOAD_LIMIT]
    if msg_type == 1:
        try:
            obj = json.loads(text)
        except Exception:
            return None, preview, "ERR_INVALID_JSON"
        if not isinstance(obj, dict):
            return None, preview, "ERR_INVALID_JSON"
        return obj, preview, None

    if msg_type == 2:
        obj = parse_kv_line(text)
        if obj is None:
            return None, preview, "ERR_INVALID_KV"
        return obj, preview, None

    return None, preview, "ERR_BAD_PAYLOAD"


def _find_next_magic(buf: bytes | bytearray) -> int:
    """在缓冲区中定位最早出现的 SFB1 或 SFB2 魔数偏移，不存在返回 -1。"""
    i1 = buf.find(MAGIC_SFB1)
    i2 = buf.find(MAGIC_SFB2)
    if i1 == -1:
        return i2
    if i2 == -1:
        return i1
    return i1 if i1 < i2 else i2


def _trailing_magic_prefix_len(buf: bytes | bytearray) -> int:
    """返回 buf 尾部与 SFB1/SFB2 共享真前缀（b'S' / b'SF' / b'SFB'）匹配的最大长度。"""
    prefix = b"SFB"
    max_k = min(len(buf), len(prefix))
    for k in range(max_k, 0, -1):
        if buf[-k:] == prefix[:k]:
            return k
    return 0


def _iter_binary_frames_core(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
    start_offset: int = 0,
    include_meta: bool = False,
) -> Iterator[dict]:
    """核心二进制帧流式解析器（同时支持 SFB1 与 SFB2），支持断点续读偏移与精确统计增量。"""
    if stats is not None:
        stats.setdefault("total_frames", 0)
        stats.setdefault("control_frames", 0)
        stats.setdefault("corrupt_frames", 0)
        stats.setdefault("data_frames", 0)

    read_size = max(4096, int(chunk_size))
    owned = False
    fp: BinaryIO
    if isinstance(source, (str, Path)):
        fp = open(source, "rb")
        owned = True
    else:
        fp = source

    try:
        if start_offset > 0:
            fp.seek(start_offset)

        buf = bytearray()
        buf_offset = start_offset
        eof = False
        in_corrupt_tail = False

        pending_total_frames = 0
        pending_control_frames = 0
        pending_corrupt_frames = 0

        def _ensure_bytes(min_bytes: int) -> None:
            nonlocal eof
            while not eof and len(buf) < min_bytes:
                chunk = fp.read(read_size)
                if not chunk:
                    eof = True
                    break
                buf.extend(chunk)

        while True:
            _ensure_bytes(HEADER_SIZE)

            idx = _find_next_magic(buf)
            if idx == -1:
                if not eof:
                    keep = _trailing_magic_prefix_len(buf)
                    drop = len(buf) - keep
                    if drop > 0:
                        del buf[:drop]
                        buf_offset += drop
                        in_corrupt_tail = False
                    continue

                # EOF 且缓冲区中不存在完整 SFB1/SFB2 魔数
                # 检查流尾是否存在截断的短魔数前缀（b"S" / b"SF" / b"SFB"）
                if buf and not in_corrupt_tail:
                    keep = _trailing_magic_prefix_len(buf)
                    if keep > 0:
                        if stats is not None:
                            stats["corrupt_frames"] += 1
                        pending_corrupt_frames += 1
                end_off = buf_offset + len(buf)
                buf.clear()
                if include_meta and (pending_total_frames or pending_control_frames or pending_corrupt_frames):
                    yield {
                        "_meta_only": True,
                        "_end_offset": end_off,
                        "_delta_total_frames": pending_total_frames,
                        "_delta_control_frames": pending_control_frames,
                        "_delta_corrupt_frames": pending_corrupt_frames,
                    }
                break

            if idx > 0:
                del buf[:idx]
                buf_offset += idx

            _ensure_bytes(HEADER_SIZE)
            if len(buf) < HEADER_SIZE:
                if stats is not None:
                    stats["corrupt_frames"] += 1
                pending_corrupt_frames += 1
                in_corrupt_tail = True
                del buf[:1]
                buf_offset += 1
                continue

            magic, version, msg_type, flags, ext_field, seq, payload_len = HEADER_STRUCT.unpack_from(buf, 0)

            if magic == MAGIC_SFB1:
                if version != 1 or msg_type not in (1, 2, 3) or payload_len > MAX_PAYLOAD_LEN:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pending_corrupt_frames += 1
                    in_corrupt_tail = True
                    del buf[:1]
                    buf_offset += 1
                    continue
                tenant_len = 0
                proto_ver = 1
            else:
                # MAGIC_SFB2
                tenant_len = ext_field
                if (
                    version != 2
                    or msg_type not in (1, 2, 3)
                    or not (1 <= tenant_len <= MAX_TENANT_LEN)
                    or payload_len > MAX_PAYLOAD_LEN
                ):
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pending_corrupt_frames += 1
                    in_corrupt_tail = True
                    del buf[:1]
                    buf_offset += 1
                    continue
                proto_ver = 2

            body_end = HEADER_SIZE + tenant_len + payload_len
            frame_total_len = body_end + CRC_SIZE
            _ensure_bytes(frame_total_len)
            if len(buf) < frame_total_len:
                if stats is not None:
                    stats["corrupt_frames"] += 1
                pending_corrupt_frames += 1
                in_corrupt_tail = True
                del buf[:1]
                buf_offset += 1
                continue

            expected_crc = CRC_STRUCT.unpack_from(buf, body_end)[0]
            with memoryview(buf) as mv:
                actual_crc = zlib.crc32(mv[:body_end]) & 0xFFFFFFFF
            if actual_crc != expected_crc:
                if stats is not None:
                    stats["corrupt_frames"] += 1
                pending_corrupt_frames += 1
                in_corrupt_tail = True
                del buf[:1]
                buf_offset += 1
                continue

            # 校验 SFB2 扩展租户字段
            if proto_ver == 2:
                tenant_bytes = bytes(buf[HEADER_SIZE : HEADER_SIZE + tenant_len])
                try:
                    tenant_id = tenant_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pending_corrupt_frames += 1
                    in_corrupt_tail = True
                    del buf[:1]
                    buf_offset += 1
                    continue
                if not TENANT_ID_RE.match(tenant_id):
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pending_corrupt_frames += 1
                    in_corrupt_tail = True
                    del buf[:1]
                    buf_offset += 1
                    continue
            else:
                tenant_id = "default"

            # 帧头、租户字段与 CRC32 均校验通过
            frame_offset = buf_offset
            raw_body = bytes(buf[HEADER_SIZE + tenant_len : body_end])
            del buf[:frame_total_len]
            buf_offset += frame_total_len
            in_corrupt_tail = False

            # 处理可选 gzip 解压（带 2 MiB 硬上限）
            decompress_failed = False
            if flags & FLAG_GZIP:
                try:
                    payload_bytes = _decompress_gzip_bounded(raw_body, MAX_DECOMPRESSED_BYTES)
                except DecompressLimitError:
                    if stats is not None:
                        stats["corrupt_frames"] += 1
                    pending_corrupt_frames += 1
                    continue
                except BadCompressedPayloadError:
                    payload_bytes = b""
                    decompress_failed = True
            else:
                payload_bytes = raw_body

            if msg_type == 3:
                if stats is not None:
                    stats["total_frames"] += 1
                    stats["control_frames"] += 1
                pending_total_frames += 1
                pending_control_frames += 1
                continue

            if stats is not None:
                stats["total_frames"] += 1
                stats["data_frames"] += 1
            pending_total_frames += 1

            if decompress_failed:
                raw_record = None
                raw_payload = raw_body.hex()[:RAW_PAYLOAD_LIMIT]
                parse_error: str | None = "ERR_BAD_PAYLOAD"
            else:
                raw_record, raw_payload, parse_error = _parse_payload_bytes(payload_bytes, msg_type)

            item: dict[str, Any] = {
                "raw_record": raw_record,
                "raw_payload": raw_payload,
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": parse_error,
                "protocol_version": proto_ver,
                "tenant_id": tenant_id,
                "flags": flags,
            }
            if include_meta:
                item["_end_offset"] = buf_offset
                item["_delta_total_frames"] = pending_total_frames
                item["_delta_control_frames"] = pending_control_frames
                item["_delta_corrupt_frames"] = pending_corrupt_frames
            pending_total_frames = 0
            pending_control_frames = 0
            pending_corrupt_frames = 0
            yield item
    finally:
        if owned:
            fp.close()


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析二进制帧（同时支持 SFB1 与 SFB2）。每次 yield 一条业务帧（跳过 msg_type==3 控制帧）。"""
    yield from _iter_binary_frames_core(
        source=source,
        chunk_size=chunk_size,
        stats=stats,
        start_offset=0,
        include_meta=False,
    )


def _iter_text_records_core(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
    start_line: int = 0,
    include_meta: bool = False,
) -> Iterator[dict]:
    """核心混合编码文本日志流式解析器，支持从指定已处理行号后增量续读。"""
    if stats is not None:
        stats.setdefault("total_lines", 0)
        stats.setdefault("encoding_fallbacks", 0)
        stats.setdefault("blank_or_comment_lines", 0)
        stats.setdefault("parse_errors", 0)

    owned = False
    fp: BinaryIO
    if isinstance(source, (str, Path)):
        fp = open(source, "rb")
        owned = True
    else:
        fp = source

    try:
        line_no = 0
        pending_encoding_fallbacks = 0

        for raw_line in fp:
            line_no += 1
            if line_no <= start_line:
                continue

            if stats is not None:
                stats["total_lines"] += 1

            raw_bytes = raw_line.rstrip(b"\r\n")
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    text = raw_bytes.decode("gb18030")
                    if stats is not None:
                        stats["encoding_fallbacks"] += 1
                    pending_encoding_fallbacks += 1
                except UnicodeDecodeError:
                    text = raw_bytes.decode("utf-8", errors="replace")
                    if stats is not None:
                        stats["encoding_fallbacks"] += 1
                    pending_encoding_fallbacks += 1

            if line_no == 1 and text.startswith("\ufeff"):
                text = text[1:]

            stripped = text.strip()
            if not stripped or stripped.startswith("#"):
                if stats is not None:
                    stats["blank_or_comment_lines"] += 1
                continue

            preview = stripped[:RAW_PAYLOAD_LIMIT]
            raw_record: dict[str, Any] | None
            parse_error: str | None

            if stripped.startswith("{"):
                try:
                    obj = json.loads(stripped)
                except Exception:
                    raw_record = None
                    parse_error = "ERR_INVALID_JSON"
                    if stats is not None:
                        stats["parse_errors"] += 1
                else:
                    if isinstance(obj, dict):
                        raw_record = obj
                        parse_error = None
                    else:
                        raw_record = None
                        parse_error = "ERR_INVALID_JSON"
                        if stats is not None:
                            stats["parse_errors"] += 1
            else:
                obj = parse_kv_line(stripped)
                if obj is not None:
                    raw_record = obj
                    parse_error = None
                else:
                    raw_record = None
                    parse_error = "ERR_INVALID_KV"
                    if stats is not None:
                        stats["parse_errors"] += 1

            item: dict[str, Any] = {
                "raw_record": raw_record,
                "raw_payload": preview,
                "source_offset": line_no,
                "parse_error": parse_error,
            }
            if include_meta:
                item["_end_offset"] = line_no
                item["_delta_encoding_fallbacks"] = pending_encoding_fallbacks
            pending_encoding_fallbacks = 0
            yield item

        if include_meta and pending_encoding_fallbacks > 0:
            yield {
                "_meta_only": True,
                "_end_offset": line_no,
                "_delta_encoding_fallbacks": pending_encoding_fallbacks,
            }
    finally:
        if owned:
            fp.close()


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合编码文本日志。"""
    yield from _iter_text_records_core(
        source=source,
        stats=stats,
        start_line=0,
        include_meta=False,
    )


def classify_source_file(path: Path) -> str | None:
    """根据文件名判断输入类型：'binary' | 'text' | None。"""
    name_lower = path.name.lower()
    if ".sfb" in name_lower:
        return "binary"
    if path.suffix.lower() in TEXT_EXTENSIONS:
        return "text"
    return None


def expand_sources(sources: list[str | Path]) -> list[tuple[Path, str, str]]:
    """确定性展开文件与目录列表，返回排序后的 (resolved_path, source_file_label, file_type)。"""
    entries: list[tuple[Path, str, str]] = []
    seen_paths: set[Path] = set()

    for src in sources:
        p = Path(src).resolve()
        if p.is_file():
            ftype = classify_source_file(p)
            if ftype is not None and p not in seen_paths:
                seen_paths.add(p)
                entries.append((p, p.name, ftype))
        elif p.is_dir():
            sub_files = sorted(
                (f for f in p.rglob("*") if f.is_file()),
                key=lambda x: x.relative_to(p).as_posix(),
            )
            for f in sub_files:
                rf = f.resolve()
                ftype = classify_source_file(rf)
                if ftype is not None and rf not in seen_paths:
                    seen_paths.add(rf)
                    rel = f.relative_to(p).as_posix()
                    entries.append((rf, rel, ftype))

    entries.sort(key=lambda item: item[0].as_posix())

    label_counts: dict[str, int] = {}
    for _, label, _ in entries:
        label_counts[label] = label_counts.get(label, 0) + 1

    deduped_entries: list[tuple[Path, str, str]] = []
    for path, label, ftype in entries:
        if label_counts[label] > 1:
            unique_label = f"{path.parent.name}/{label}"
            deduped_entries.append((path, unique_label, ftype))
        else:
            deduped_entries.append((path, label, ftype))

    return deduped_entries


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录（按路径字典序确定性展开），流式产出带 source_file 的记录。"""
    for path, source_file, ftype in expand_sources(sources):
        if ftype == "binary":
            for rec in iter_binary_frames(path, stats=stats):
                rec["source_file"] = source_file
                yield rec
        else:
            for rec in iter_text_records(path, stats=stats):
                rec["source_file"] = source_file
                yield rec
