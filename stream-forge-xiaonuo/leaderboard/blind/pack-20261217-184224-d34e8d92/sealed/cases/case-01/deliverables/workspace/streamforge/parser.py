from __future__ import annotations

import gzip
import io
import json
import os
import re
import struct
import zlib
from pathlib import Path
from typing import BinaryIO, Iterator

MAGIC_V1 = b"SFB1"
MAGIC_V2 = b"SFB2"
TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
HEADER_STRUCT = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER_STRUCT.size  # 18
CRC_SIZE = 4
MAX_PAYLOAD_LEN = 65536
MAX_DECOMPRESSED_LEN = 2_097_152
FLAG_GZIP = 0x0001

TEXT_EXTENSIONS = {".log", ".txt", ".ndjson"}


def _init_binary_stats(stats: dict | None) -> dict:
    if stats is None:
        return {
            "total_frames": 0,
            "control_frames": 0,
            "corrupt_frames": 0,
            "data_frames": 0,
        }
    for key in ("total_frames", "control_frames", "corrupt_frames", "data_frames"):
        stats.setdefault(key, 0)
    return stats


def _init_text_stats(stats: dict | None) -> dict:
    if stats is None:
        return {
            "total_lines": 0,
            "encoding_fallbacks": 0,
            "blank_or_comment_lines": 0,
            "parse_errors": 0,
        }
    for key in ("total_lines", "encoding_fallbacks", "blank_or_comment_lines", "parse_errors"):
        stats.setdefault(key, 0)
    return stats


def _safe_decompress_gzip(data: bytes) -> bytes:
    """Decompress gzip data with a strict decompressed size cap."""
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    chunks: list[bytes] = []
    total = 0
    pos = 0
    step = 16384
    while pos < len(data):
        part = dec.decompress(data[pos : pos + step], MAX_DECOMPRESSED_LEN - total + 1)
        total += len(part)
        if total > MAX_DECOMPRESSED_LEN:
            raise ValueError("decompressed payload exceeds limit")
        chunks.append(part)
        pos += step
    tail = dec.flush()
    total += len(tail)
    if total > MAX_DECOMPRESSED_LEN:
        raise ValueError("decompressed payload exceeds limit")
    chunks.append(tail)
    if not dec.eof:
        raise ValueError("incomplete gzip stream")
    return b"".join(chunks)


def parse_kv_line(text: str) -> dict | None:
    """Parse space-separated key=value pairs, supporting double-quoted values."""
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
        eq = s.find("=", i)
        if eq == -1 or eq == i:
            return None
        key = s[i:eq].strip()
        if not key or any(ch.isspace() for ch in key):
            return None
        i = eq + 1
        if i >= n:
            result[key] = ""
            break
        if s[i] == '"':
            i += 1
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
                if ch == '"':
                    closed = True
                    i += 1
                    break
                val_chars.append(ch)
                i += 1
            if not closed:
                return None
            if i < n and not s[i].isspace():
                return None
            result[key] = "".join(val_chars)
        else:
            start = i
            while i < n and not s[i].isspace():
                i += 1
            result[key] = s[start:i]
    return result if result else None


def _parse_payload_text(text: str, msg_type: int | None = None) -> tuple[dict | None, str | None]:
    stripped = text.strip()
    if msg_type == 1 or (msg_type is None and stripped.startswith("{")):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj, None
            return None, "ERR_INVALID_JSON"
        except Exception:
            return None, "ERR_INVALID_JSON"
    kv = parse_kv_line(stripped)
    if kv is None:
        return None, "ERR_INVALID_KV"
    return kv, None


