# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取。

实现要点：
- 二进制帧（``SFB1``）使用滚动字节缓冲 + 魔数重同步，任意读取边界下均可正确重组，
  内存上界为 ``chunk_size + 单帧最大负载``；
- 非法版本/类型/超长/CRC 失败/解压超限/流尾截断半帧统一计入 ``corrupt_frames`` 并向后重同步；
- 文本日志逐行流式解码（utf-8 → gb18030 → utf-8 replace 兜底），单行异常不中断整条流。
"""
from __future__ import annotations

import gzip
import io
import json
import os
import re
import struct
import zlib
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Iterator

MAGIC = b"SFB1"
MAGIC2 = b"SFB2"
DEFAULT_TENANT = "default"
TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
HEADER = struct.Struct(">4sBBHHII")  # 18 字节大端固定帧头
HEADER_LEN = HEADER.size
CRC_LEN = 4
MAX_PAYLOAD_LEN = 65536
MAX_INFLATED_LEN = 2_097_152
FLAG_GZIP = 0x0001
RAW_PAYLOAD_LIMIT = 1024

BINARY_STATS_KEYS = ("total_frames", "control_frames", "corrupt_frames", "data_frames")
TEXT_STATS_KEYS = (
    "total_lines",
    "encoding_fallbacks",
    "blank_or_comment_lines",
    "parse_errors",
)


class StatChannel(dict):
    """可感知每次统计增量的字典（用于把帧统计与业务记录精确对齐）。

    解析器每次累加统计都会追加一条增量事件，调用方可在「已消费到第 N 条记录」时
    取用前 N 个帧事件，从而让检查点里的帧统计与记录进度严格同步（崩溃续跑不重计）。
    """

    __slots__ = ("events", "base")

    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple[str, int]] = []
        self.base = 0

    def __setitem__(self, key: str, value: int) -> None:  # type: ignore[override]
        old = dict.get(self, key, 0)
        dict.__setitem__(self, key, value)
        if value != old:
            self.events.append((key, int(value) - int(old)))

    @property
    def cursor(self) -> int:
        return self.base + len(self.events)

    def apply_upto(self, cursor: int, target: dict) -> None:
        """把 ``cursor`` 之前的统计增量并入 ``target``，并释放已消费的事件。"""
        n = max(0, min(len(self.events), int(cursor) - self.base))
        if not n:
            return
        for key, delta in self.events[:n]:
            target[key] = int(target.get(key, 0) or 0) + delta
        del self.events[:n]
        self.base += n


def _bump(stats: dict | None, key: str, amount: int = 1) -> None:
    if stats is not None:
        stats[key] = int(stats.get(key, 0) or 0) + amount


def _truncate_text(text: str, limit: int = RAW_PAYLOAD_LIMIT) -> str:
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit]


def parse_kv_line(line: str) -> dict[str, Any] | None:
    """解析 ``key=value`` 行，支持双引号包裹含空格的值；语法非法返回 None。"""
    out: dict[str, Any] = {}
    n = len(line)
    i = 0
    while i < n:
        while i < n and line[i] in " \t":
            i += 1
        if i >= n:
            break
        eq = -1
        j = i
        while j < n:
            if line[j] == "=":
                eq = j
                break
            if line[j] in " \t":
                break
            j += 1
        if eq < 0:
            return None
        key = line[i:eq].strip()
        if not key:
            return None
        i = eq + 1
        if i < n and line[i] == '"':
            i += 1
            buf: list[str] = []
            closed = False
            while i < n:
                ch = line[i]
                if ch == "\\" and i + 1 < n:
                    nxt = line[i + 1]
                    buf.append({"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}.get(nxt, nxt))
                    i += 2
                    continue
                if ch == '"':
                    i += 1
                    closed = True
                    break
                buf.append(ch)
                i += 1
            if not closed:
                return None
            out[key] = "".join(buf)
            if i < n and line[i] not in " \t":
                return None
        else:
            j = i
            while j < n and line[j] not in " \t":
                j += 1
            out[key] = line[i:j]
            i = j
    if not out:
        return None
    return out


def _open_binary(source: str | Path | BinaryIO) -> tuple[BinaryIO, bool]:
    if hasattr(source, "read"):
        return source, False  # type: ignore[return-value]
    path = Path(source)
    return path.open("rb"), True


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
    start_offset: int = 0,
) -> Iterator[dict]:
    """流式解析二进制帧（``SFB1`` 与 ``SFB2`` 跨版本混合），每次 yield 一条业务帧。

    - ``SFB1``（version=1）：18 字节固定头，偏移 8..9 为保留字段，租户固定 ``default``；
    - ``SFB2``（version=2）：18 字节固定头后紧接 ``tenant_len`` 字节 UTF-8 租户串；
    - 任何非法版本/类型/超长/CRC 失败/租户串非法/解压超限/尾帧截断均计入 ``corrupt_frames``
      并向前重同步至下一处合法帧边界；``msg_type == 3`` 的控制帧计入 ``control_frames``。

    ``start_offset`` 用于故障恢复的字节级断点续传：从该帧边界之后开始解析，
    因此统计量与偏移量均只覆盖尾部未处理区域（全量统计 = 检查点 + 尾部）。
    """
    if stats is not None:
        for k in BINARY_STATS_KEYS:
            stats.setdefault(k, 0)
    try:
        chunk_size = max(64, int(chunk_size))
    except (TypeError, ValueError):
        chunk_size = 65536

    fh, owned = _open_binary(source)
    buf = bytearray()
    base = 0          # buf[0] 在流中的绝对字节偏移
    scan = 0          # 已确认不存在帧起点的前缀长度
    eof = False
    if start_offset and start_offset > 0 and hasattr(fh, "seek"):
        try:
            fh.seek(int(start_offset))
            base = int(start_offset)
        except (OSError, ValueError):
            base = 0

    def _read_more() -> bool:
        nonlocal eof
        if eof:
            return False
        chunk = fh.read(chunk_size)
        if chunk:
            buf.extend(chunk)
            return True
        eof = True
        return False

    try:
        while True:
            # 内存上界：已处理前缀定期裁剪（单帧最大约 64KiB + chunk）
            if scan > 0 and (scan >= chunk_size or scan == len(buf)):
                del buf[:scan]
                base += scan
                scan = 0

            i1 = buf.find(MAGIC, scan)
            i2 = buf.find(MAGIC2, scan)
            if i1 < 0:
                idx = i2
            elif i2 < 0:
                idx = i1
            else:
                idx = min(i1, i2)

            if idx < 0:
                if eof:
                    tail = bytes(buf[scan:])
                    if tail and len(tail) < len(MAGIC) and (MAGIC.startswith(tail) or MAGIC2.startswith(tail)):
                        _bump(stats, "corrupt_frames")  # 流尾截断的短魔数前缀
                    scan = len(buf)
                    break
                if len(buf) - scan > len(MAGIC) - 1:
                    scan = len(buf) - (len(MAGIC) - 1)
                _read_more()
                continue

            pos = idx
            if len(buf) - pos < HEADER_LEN:
                if eof:
                    _bump(stats, "corrupt_frames")  # 流尾截断半帧（帧头不完整）
                    scan = len(buf)
                    break
                scan = pos
                _read_more()
                continue

            magic, version, msg_type, flags, ext, seq, payload_len = HEADER.unpack_from(buf, pos)
            if magic == MAGIC:
                version_ok = version == 1
                tenant_len = 0
            elif magic == MAGIC2:
                version_ok = version == 2
                tenant_len = int(ext)
            else:  # pragma: no cover - find 已保证命中某个魔数
                _bump(stats, "corrupt_frames")
                scan = pos + 1
                continue

            if (
                not version_ok
                or msg_type not in (1, 2, 3)
                or payload_len > MAX_PAYLOAD_LEN
                or (magic == MAGIC2 and not (1 <= tenant_len <= 64))
            ):
                _bump(stats, "corrupt_frames")
                scan = pos + 1
                continue

            end = pos + HEADER_LEN + tenant_len + payload_len + CRC_LEN
            if len(buf) < end:
                if eof:
                    _bump(stats, "corrupt_frames")  # 流尾截断半帧
                    scan = len(buf)
                    break
                scan = pos
                _read_more()
                continue

            crc_stored = struct.unpack_from(">I", buf, end - CRC_LEN)[0]
            crc_calc = zlib.crc32(memoryview(buf)[pos : end - CRC_LEN]) & 0xFFFFFFFF
            if crc_stored != crc_calc:
                _bump(stats, "corrupt_frames")
                scan = pos + 1
                continue

            tenant_id = DEFAULT_TENANT
            if magic == MAGIC2:
                try:
                    tenant_id = bytes(buf[pos + HEADER_LEN : pos + HEADER_LEN + tenant_len]).decode("utf-8")
                except UnicodeDecodeError:
                    _bump(stats, "corrupt_frames")
                    scan = pos + 1
                    continue
                if not TENANT_RE.match(tenant_id):
                    _bump(stats, "corrupt_frames")
                    scan = pos + 1
                    continue

            payload = bytes(buf[pos + HEADER_LEN + tenant_len : end - CRC_LEN])
            offset = base + pos
            _bump(stats, "total_frames")
            if msg_type == 3:
                _bump(stats, "control_frames")
                scan = end
                continue

            body = payload
            inflate_failed = False
            if flags & FLAG_GZIP:
                try:
                    body = _inflate_bounded(payload)
                except InflateLimitExceeded:
                    _bump(stats, "corrupt_frames")
                    scan = end
                    continue
                except Exception:
                    inflate_failed = True

            _bump(stats, "data_frames")
            scan = end
            meta = {
                "protocol_version": 2 if magic == MAGIC2 else 1,
                "tenant_id": tenant_id,
                "flags": int(flags),
            }
            if inflate_failed:
                yield {
                    "raw_record": None,
                    "raw_payload": _truncate_text(payload.decode("utf-8", errors="replace")),
                    "source_offset": offset,
                    "seq": seq,
                    "msg_type": msg_type,
                    "parse_error": "ERR_BAD_PAYLOAD",
                    **meta,
                }
                continue
            yield _build_binary_record(body, payload, offset, seq, msg_type, meta)
    finally:
        if owned:
            try:
                fh.close()
            except Exception:
                pass


def _inflate_bounded(payload: bytes, limit: int = MAX_INFLATED_LEN) -> bytes:
    """有界 gzip 解压：超出协议上限立即判定损坏，避免压缩炸弹撑爆内存。"""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(payload, limit + 1)
    if len(out) > limit or d.unconsumed_tail:
        raise InflateLimitExceeded("inflated payload exceeds protocol limit")
    out += d.flush()
    if len(out) > limit:
        raise InflateLimitExceeded("inflated payload exceeds protocol limit")
    return out


def _build_binary_record(
    body: bytes, payload: bytes, offset: int, seq: int, msg_type: int, meta: dict | None = None
) -> dict:
    raw_payload = _truncate_text(payload.decode("utf-8", errors="replace"))
    parse_error: str | None = None
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        text = body.decode("utf-8", errors="replace")
        parse_error = "ERR_BAD_PAYLOAD"

    raw_record: dict | None = None
    if parse_error is None:
        if msg_type == 2:
            raw_record = parse_kv_line(text.strip())
            if raw_record is None:
                parse_error = "ERR_INVALID_KV"
        else:
            try:
                loaded = json.loads(text)
            except Exception:
                parse_error = "ERR_INVALID_JSON"
            else:
                if isinstance(loaded, dict):
                    raw_record = loaded
                else:
                    parse_error = "ERR_INVALID_JSON"

    return {
        "raw_record": raw_record,
        "raw_payload": raw_payload,
        "source_offset": offset,
        "seq": seq,
        "msg_type": msg_type,
        "parse_error": parse_error,
        **(meta or {}),
    }


def _decode_line(raw: bytes) -> tuple[str, int]:
    """返回 (解码文本, 回退次数)。"""
    try:
        return raw.decode("utf-8"), 0
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gb18030"), 1
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace"), 1


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
    start_line: int = 0,
) -> Iterator[dict]:
    """逐行流式解析混合编码文本日志（含空行/注释跳过与编码兜底统计）。

    ``start_line`` 用于故障恢复的行级断点续传（跳过前 N 行，行号保持绝对 1-based）。
    """
    if stats is not None:
        for k in TEXT_STATS_KEYS:
            stats.setdefault(k, 0)
    fh, owned = _open_binary(source)
    line_no = 0
    skip = max(0, int(start_line or 0))
    try:
        for raw in fh:
            line_no += 1
            if line_no <= skip:
                continue
            if raw.endswith(b"\n"):
                raw = raw[:-1]
                if raw.endswith(b"\r"):
                    raw = raw[:-1]
            text, fallback = _decode_line(raw)
            if fallback:
                _bump(stats, "encoding_fallbacks")
            stripped = text.strip()
            if not stripped or stripped.startswith("#"):
                _bump(stats, "blank_or_comment_lines")
                continue
            _bump(stats, "total_lines")
            parse_error: str | None = None
            raw_record: dict | None = None
            if stripped.startswith("{"):
                try:
                    loaded = json.loads(stripped)
                except Exception:
                    parse_error = "ERR_INVALID_JSON"
                else:
                    if isinstance(loaded, dict):
                        raw_record = loaded
                    else:
                        parse_error = "ERR_INVALID_JSON"
            else:
                raw_record = parse_kv_line(stripped)
                if raw_record is None:
                    parse_error = "ERR_INVALID_KV"
            if parse_error:
                _bump(stats, "parse_errors")
            yield {
                "raw_record": raw_record,
                "raw_payload": _truncate_text(text),
                "source_offset": line_no,
                "parse_error": parse_error,
            }
    finally:
        if owned:
            try:
                fh.close()
            except Exception:
                pass


def _classify(path: Path) -> str | None:
    name = path.name.lower()
    if ".sfb" in name:
        return "binary"
    if name.endswith((".log", ".txt", ".ndjson")):
        return "text"
    return None


def expand_sources(sources: Iterable[str | Path]) -> list[Path]:
    """确定性展开文件与目录（按路径字典序）。"""
    files: list[Path] = []
    seen: set[str] = set()

    def add(p: Path) -> None:
        key = str(p.resolve()) if p.exists() else str(p)
        if key in seen:
            return
        seen.add(key)
        files.append(p)

    for item in sources:
        p = Path(item)
        if p.is_dir():
            for root, dirs, names in os.walk(p):
                dirs.sort()
                for name in sorted(names):
                    child = Path(root) / name
                    if _classify(child):
                        add(child)
        elif p.is_file():
            add(p)
        else:
            add(p)
    files.sort(key=lambda x: (x.as_posix(),))
    return files


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
    resume_map: dict[str, int] | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录，按类型分派到二进制/文本流式解析。

    ``resume_map`` 形如 ``{source_file: offset}``，用于强杀重启后的增量续跑；
    只对列出的源生效，其余源从零开始。
    """
    if stats is not None:
        for k in (*BINARY_STATS_KEYS, *TEXT_STATS_KEYS):
            stats.setdefault(k, 0)
    resume_map = resume_map or {}
    for path in expand_sources(sources):
        kind = _classify(path)
        if kind is None:
            continue
        start = int(resume_map.get(path.name, 0) or 0)
        try:
            # 统计直接累加到调用方字典：迭代过程中实时可见（便于增量检查点持久化）
            if kind == "binary":
                # 检查点偏移即已处理帧的起点：从下一字节开始扫描，避免重复解析该帧
                for rec in iter_binary_frames(path, stats=stats, start_offset=(start + 1) if start else 0):
                    rec["source_file"] = path.name
                    yield rec
            else:
                for rec in iter_text_records(path, stats=stats, start_line=start):
                    rec["source_file"] = path.name
                    yield rec
        except (FileNotFoundError, PermissionError, IsADirectoryError):
            continue
