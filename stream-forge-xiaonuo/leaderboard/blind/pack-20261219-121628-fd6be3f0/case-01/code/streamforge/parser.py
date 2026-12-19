# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取。

- 二进制帧（SFB1）：增量缓冲 + 魔数扫描重同步，任意读取边界下结果一致，缓冲上限约 chunk_size + 64KiB。
- 混合文本日志：逐行读取，逐行 utf-8 -> gb18030 -> replace 兜底解码。
- 内部以 `_scan_*` 生成器额外产出“下一续跑位点”，供流水线做断点续传；对外三个公开函数保持契约形状。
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
MAGIC2 = b"SFB2"
_MAGIC_RE = re.compile(rb"SFB[12]")
_TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
HEADER = struct.Struct(">4sBBHHII")
HEADER_SIZE = HEADER.size  # 18
MAX_PAYLOAD = 65536
MAX_INFLATED = 2_097_152
RAW_PAYLOAD_LIMIT = 1024
TEXT_SUFFIXES = (".log", ".txt", ".ndjson")

_BIN_KEYS = ("total_frames", "control_frames", "corrupt_frames", "data_frames")
_TXT_KEYS = ("total_lines", "encoding_fallbacks", "blank_or_comment_lines", "parse_errors")


def _init_stats(stats: dict | None, keys: tuple[str, ...]) -> dict:
    st = stats if stats is not None else {}
    for k in keys:
        st.setdefault(k, 0)
    return st


# --------------------------------------------------------------------------- #
# KV / JSON 负载解析
# --------------------------------------------------------------------------- #
def parse_kv(text: str) -> dict[str, str]:
    """解析空格分隔的 key=value，值可用双引号包裹（支持 \\" 转义）。语法错误抛 ValueError。"""
    n = len(text)
    i = 0
    out: dict[str, str] = {}
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        k = i
        while k < n and text[k] != "=" and not text[k].isspace():
            k += 1
        if k >= n or text[k] != "=" or k == i:
            raise ValueError("bad kv token")
        key = text[i:k]
        i = k + 1
        if i < n and text[i] == '"':
            i += 1
            parts: list[str] = []
            while True:
                if i >= n:
                    raise ValueError("unterminated quote")
                c = text[i]
                if c == "\\" and i + 1 < n and text[i + 1] == '"':
                    parts.append('"')
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    break
                parts.append(c)
                i += 1
            if i < n and not text[i].isspace():
                raise ValueError("junk after quoted value")
            val = "".join(parts)
        else:
            s = i
            while i < n and not text[i].isspace():
                i += 1
            val = text[s:i]
        out[key] = val
    if not out:
        raise ValueError("empty kv")
    return out


def _parse_json_obj(text: str) -> dict:
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("invalid json")
    if not isinstance(obj, dict):
        raise ValueError("json not object")
    return obj


# --------------------------------------------------------------------------- #
# 二进制帧
# --------------------------------------------------------------------------- #
def _open_binary(source: str | Path | BinaryIO):
    if isinstance(source, (str, Path, os.PathLike)):
        return open(source, "rb"), True
    return source, False