def _open_binary_source(source: str | Path | BinaryIO) -> tuple[BinaryIO, bool]:
    if isinstance(source, (str, Path)):
        return open(source, "rb"), True
    return source, False


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    st = _init_binary_stats(stats)
    fh, should_close = _open_binary_source(source)
    buf = bytearray()
    buf_offset = 0  # file offset corresponding to buf[0]
    eof = False

    try:
        while True:
            # Find next MAGIC_V1 or MAGIC_V2 in buf
            idx1 = buf.find(MAGIC_V1)
            idx2 = buf.find(MAGIC_V2)
            if idx1 == -1 and idx2 == -1:
                idx = -1
            elif idx1 == -1:
                idx = idx2
            elif idx2 == -1:
                idx = idx1
            else:
                idx = min(idx1, idx2)

            if idx == -1:
                if eof:
                    break
                # Keep last 3 bytes in case MAGIC straddles chunk boundary
                keep = min(len(buf), 3)
                drop = len(buf) - keep
                if drop > 0:
                    del buf[:drop]
                    buf_offset += drop
                chunk = fh.read(chunk_size)
                if not chunk:
                    eof = True
                else:
                    buf.extend(chunk)
                continue

            if idx > 0:
                del buf[:idx]
                buf_offset += idx

            # Ensure we have at least HEADER_SIZE bytes
            while len(buf) < HEADER_SIZE and not eof:
                chunk = fh.read(chunk_size)
                if not chunk:
                    eof = True
                else:
                    buf.extend(chunk)

            if len(buf) < HEADER_SIZE:
                # Truncated header at EOF
                st["corrupt_frames"] += 1
                break

            magic, version, msg_type, flags, field_8_9, seq, payload_len = HEADER_STRUCT.unpack_from(buf, 0)
            if magic == MAGIC_V1:
                expected_ver = 1
                tenant_len = 0
            elif magic == MAGIC_V2:
                expected_ver = 2
                tenant_len = field_8_9
            else:
                st["corrupt_frames"] += 1
                del buf[:1]
                buf_offset += 1
                continue

            if (
                version != expected_ver
                or msg_type not in (1, 2, 3)
                or payload_len > MAX_PAYLOAD_LEN
                or (expected_ver == 2 and not (1 <= tenant_len <= 64))
            ):
                st["corrupt_frames"] += 1
                del buf[:1]
                buf_offset += 1
                continue

            total_len = HEADER_SIZE + tenant_len + payload_len + CRC_SIZE
            while len(buf) < total_len and not eof:
                chunk = fh.read(max(chunk_size, total_len - len(buf)))
                if not chunk:
                    eof = True
                else:
                    buf.extend(chunk)

            if len(buf) < total_len:
                # Truncated frame at EOF
                st["corrupt_frames"] += 1
                break

            frame_body = bytes(buf[: HEADER_SIZE + tenant_len + payload_len])
            expected_crc = struct.unpack_from(">I", buf, HEADER_SIZE + tenant_len + payload_len)[0]
            actual_crc = zlib.crc32(frame_body) & 0xFFFFFFFF
            if actual_crc != expected_crc:
                st["corrupt_frames"] += 1
                del buf[:1]
                buf_offset += 1
                continue

            tenant_id = "default"
            if expected_ver == 2:
                try:
                    tenant_id = frame_body[HEADER_SIZE : HEADER_SIZE + tenant_len].decode("utf-8")
                except UnicodeDecodeError:
                    st["corrupt_frames"] += 1
                    del buf[:1]
                    buf_offset += 1
                    continue
                if not TENANT_RE.match(tenant_id):
                    st["corrupt_frames"] += 1
                    del buf[:1]
                    buf_offset += 1
                    continue

            frame_offset = buf_offset
            raw_payload_bytes = frame_body[HEADER_SIZE + tenant_len :]
            del buf[:total_len]
            buf_offset += total_len

            if msg_type == 3:
                st["total_frames"] += 1
                st["control_frames"] += 1
                continue

            # Data frame (msg_type 1 or 2)
            payload_bytes = raw_payload_bytes
            if flags & FLAG_GZIP:
                try:
                    payload_bytes = _safe_decompress_gzip(raw_payload_bytes)
                except ValueError as exc:
                    if "limit" in str(exc):
                        st["corrupt_frames"] += 1
                        continue
                    st["total_frames"] += 1
                    st["data_frames"] += 1
                    yield {
                        "raw_record": None,
                        "raw_payload": raw_payload_bytes[:1024].hex()[:1024],
                        "source_offset": frame_offset,
                        "seq": seq,
                        "msg_type": msg_type,
                        "protocol_version": expected_ver,
                        "tenant_id": tenant_id,
                        "flags": flags,
                        "parse_error": "ERR_BAD_PAYLOAD",
                    }
                    continue
                except Exception:
                    st["total_frames"] += 1
                    st["data_frames"] += 1
                    yield {
                        "raw_record": None,
                        "raw_payload": raw_payload_bytes[:1024].hex()[:1024],
                        "source_offset": frame_offset,
                        "seq": seq,
                        "msg_type": msg_type,
                        "protocol_version": expected_ver,
                        "tenant_id": tenant_id,
                        "flags": flags,
                        "parse_error": "ERR_BAD_PAYLOAD",
                    }
                    continue

            st["total_frames"] += 1
            st["data_frames"] += 1
            try:
                text = payload_bytes.decode("utf-8")
            except UnicodeDecodeError:
                text = payload_bytes.decode("utf-8", errors="replace")
                yield {
                    "raw_record": None,
                    "raw_payload": text[:1024],
                    "source_offset": frame_offset,
                    "seq": seq,
                    "msg_type": msg_type,
                    "protocol_version": expected_ver,
                    "tenant_id": tenant_id,
                    "flags": flags,
                    "parse_error": "ERR_BAD_PAYLOAD",
                }
                continue

            raw_record, parse_error = _parse_payload_text(text, msg_type=msg_type)
            yield {
                "raw_record": raw_record,
                "raw_payload": text[:1024],
                "source_offset": frame_offset,
                "seq": seq,
                "msg_type": msg_type,
                "protocol_version": expected_ver,
                "tenant_id": tenant_id,
                "flags": flags,
                "parse_error": parse_error,
            }
    finally:
        if should_close:
            fh.close()


