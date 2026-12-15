# -*- coding: utf-8 -*-
"""Bounded-memory parsers for SFB frames and mixed-encoding text logs."""
from __future__ import annotations

import json
from pathlib import Path
import shlex
import struct
from typing import BinaryIO, Iterator
import zlib

_MAGICS = (b"SFB1", b"SFB2")
_MAGIC_PREFIX = b"SFB"  # Both versions share this prefix.
_TENANT_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
_HEADER = struct.Struct(">4sBBHHII")
_MAX_PAYLOAD = 65_536
_MAX_DECOMPRESSED = 2_097_152


def _add(stats: dict | None, key: str, amount: int = 1) -> None:
    if stats is not None:
        stats[key] = stats.get(key, 0) + amount


def _parse_payload(payload: bytes, msg_type: int) -> tuple[dict | None, str, str | None]:
    """Decode an uncompressed data payload without allowing one bad frame to escape."""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None, payload.decode("utf-8", errors="replace")[:1024], "ERR_BAD_PAYLOAD"
    raw_payload = text[:1024]
    if msg_type == 1:
        try:
            value = json.loads(text)
            if not isinstance(value, dict):
                raise ValueError("JSON payload is not an object")
            return value, raw_payload, None
        except (ValueError, TypeError, json.JSONDecodeError):
            return None, raw_payload, "ERR_INVALID_JSON"
    try:
        fields = shlex.split(text, posix=True)
        if not fields:
            raise ValueError("empty KV payload")
        result: dict[str, str] = {}
        for field in fields:
            key, separator, value = field.partition("=")
            if not separator or not key:
                raise ValueError("invalid KV pair")
            result[key] = value
        return result, raw_payload, None
    except (ValueError, TypeError):
        return None, raw_payload, "ERR_INVALID_KV"