def _scan_binary(
    fh: BinaryIO,
    chunk_size: int,
    stats: dict,
    start_offset: int = 0,
) -> Iterator[tuple[dict, int]]:
    """产出 (frame_dict, next_offset)。next_offset 为该帧之后的绝对字节偏移。"""
    chunk_size = max(1, int(chunk_size or 65536))
    buf = bytearray()
    base = start_offset  # buf[0] 的绝对偏移
    pos = 0
    eof = False
    while True:
        if not eof:
            chunk = fh.read(chunk_size)
            if chunk:
                buf += chunk
            else:
                eof = True
        while True:
            mm = _MAGIC_RE.search(buf, pos)
            i = mm.start() if mm else -1
            if i < 0:
                keep = 0
                for k in (3, 2, 1):
                    if len(buf) - pos >= k and bytes(buf[len(buf) - k:]) == MAGIC[:k]:
                        keep = k
                        break
                pos = len(buf) - keep
                if eof and keep:
                    stats["corrupt_frames"] += 1  # 流尾短魔数前缀视为被截断的损坏帧
                    pos = len(buf)
                break
            pos = i
            avail = len(buf) - pos
            if avail < HEADER_SIZE:
                if eof:
                    stats["corrupt_frames"] += 1
                    pos += 1
                    continue
                break
            _m, ver, mtype, flags, tlen, seq, plen = HEADER.unpack_from(buf, pos)
            v2 = buf[pos + 3] == 0x32
            if v2:
                if ver != 2 or mtype not in (1, 2, 3) or plen > MAX_PAYLOAD or not (1 <= tlen <= 64):
                    stats["corrupt_frames"] += 1
                    pos += 1
                    continue
            else:
                tlen = 0
                if ver != 1 or mtype not in (1, 2, 3) or plen > MAX_PAYLOAD:
                    stats["corrupt_frames"] += 1
                    pos += 1
                    continue
            hdr_len = HEADER_SIZE + tlen
            total = hdr_len + plen + 4
            if avail < total:
                if eof:
                    stats["corrupt_frames"] += 1
                    pos += 1
                    continue
                break
            body_end = pos + hdr_len + plen
            (crc,) = struct.unpack_from(">I", buf, body_end)
            if (zlib.crc32(buf[pos:body_end]) & 0xFFFFFFFF) != crc:
                stats["corrupt_frames"] += 1
                pos += 1
                continue
            tenant = "default"
            if v2:
                try:
                    tenant = bytes(buf[pos + HEADER_SIZE:pos + hdr_len]).decode("utf-8")
                except UnicodeDecodeError:
                    tenant = ""
                if not _TENANT_RE.match(tenant):
                    stats["corrupt_frames"] += 1
                    pos += 1
                    continue
            # ---- 合法帧 ----
            frame_off = base + pos
            payload = bytes(buf[pos + hdr_len:body_end])
            pos += total
            next_off = base + pos
            if mtype == 3:
                stats["total_frames"] += 1
                stats["control_frames"] += 1
                continue
            data: bytes | None = payload
            err: str | None = None
            if flags & 0x0001:
                try:
                    d = zlib.decompressobj(wbits=31)
                    data = d.decompress(payload, MAX_INFLATED + 1)
                    if len(data) > MAX_INFLATED:
                        stats["corrupt_frames"] += 1
                        continue
                    if not d.eof:
                        raise zlib.error("truncated gzip")
                except zlib.error:
                    data = None
                    err = "ERR_BAD_PAYLOAD"
            stats["total_frames"] += 1
            stats["data_frames"] += 1
            raw_record: dict | None = None
            if data is None:
                raw_payload = payload.decode("utf-8", errors="replace")[:RAW_PAYLOAD_LIMIT]
            else:
                raw_payload = data[: RAW_PAYLOAD_LIMIT * 4].decode("utf-8", errors="replace")[:RAW_PAYLOAD_LIMIT]
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    err = "ERR_BAD_PAYLOAD"
                    text = None
                if text is not None:
                    if mtype == 1:
                        try:
                            raw_record = _parse_json_obj(text)
                        except ValueError:
                            err = "ERR_INVALID_JSON"
                    else:
                        try:
                            raw_record = parse_kv(text)
                        except ValueError:
                            err = "ERR_INVALID_KV"
            yield (
                {
                    "raw_record": raw_record if err is None else None,
                    "raw_payload": raw_payload,
                    "source_offset": frame_off,
                    "seq": seq,
                    "msg_type": mtype,
                    "parse_error": err,
                    "protocol_version": 2 if v2 else 1,
                    "tenant_id": tenant,
                    "flags": flags,
                },
                next_off,
            )
        if eof:
            return
        if pos:
            del buf[:pos]
            base += pos
            pos = 0


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    st = _init_stats(stats, _BIN_KEYS)
    fh, owned = _open_binary(source)
    try:
        for rec, _nxt in _scan_binary(fh, chunk_size, st):
            yield rec
    finally:
        if owned:
            fh.close()


# --------------------------------------------------------------------------- #
# 文本日志
# --------------------------------------------------------------------------- #
def _decode_line(raw: bytes, stats: dict) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    stats["encoding_fallbacks"] += 1
    try:
        return raw.decode("gb18030")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _scan_text(
    fh: BinaryIO,
    stats: dict,
    start_pos: int = 0,
    start_line: int = 0,
) -> Iterator[tuple[dict, int, int]]:
    """产出 (record, next_byte_pos, line_no)。"""
    if start_pos:
        fh.seek(start_pos)
    pos = start_pos
    line_no = start_line
    while True:
        line = fh.readline()
        if not line:
            return
        pos += len(line)
        line_no += 1
        stats["total_lines"] += 1
        if line.endswith(b"\n"):
            line = line[:-1]
        if line.endswith(b"\r"):
            line = line[:-1]
        if line_no == 1 and line.startswith(b"\xef\xbb\xbf"):
            line = line[3:]
        stripped = line.strip()
        if not stripped or stripped.startswith(b"#"):
            stats["blank_or_comment_lines"] += 1
            continue
        text = _decode_line(line, stats).strip()
        if not text:
            stats["blank_or_comment_lines"] += 1
            continue
        raw_record: dict | None = None
        err: str | None = None
        if text.startswith("{"):
            try:
                raw_record = _parse_json_obj(text)
            except ValueError:
                err = "ERR_INVALID_JSON"
        else:
            try:
                raw_record = parse_kv(text)
            except ValueError:
                err = "ERR_INVALID_KV"
        if err:
            stats["parse_errors"] += 1
        yield (
            {
                "raw_record": raw_record,
                "raw_payload": text[:RAW_PAYLOAD_LIMIT],
                "source_offset": line_no,
                "parse_error": err,
            },
            pos,
            line_no,
        )


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    st = _init_stats(stats, _TXT_KEYS)
    fh, owned = _open_binary(source)
    try:
        for rec, _p, _l in _scan_text(fh, st):
            yield rec
    finally:
        if owned:
            fh.close()