def _decode_line(raw_line: bytes, stats: dict) -> str:
    try:
        return raw_line.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        decoded = raw_line.decode("gb18030")
        stats["encoding_fallbacks"] += 1
        return decoded
    except UnicodeDecodeError:
        pass
    stats["encoding_fallbacks"] += 1
    return raw_line.decode("utf-8", errors="replace")


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    st = _init_text_stats(stats)
    fh, should_close = _open_binary_source(source)
    try:
        for line_no, raw_line in enumerate(fh, start=1):
            st["total_lines"] += 1
            raw_line = raw_line.rstrip(b"\r\n")
            text = _decode_line(raw_line, st)
            stripped = text.strip()
            if not stripped or stripped.startswith("#"):
                st["blank_or_comment_lines"] += 1
                continue
            raw_record, parse_error = _parse_payload_text(stripped, msg_type=None)
            if parse_error is not None:
                st["parse_errors"] += 1
            yield {
                "raw_record": raw_record,
                "raw_payload": stripped[:1024],
                "source_offset": line_no,
                "parse_error": parse_error,
            }
    finally:
        if should_close:
            fh.close()


def _expand_sources(sources: list[str | Path]) -> list[tuple[Path, str]]:
    files: list[tuple[Path, str]] = []
    for src in sources:
        p = Path(src)
        if p.is_dir():
            for root, dirs, filenames in os.walk(p):
                dirs.sort()
                for name in sorted(filenames):
                    fp = Path(root) / name
                    rel = fp.relative_to(p).as_posix()
                    files.append((fp, f"{p.name}/{rel}"))
        elif p.is_file():
            files.append((p, p.name))
    files.sort(key=lambda item: str(item[0]))
    return files


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    for fp, display_name in _expand_sources(sources):
        name_lower = fp.name.lower()
        if ".sfb" in name_lower:
            for item in iter_binary_frames(fp, stats=stats):
                item["source_file"] = display_name
                yield item
        elif fp.suffix.lower() in TEXT_EXTENSIONS:
            for item in iter_text_records(fp, stats=stats):
                item["source_file"] = display_name
                yield item
