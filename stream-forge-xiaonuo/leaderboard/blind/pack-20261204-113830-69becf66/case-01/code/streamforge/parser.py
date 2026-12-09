# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取。

* 二进制帧（SFB1）：增量缓冲 + 魔数重同步；缓冲区上界约 ``18 + 65536 + 4`` 字节加一个读块。
* 文本日志：按块切行，逐行 UTF-8 -> GB18030 -> replace 解码兜底；超长行被截断而不是撑爆内存。
* 内部生成器 ``_scan_*`` 额外给出“记录结束后的字节游标”，供流水线做精确断点续传；
  公开的 ``iter_*`` 接口严格遵守 CONTRACT 的输出字段。
"""
from __future__ import annotations

import json
import os
import re
import struct
import zlib
from pathlib import Path
from typing import Any, BinaryIO, Iterator

MAGIC = b"SFB1"
HEADER = struct.Struct(">4sBBHHII")
HEADER_LEN = HEADER.size  # 18
CRC_LEN = 4
MAX_PAYLOAD = 65536
MAX_INFLATED = 2_097_152
RAW_PAYLOAD_LIMIT = 1024
MAX_LINE_BYTES = 4 * 1024 * 1024
TEXT_SUFFIXES = (".log", ".txt", ".ndjson")


def _trunc(text: str) -> str:
    return text if len(text) <= RAW_PAYLOAD_LIMIT else text[:RAW_PAYLOAD_LIMIT]


def _bump(stats: dict | None, key: str, n: int = 1) -> None:
    if stats is not None:
        stats[key] = stats.get(key, 0) + n


# --------------------------------------------------------------------------
# KV 解析
# --------------------------------------------------------------------------
_KEY_RE = re.compile(r"[^\s=\"]+")
_WS_RE = re.compile(r"\s*")


def parse_kv(text: str) -> dict[str, Any] | None:
    """解析 ``k=v k2="a b"``；语法不合法返回 None。"""
    n = len(text)
    i = _WS_RE.match(text, 0).end()
    out: dict[str, Any] = {}
    if i >= n:
        return None
    while i < n:
        m = _KEY_RE.match(text, i)
        if not m:
            return None
        key = m.group(0)
        i = m.end()
        if i >= n or text[i] != "=":
            return None
        i += 1
        if i < n and text[i] == '"':
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n and text[i + 1] in ('"', "\\"):
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if c == '"':
                    closed = True
                    i += 1
                    break
                buf.append(c)
                i += 1
            if not closed:
                return None
            value = "".join(buf)
            if i < n and not text[i].isspace():
                return None
        else:
            j = i
            while j < n and not text[j].isspace():
                if text[j] == '"':
                    return None
                j += 1
            value = text[i:j]
            i = j
        out[key] = value
        i = _WS_RE.match(text, i).end()
    return out


# --------------------------------------------------------------------------
# 二进制帧
# --------------------------------------------------------------------------
class _Oversize(Exception):
    pass


def _inflate(payload: bytes) -> bytes:
    d = zlib.decompressobj(zlib.MAX_WBITS | 16)
    out = d.decompress(payload, MAX_INFLATED + 1)
    if len(out) > MAX_INFLATED:
        raise _Oversize()
    if not d.eof:
        raise zlib.error("truncated gzip stream")
    return out


def _decode_frame_payload(msg_type: int, flags: int, payload: bytes) -> tuple[dict | None, str, str | None]:
    """返回 (record, raw_payload_text, parse_error)；超限抛 _Oversize。"""
    data = payload
    if flags & 0x0001:
        try:
            data = _inflate(payload)
        except _Oversize:
            raise
        except (zlib.error, EOFError, OSError, ValueError):
            return None, _trunc(payload[:RAW_PAYLOAD_LIMIT * 4].decode("utf-8", errors="replace")), "ERR_BAD_PAYLOAD"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, _trunc(data[:RAW_PAYLOAD_LIMIT * 4].decode("utf-8", errors="replace")), "ERR_BAD_PAYLOAD"
    raw = _trunc(text)
    if msg_type == 1:
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            return None, raw, "ERR_INVALID_JSON"
        if not isinstance(obj, dict):
            return None, raw, "ERR_INVALID_JSON"
        return obj, raw, None
    obj = parse_kv(text)
    if obj is None:
        return None, raw, "ERR_INVALID_KV"
    return obj, raw, None


_MAGIC_RE = re.compile(rb"SFB[12]")
_TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_TENANT = 64
DEFAULT_TENANT = "default"


def _scan_binary(f: BinaryIO, chunk_size: int, stats: dict | None, start_offset: int = 0) -> Iterator[tuple[dict, int]]:
    """产出 (frame_dict, 帧结束的绝对字节偏移)。同时支持 SFB1 / SFB2 帧混合流。"""
    chunk_size = max(1, int(chunk_size))
    buf = bytearray()
    base = start_offset  # buf[0] 的绝对偏移
    pos = 0
    eof = False

    def fill() -> None:
        nonlocal eof
        chunk = f.read(chunk_size)
        if not chunk:
            eof = True
        else:
            buf.extend(chunk)

    while True:
        # 回收已消费区域，保证缓冲区有界
        if pos >= (1 << 18):
            del buf[:pos]
            base += pos
            pos = 0
        m = _MAGIC_RE.search(buf, pos)
        if m is None:
            if not eof:
                # 保留可能的魔数前缀尾巴
                pos = max(pos, len(buf) - (len(MAGIC) - 1))
                fill()
                continue
            tail = bytes(buf[pos:])
            for k in range(len(MAGIC) - 1, 0, -1):
                if tail.endswith(MAGIC[:k]):
                    _bump(stats, "corrupt_frames")  # 流尾魔数前缀残片
                    break
            return
        pos = m.start()
        if len(buf) - pos < HEADER_LEN:
            if not eof:
                fill()
                continue
            _bump(stats, "corrupt_frames")  # 截断半帧头
            pos += 1
            continue
        magic, version, msg_type, flags, res, seq, plen = HEADER.unpack_from(buf, pos)
        v2 = magic == b"SFB2"
        if version != (2 if v2 else 1) or msg_type not in (1, 2, 3) or plen > MAX_PAYLOAD or \
                (v2 and not (1 <= res <= MAX_TENANT)):
            _bump(stats, "corrupt_frames")
            pos += 1
            continue
        tlen = res if v2 else 0
        total = HEADER_LEN + tlen + plen + CRC_LEN
        if len(buf) - pos < total:
            if not eof:
                fill()
                continue
            _bump(stats, "corrupt_frames")  # 流尾截断半帧
            pos += 1
            continue
        body_end = pos + HEADER_LEN + tlen + plen
        crc_expect = struct.unpack_from(">I", buf, body_end)[0]
        if (zlib.crc32(memoryview(buf)[pos:body_end]) & 0xFFFFFFFF) != crc_expect:
            _bump(stats, "corrupt_frames")
            pos += 1
            continue
        tenant = DEFAULT_TENANT
        if v2:
            try:
                tenant = bytes(buf[pos + HEADER_LEN:pos + HEADER_LEN + tlen]).decode("utf-8")
            except UnicodeDecodeError:
                tenant = ""
            if not _TENANT_RE.match(tenant):
                _bump(stats, "corrupt_frames")
                pos += 1
                continue
        frame_start = base + pos
        frame_end = base + pos + total
        if msg_type == 3:
            _bump(stats, "total_frames")
            _bump(stats, "control_frames")
            pos += total
            continue
        payload = bytes(buf[pos + HEADER_LEN + tlen:body_end])
        try:
            record, raw, err = _decode_frame_payload(msg_type, flags, payload)
        except _Oversize:
            _bump(stats, "corrupt_frames")
            pos += 1
            continue
        _bump(stats, "total_frames")
        _bump(stats, "data_frames")
        pos += total
        yield {
            "raw_record": record,
            "raw_payload": raw,
            "source_offset": frame_start,
            "seq": seq,
            "msg_type": msg_type,
            "parse_error": err,
            "protocol_version": 2 if v2 else 1,
            "tenant_id": tenant,
            "flags": flags,
        }, frame_end


def _open(source: str | Path | BinaryIO):
    if isinstance(source, (str, Path, os.PathLike)):
        return open(source, "rb"), True
    return source, False


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    f, owned = _open(source)
    try:
        for rec, _end in _scan_binary(f, chunk_size, stats, 0):
            yield rec
    finally:
        if owned:
            f.close()


# --------------------------------------------------------------------------
# 文本日志
# --------------------------------------------------------------------------
def _decode_line(raw: bytes) -> tuple[str, bool]:
    try:
        return raw.decode("utf-8"), False
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gb18030"), True
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace"), True


def _iter_lines(f: BinaryIO, chunk_size: int = 65536) -> Iterator[tuple[bytes, int, bool]]:
    """产出 (行字节(不含换行), 行结束后的相对字节数, 是否被截断)。"""
    pending = bytearray()
    consumed = 0
    discarding = False  # 超长行：丢弃直到换行
    while True:
        chunk = f.read(chunk_size)
        if not chunk:
            break
        start = 0
        while True:
            nl = chunk.find(b"\n", start)
            if nl < 0:
                rest = len(chunk) - start
                consumed += rest
                if not discarding:
                    room = MAX_LINE_BYTES - len(pending)
                    if rest > room:
                        pending.extend(chunk[start:start + max(0, room)])
                        discarding = True
                    else:
                        pending.extend(chunk[start:])
                break
            consumed += nl - start + 1
            if discarding:
                yield bytes(pending), consumed, True
                discarding = False
                pending.clear()
            else:
                if pending:
                    pending.extend(chunk[start:nl])
                    line = bytes(pending)
                    pending.clear()
                else:
                    line = chunk[start:nl]
                yield line, consumed, False
            start = nl + 1
    if pending or discarding:
        yield bytes(pending), consumed, discarding


def _scan_text(f: BinaryIO, stats: dict | None, start_line: int = 1, chunk_size: int = 65536) -> Iterator[tuple[dict, int, int]]:
    """产出 (record, 本次起点之后已消费字节数, 下一行行号)。"""
    lineno = start_line - 1
    first = start_line == 1
    for raw, consumed, truncated in _iter_lines(f, chunk_size):
        lineno += 1
        _bump(stats, "total_lines")
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        text, fell = _decode_line(raw)
        if fell:
            _bump(stats, "encoding_fallbacks")
        if first:
            first = False
            if text.startswith("\ufeff"):
                text = text[1:]
        stripped = text.strip()
        if not stripped or stripped.startswith("#"):
            _bump(stats, "blank_or_comment_lines")
            continue
        err: str | None = None
        record: dict | None = None
        if truncated:
            err = "ERR_LINE_TOO_LONG"
        elif stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
                if isinstance(obj, dict):
                    record = obj
                else:
                    err = "ERR_INVALID_JSON"
            except (ValueError, RecursionError):
                err = "ERR_INVALID_JSON"
        else:
            record = parse_kv(stripped)
            if record is None:
                err = "ERR_INVALID_KV"
        if err:
            _bump(stats, "parse_errors")
        yield {
            "raw_record": record,
            "raw_payload": _trunc(stripped),
            "source_offset": lineno,
            "parse_error": err,
        }, consumed, lineno + 1


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    f, owned = _open(source)
    try:
        for rec, _c, _n in _scan_text(f, stats):
            yield rec
    finally:
        if owned:
            f.close()


# --------------------------------------------------------------------------
# 多源
# --------------------------------------------------------------------------
def file_kind(name: str) -> str | None:
    low = name.lower()
    if ".sfb" in low:
        return "binary"
    if low.endswith(TEXT_SUFFIXES):
        return "text"
    return None


def expand_sources(sources: list[str | Path]) -> list[tuple[str, str, str]]:
    """确定性展开为 [(绝对路径, kind, source_file)]。目录内递归、按相对路径字典序。"""
    out: list[tuple[str, str, str]] = []
    for src in sources:
        p = Path(src)
        if p.is_dir():
            items: list[tuple[str, str]] = []
            for root, dirs, files in os.walk(p):
                dirs.sort()
                for name in files:
                    full = Path(root) / name
                    rel = full.relative_to(p).as_posix()
                    items.append((rel, str(full)))
            items.sort(key=lambda t: t[0])
            for rel, full in items:
                kind = file_kind(Path(full).name)
                if kind:
                    out.append((full, kind, rel))
        elif p.is_file():
            kind = file_kind(p.name)
            if kind:
                out.append((str(p), kind, p.name))
    return out


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    for path, kind, name in expand_sources(sources):
        it = iter_binary_frames(path, stats=stats) if kind == "binary" else iter_text_records(path, stats=stats)
        for rec in it:
            rec["source_file"] = name
            yield rec