# --------------------------------------------------------------------------- #
# 多源统一遍历
# --------------------------------------------------------------------------- #
def _classify(name: str, explicit: bool) -> str | None:
    low = name.lower()
    if ".sfb" in low:
        return "bin"
    if low.endswith(TEXT_SUFFIXES):
        return "text"
    return "text" if explicit else None


def expand_sources(sources: list[str | Path]) -> list[dict]:
    """把文件/目录展开为确定性的文件清单 [{path, name, kind}]。目录内按相对路径字典序。"""
    out: list[dict] = []
    seen_paths: set[str] = set()
    for si, src in enumerate(sources):
        p = Path(src)
        if p.is_dir():
            items = []
            for dp, dns, fns in os.walk(p):
                dns.sort()
                for fn in fns:
                    fp = Path(dp) / fn
                    rel = fp.relative_to(p).as_posix()
                    items.append((rel, fp))
            items.sort(key=lambda t: t[0])
            for rel, fp in items:
                kind = _classify(fp.name, False)
                ap = str(fp.resolve())
                if kind is None or ap in seen_paths:
                    continue
                seen_paths.add(ap)
                out.append({"path": ap, "name": rel, "kind": kind})
        elif p.is_file():
            ap = str(p.resolve())
            if ap in seen_paths:
                continue
            seen_paths.add(ap)
            out.append({"path": ap, "name": p.name, "kind": _classify(p.name, True)})
        else:
            raise FileNotFoundError(f"source not found: {src}")
    counts: dict[str, int] = {}
    for f in out:
        counts[f["name"]] = counts.get(f["name"], 0) + 1
    if any(c > 1 for c in counts.values()):
        for idx, f in enumerate(out):
            if counts[f["name"]] > 1:
                f["name"] = f"{idx}/{f['name']}"
    return out


class SourceScanner:
    """可断点续传的多文件扫描器。cursor = [file_idx, byte_offset, line_no]。"""

    def __init__(self, files: list[dict], stats: dict, cursor: list[int] | None = None):
        self.files = files
        self.stats = stats
        for k in _BIN_KEYS + _TXT_KEYS:
            self.stats.setdefault(k, 0)
        self.cursor = list(cursor) if cursor else [0, 0, 0]
        self._gen = self._run()

    def _run(self) -> Iterator[dict]:
        while self.cursor[0] < len(self.files):
            f = self.files[self.cursor[0]]
            with open(f["path"], "rb") as fh:
                if f["kind"] == "bin":
                    for rec, nxt in _scan_binary(fh, 65536, self.stats, self.cursor[1]):
                        self.cursor[1] = nxt
                        rec["source_file"] = f["name"]
                        yield rec
                else:
                    for rec, nxt, ln in _scan_text(fh, self.stats, self.cursor[1], self.cursor[2]):
                        self.cursor[1] = nxt
                        self.cursor[2] = ln
                        rec["source_file"] = f["name"]
                        yield rec
            self.cursor = [self.cursor[0] + 1, 0, 0]

    def pull(self, n: int) -> tuple[list[dict], list[int], dict, bool]:
        """取最多 n 条记录；返回 (records, cursor 快照, stats 快照, done)。"""
        batch: list[dict] = []
        done = True
        for rec in self._gen:
            batch.append(rec)
            if len(batch) >= n:
                done = False
                break
        return batch, list(self.cursor), dict(self.stats), done


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    st = stats if stats is not None else {}
    for k in _BIN_KEYS + _TXT_KEYS:
        st.setdefault(k, 0)
    files = expand_sources(list(sources))
    sc = SourceScanner(files, st)
    yield from sc._gen