def _gunzip_bounded(payload: bytes) -> tuple[bytes | None, str | None]:
    """Inflate at most limit+1 bytes; distinguish corruption from an oversized frame."""
    try:
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        result = inflater.decompress(payload, _MAX_DECOMPRESSED + 1)
        # Never use an unbounded flush(): a 64 KiB gzip bomb must not inflate in memory.
        while len(result) <= _MAX_DECOMPRESSED and not inflater.eof:
            if inflater.unconsumed_tail:
                return None, "ERR_PAYLOAD_TOO_LARGE"
            remaining = _MAX_DECOMPRESSED + 1 - len(result)
            more = inflater.decompress(b"", remaining)
            if not more:
                break
            result += more
        if len(result) > _MAX_DECOMPRESSED or inflater.unconsumed_tail:
            return None, "ERR_PAYLOAD_TOO_LARGE"
        if not inflater.eof:
            return None, "ERR_BAD_PAYLOAD"
        return result, None
    except zlib.error:
        return None, "ERR_BAD_PAYLOAD"


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """Yield data frames from an SFB stream, resynchronising after every bad frame.

    Only a partial frame (at most 64 KiB plus its header) and a read chunk are held.
    Structural/CRC failures consume just one byte before looking for the next magic,
    so a valid frame embedded immediately after arbitrary damage is still found.
    """
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer")
    should_close = isinstance(source, (str, Path))
    stream: BinaryIO = open(source, "rb") if should_close else source  # type: ignore[assignment]
    buffer = bytearray()
    base_offset = 0
    eof = False
    try:
        while True:
            if not eof and (not buffer or len(buffer) < _HEADER.size):
                chunk = stream.read(chunk_size)
                if chunk:
                    buffer.extend(chunk)
                else:
                    eof = True

            if not buffer:
                break

            positions = [position for magic in _MAGICS if (position := buffer.find(magic)) >= 0]
            magic_at = min(positions) if positions else -1
            if magic_at < 0:
                # Keep only a possible split magic prefix. Other bytes are noise.
                keep = 0
                for size in range(min(3, len(buffer)), 0, -1):
                    if _MAGIC_PREFIX.startswith(buffer[-size:]):
                        keep = size
                        break
                if not eof:
                    drop = len(buffer) - keep
                    if drop:
                        del buffer[:drop]
                        base_offset += drop
                    chunk = stream.read(chunk_size)
                    if chunk:
                        buffer.extend(chunk)
                    else:
                        eof = True
                    continue
                if keep:
                    # A trailing S/SF/SFB is a truncated frame, not ordinary noise.
                    _add(stats, "corrupt_frames")
                break

            if magic_at:
                del buffer[:magic_at]
                base_offset += magic_at

            if len(buffer) < _HEADER.size:
                if not eof:
                    chunk = stream.read(chunk_size)
                    if chunk:
                        buffer.extend(chunk)
                    else:
                        eof = True
                    continue
                _add(stats, "corrupt_frames")
                break

            try:
                magic, version, msg_type, flags, tenant_len, seq, payload_len = _HEADER.unpack_from(buffer)
            except struct.error:
                _add(stats, "corrupt_frames")
                break
            protocol_version = 1 if magic == b"SFB1" else 2
            tenant_id = "default"
            tenant_bytes = b""
            if ((protocol_version == 1 and version != 1) or
                    (protocol_version == 2 and version != 2) or
                    msg_type not in (1, 2, 3) or payload_len > _MAX_PAYLOAD or
                    (protocol_version == 2 and not 1 <= tenant_len <= 64)):
                _add(stats, "corrupt_frames")
                del buffer[0]
                base_offset += 1
                continue
            if protocol_version == 2:
                if len(buffer) < _HEADER.size + tenant_len:
                    if not eof:
                        chunk = stream.read(chunk_size)
                        if chunk:
                            buffer.extend(chunk)
                        else:
                            eof = True
                        continue
                    _add(stats, "corrupt_frames")
                    break
                tenant_bytes = bytes(buffer[_HEADER.size:_HEADER.size + tenant_len])
                try:
                    tenant_id = tenant_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    tenant_id = ""
                if not tenant_id or any(char not in _TENANT_CHARS for char in tenant_id):
                    _add(stats, "corrupt_frames")
                    del buffer[0]
                    base_offset += 1
                    continue

            frame_size = _HEADER.size + len(tenant_bytes) + payload_len + 4
            if len(buffer) < frame_size:
                if not eof:
                    chunk = stream.read(chunk_size)
                    if chunk:
                        buffer.extend(chunk)
                    else:
                        eof = True
                    continue
                _add(stats, "corrupt_frames")
                break

            payload_at = _HEADER.size + len(tenant_bytes)
            expected_crc = struct.unpack_from(">I", buffer, payload_at + payload_len)[0]
            actual_crc = zlib.crc32(buffer[:payload_at + payload_len]) & 0xFFFFFFFF
            if actual_crc != expected_crc:
                _add(stats, "corrupt_frames")
                del buffer[0]
                base_offset += 1
                continue

            frame_offset = base_offset
            payload = bytes(buffer[payload_at:payload_at + payload_len])
            del buffer[:frame_size]
            base_offset += frame_size
            _add(stats, "total_frames")
            if msg_type == 3:
                _add(stats, "control_frames")
                continue
            _add(stats, "data_frames")

            parse_error = None
            if flags & 0x0001:
                payload, parse_error = _gunzip_bounded(payload)
                if parse_error == "ERR_PAYLOAD_TOO_LARGE":
                    # Oversized inflation is a structural protocol violation.
                    # It was counted as a valid frame above, so correct that accounting.
                    _add(stats, "total_frames", -1)
                    _add(stats, "data_frames", -1)
                    _add(stats, "corrupt_frames")
                    continue
            if parse_error:
                raw_record, raw_payload = None, payload.decode("utf-8", errors="replace")[:1024] if payload else ""
            else:
                raw_record, raw_payload, parse_error = _parse_payload(payload or b"", msg_type)
            yield {
                "raw_record": raw_record,
                "raw_payload": raw_payload,
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "protocol_version": protocol_version,
                "tenant_id": tenant_id,
                "flags": flags,
                "parse_error": parse_error,
            }
    finally:
        if should_close:
            stream.close()


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """Parse text one binary line at a time with UTF-8/GB18030/replacement fallback."""
    should_close = isinstance(source, (str, Path))
    stream: BinaryIO = open(source, "rb") if should_close else source  # type: ignore[assignment]
    try:
        for line_number, line in enumerate(stream, 1):
            _add(stats, "total_lines")
            line = line.rstrip(b"\r\n")
            try:
                text = line.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    text = line.decode("gb18030")
                except UnicodeDecodeError:
                    text = line.decode("utf-8", errors="replace")
                _add(stats, "encoding_fallbacks")
            stripped = text.strip()
            if not stripped or stripped.startswith("#"):
                _add(stats, "blank_or_comment_lines")
                continue
            raw_record = None
            parse_error = None
            if stripped.startswith("{"):
                try:
                    value = json.loads(stripped)
                    if not isinstance(value, dict):
                        raise ValueError("JSON line is not an object")
                    raw_record = value
                except (ValueError, TypeError, json.JSONDecodeError):
                    parse_error = "ERR_INVALID_JSON"
            else:
                try:
                    tokens = shlex.split(stripped, posix=True)
                    if not tokens:
                        raise ValueError("empty KV line")
                    raw_record = {}
                    for token in tokens:
                        key, separator, value = token.partition("=")
                        if not separator or not key:
                            raise ValueError("invalid KV pair")
                        raw_record[key] = value
                except (ValueError, TypeError):
                    raw_record = None
                    parse_error = "ERR_INVALID_KV"
            if parse_error:
                _add(stats, "parse_errors")
            yield {
                "raw_record": raw_record,
                "raw_payload": stripped[:1024],
                "source_offset": line_number,
                "parse_error": parse_error,
            }
    finally:
        if should_close:
            stream.close()


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """Expand files/directories deterministically and dispatch by filename suffix."""
    expanded: list[tuple[Path, str]] = []
    for item in sorted((Path(p) for p in sources), key=lambda p: str(p)):
        if item.is_dir():
            for path in sorted((p for p in item.rglob("*") if p.is_file()), key=lambda p: str(p)):
                expanded.append((path, path.relative_to(item).as_posix()))
        elif item.is_file():
            expanded.append((item, item.name))
    for path, display_name in expanded:
        lower = path.name.lower()
        if ".sfb" in lower:
            iterator = iter_binary_frames(path, stats=stats)
        elif lower.endswith((".log", ".txt", ".ndjson")):
            iterator = iter_text_records(path, stats=stats)
        else:
            continue
        for record in iterator:
            record["source_file"] = display_name
            yield record
