# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取。

流式实现三种公共接口：

* ``iter_binary_frames``  — 解析自定义二进制帧格式 (``.sfb`` / ``.sfb.*``)。
* ``iter_text_records``   — 解析混合编码文本日志 (``.log`` / ``.txt`` / ``.ndjson``)。
* ``iter_source_records`` — 统一多源摄取，目录递归且顺序确定。

设计要点：
- 全程流式读取，内存有界（只保留一个 chunk 级别的滑动缓冲）。
- 任何损坏帧只记 ``corrupt_frames`` 并向后重同步，绝不抛出未捕获异常。
- 严格的统计口径与 ``parse_error`` 语义见下方实现。
"""
from __future__ import annotations

import json
import os
import re
import struct
import zlib
from pathlib import Path
from typing import BinaryIO, Iterator

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

# 18 字节大端帧头
_HEADER = struct.Struct(">4sBBHHII")
_HEADER_SIZE = _HEADER.size  # 18
_CRC_SIZE = 4

_MAGIC_PRIMARY = b"SFB1"
_MAGIC_ALT = b"SFB2"  # 向前兼容
_MAGICS = (_MAGIC_PRIMARY, _MAGIC_ALT)

MAX_PAYLOAD_LEN = 65536
MAX_DECOMPRESSED = 2_097_152
RAW_PAYLOAD_LIMIT = 1024

_FLAG_GZIP = 0x0001

MSG_TYPE_JSON = 1
MSG_TYPE_KV = 2
MSG_TYPE_CONTROL = 3
_VALID_MSG_TYPES = (MSG_TYPE_JSON, MSG_TYPE_KV, MSG_TYPE_CONTROL)
_VALID_VERSIONS = (1, 2)

# Stage 2: SFB2 tenant id 字符集
_TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_TENANT_LEN = 64
DEFAULT_TENANT = "default"

_BINARY_STATS_KEYS = ("total_frames", "control_frames", "corrupt_frames", "data_frames")
_TEXT_STATS_KEYS = (
    "total_lines",
    "encoding_fallbacks",
    "blank_or_comment_lines",
    "parse_errors",
)
_ALL_STATS_KEYS = _BINARY_STATS_KEYS + _TEXT_STATS_KEYS


class _PayloadError(Exception):
    """内部：gzip 解压失败（数据本身不是合法 gzip 或流被截断）。"""


class _PayloadTooLarge(Exception):
    """内部：解压后超过 2,097,152 字节上限（协议违规，按损坏帧处理）。"""


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def _bump(stats: dict | None, key: str, amount: int = 1) -> None:
    """原地累加统计值；``stats`` 为 None 时静默忽略。"""
    if stats is not None:
        stats[key] = stats.get(key, 0) + amount


def _find_magic(buf: bytearray, start: int = 0) -> int:
    """在 ``buf`` 中定位最早的合法 magic，返回下标或 -1。"""
    i1 = buf.find(_MAGIC_PRIMARY, start)
    i2 = buf.find(_MAGIC_ALT, start)
    if i1 < 0:
        return i2
    if i2 < 0:
        return i1
    return i1 if i1 <= i2 else i2


def _best_effort_text(payload: bytes) -> str:
    """尽力把任意字节解码为文本（用于解压失败时的 raw_payload）。"""
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return payload.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# gzip 安全解压
# ---------------------------------------------------------------------------

def _safe_decompress(payload: bytes) -> bytes:
    """有界地解压 gzip 载荷。

    * 解压输出超过 ``MAX_DECOMPRESSED``（或达到输出上限仍有未消费尾部）时抛出
      :class:`_PayloadTooLarge` —— 契约将其定义为协议违规（损坏帧）。
    * 数据不是合法 gzip、或 gzip 流被截断时抛出 :class:`_PayloadError` ——
      对应 ``ERR_BAD_PAYLOAD``（结构合法但载荷解压失败）。

    全程绝不因恶意数据耗尽内存。
    """
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        data = decompressor.decompress(payload, MAX_DECOMPRESSED + 1)
    except zlib.error as exc:
        raise _PayloadError(str(exc)) from exc

    if len(data) > MAX_DECOMPRESSED or decompressor.unconsumed_tail:
        # 达到/超过输出上限
        raise _PayloadTooLarge()

    try:
        data += decompressor.flush()
    except zlib.error as exc:
        raise _PayloadError(str(exc)) from exc

    if len(data) > MAX_DECOMPRESSED:
        raise _PayloadTooLarge()
    if not decompressor.eof:
        # gzip 流不完整
        raise _PayloadError("incomplete gzip stream")

    return data


# ---------------------------------------------------------------------------
# KV 解析器（二进制 msg_type==2 与文本 KV 行共用）
# ---------------------------------------------------------------------------

_KEY_VALUE_UNESCAPE = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "0": "\0",
    "\\": "\\",
    '"': '"',
    "'": "'",
}


def _parse_kv(text: str) -> dict | None:
    """解析空格分隔的 ``key=value`` 文本。

    value 支持裸值或双引号包裹（可含空格，支持反斜杠转义）。语法错误返回 None。
    """
    s = text.strip()
    if not s:
        return None

    result: dict[str, str] = {}
    i = 0
    n = len(s)

    while i < n:
        # 跳过前导空白
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break

        # 读取 key（遇到空白或 '=' 终止）
        key_start = i
        while i < n and not s[i].isspace() and s[i] != "=":
            i += 1
        if i == key_start:
            return None  # 空 key
        key = s[key_start:i]

        if i >= n or s[i] != "=":
            return None  # 缺少 '='
        i += 1  # 跳过 '='

        # 读取 value
        if i < n and s[i] == '"':
            i += 1
            chars: list[str] = []
            closed = False
            while i < n:
                ch = s[i]
                if ch == "\\":
                    if i + 1 >= n:
                        return None  # 转义在行尾截断
                    chars.append(_KEY_VALUE_UNESCAPE.get(s[i + 1], s[i + 1]))
                    i += 2
                elif ch == '"':
                    i += 1
                    closed = True
                    break
                else:
                    chars.append(ch)
                    i += 1
            if not closed:
                return None  # 未闭合引号
            value = "".join(chars)
            if i < n and not s[i].isspace():
                return None  # 闭合引号后必须紧跟空白或结束
        else:
            value_start = i
            while i < n and not s[i].isspace():
                i += 1
            value = s[value_start:i]
            if value == "":
                return None  # "key=" 后无非空白内容

        result[key] = value

    return result if result else None


# ---------------------------------------------------------------------------
# 二进制帧解析
# ---------------------------------------------------------------------------

def _decode_data_frame(
    msg_type: int,
    flags: int,
    payload: bytes,
    seq: int,
    offset: int,
) -> dict:
    """把已通过结构校验的数据帧解码为记录字典。"""
    compressed = bool(flags & _FLAG_GZIP)

    if compressed:
        try:
            decompressed = _safe_decompress(payload)
        except _PayloadError:
            return {
                "raw_record": None,
                "raw_payload": _best_effort_text(payload)[:RAW_PAYLOAD_LIMIT],
                "source_offset": offset,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": "ERR_BAD_PAYLOAD",
            }
        text = decompressed.decode("utf-8", errors="replace")
    else:
        text = _best_effort_text(payload)

    raw_payload = text[:RAW_PAYLOAD_LIMIT]

    parse_error: str | None = None
    raw_record: dict | None = None

    if msg_type == MSG_TYPE_JSON:
        try:
            obj = json.loads(text)
        except (ValueError, TypeError):
            parse_error = "ERR_INVALID_JSON"
        else:
            if isinstance(obj, dict):
                raw_record = obj
            else:
                parse_error = "ERR_INVALID_JSON"
    else:  # MSG_TYPE_KV
        kv = _parse_kv(text)
        if kv is None:
            parse_error = "ERR_INVALID_KV"
        else:
            raw_record = kv

    return {
        "raw_record": raw_record,
        "raw_payload": raw_payload,
        "source_offset": offset,
        "seq": seq,
        "msg_type": msg_type,
        "parse_error": parse_error,
    }


def _iter_binary_frames_impl(
    stream: BinaryIO,
    chunk_size: int,
    stats: dict | None,
) -> Iterator[dict]:
    buf = bytearray()
    base = 0  # buf[0] 对应的绝对字节偏移
    eof = False

    while True:
        if not eof:
            chunk = stream.read(chunk_size)
            if chunk:
                buf.extend(chunk)
            else:
                eof = True

        # 尽可能多地从缓冲区解析帧
        while True:
            pos = _find_magic(buf)
            if pos < 0:
                # 没有完整 magic
                if eof:
                    # 流尾残留若是某个魔数的短前缀（1..3 字节）-> 视为截断帧，计 corrupt；
                    # 其余纯噪声静默丢弃（与 Stage 1 前导噪声口径一致）。
                    if 0 < len(buf) < 4 and any(m.startswith(bytes(buf)) for m in _MAGICS):
                        _bump(stats, "corrupt_frames")
                    base += len(buf)
                    buf.clear()
                    break
                # 保留末尾至多 3 字节（可能是被截断的 magic 前缀）
                if len(buf) > 3:
                    drop = len(buf) - 3
                    del buf[:drop]
                    base += drop
                break

            if pos > 0:
                # 丢弃 magic 之前的噪声（不计 corrupt）
                del buf[:pos]
                base += pos

            if len(buf) < _HEADER_SIZE:
                if eof:
                    # magic 处只剩不完整帧头 -> 计一个 corrupt 后结束
                    _bump(stats, "corrupt_frames")
                    base += len(buf)
                    buf.clear()
                    break
                break  # 等待更多数据

            magic, version, msg_type, flags, ext, seq, payload_len = _HEADER.unpack_from(
                buf, 0
            )

            # --- 基本头部校验（跨版本） ---
            if (
                magic not in _MAGICS
                or msg_type not in _VALID_MSG_TYPES
                or payload_len > MAX_PAYLOAD_LEN
            ):
                _bump(stats, "corrupt_frames")
                del buf[:1]
                base += 1
                continue

            # --- 版本与扩展头（SFB2 借用原 reserved 字段承载 tenant_len） ---
            if magic == _MAGIC_PRIMARY:  # SFB1
                if version != 1:
                    _bump(stats, "corrupt_frames")
                    del buf[:1]
                    base += 1
                    continue
                protocol_version = 1
                tenant_len = 0
                tenant_id = DEFAULT_TENANT
            else:  # SFB2
                if version != 2:
                    _bump(stats, "corrupt_frames")
                    del buf[:1]
                    base += 1
                    continue
                protocol_version = 2
                tenant_len = ext
                if tenant_len < 1 or tenant_len > MAX_TENANT_LEN:
                    _bump(stats, "corrupt_frames")
                    del buf[:1]
                    base += 1
                    continue

            prefix_len = _HEADER_SIZE + tenant_len
            if len(buf) < prefix_len:
                if eof:
                    _bump(stats, "corrupt_frames")
                    base += len(buf)
                    buf.clear()
                    break
                break

            if protocol_version == 2:
                try:
                    tenant_id = bytes(buf[_HEADER_SIZE:prefix_len]).decode("utf-8")
                except UnicodeDecodeError:
                    _bump(stats, "corrupt_frames")
                    del buf[:1]
                    base += 1
                    continue
                if not _TENANT_RE.fullmatch(tenant_id):
                    _bump(stats, "corrupt_frames")
                    del buf[:1]
                    base += 1
                    continue

            frame_len = prefix_len + payload_len + _CRC_SIZE
            if len(buf) < frame_len:
                if eof:
                    # 流末尾的截断半帧 -> 计一个 corrupt
                    _bump(stats, "corrupt_frames")
                    base += len(buf)
                    buf.clear()
                    break
                break  # 等待更多数据

            stored_crc = struct.unpack_from(">I", buf, prefix_len + payload_len)[0]
            calc_crc = zlib.crc32(bytes(buf[0:prefix_len + payload_len])) & 0xFFFFFFFF
            if calc_crc != stored_crc:
                # CRC 不匹配：计 corrupt，越过 magic 首字节重同步
                _bump(stats, "corrupt_frames")
                del buf[:1]
                base += 1
                continue

            # 结构合法的帧
            offset = base

            if msg_type == MSG_TYPE_CONTROL:
                _bump(stats, "total_frames")
                _bump(stats, "control_frames")
                del buf[:frame_len]
                base += frame_len
                continue

            # 数据帧：先解码，解压超上限属于协议违规（损坏帧），不计入 total/data
            payload = bytes(buf[prefix_len:prefix_len + payload_len])
            try:
                record = _decode_data_frame(msg_type, flags, payload, seq, offset)
            except _PayloadTooLarge:
                _bump(stats, "corrupt_frames")
                del buf[:1]
                base += 1
                continue

            _bump(stats, "total_frames")
            _bump(stats, "data_frames")
            record["protocol_version"] = protocol_version
            record["tenant_id"] = tenant_id
            record["flags"] = flags
            del buf[:frame_len]
            base += frame_len
            yield record

        if eof:
            break


def iter_binary_frames(
    source: str | Path | BinaryIO,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析二进制帧源，仅产出业务帧 (msg_type 1/2)。"""
    if chunk_size is None or chunk_size <= 0:
        chunk_size = 65536

    if stats is not None:
        for key in _BINARY_STATS_KEYS:
            stats.setdefault(key, 0)

    owned = False
    if isinstance(source, (str, Path)):
        stream = open(os.fspath(source), "rb")
        owned = True
    else:
        stream = source

    try:
        yield from _iter_binary_frames_impl(stream, chunk_size, stats)
    finally:
        if owned:
            stream.close()


# ---------------------------------------------------------------------------
# 文本日志解析
# ---------------------------------------------------------------------------

def _iter_raw_lines(stream: BinaryIO, chunk_size: int = 65536) -> Iterator[bytes]:
    """按 ``\\n`` 切分物理行（流式），保留行内 ``\\r`` 交由调用方处理。"""
    buf = bytearray()
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            idx = buf.find(b"\n")
            if idx < 0:
                break
            line = bytes(buf[:idx])
            del buf[: idx + 1]
            yield line
    if buf:
        yield bytes(buf)


def _decode_line(raw: bytes) -> tuple[str, int]:
    """按契约顺序解码单行，返回 (文本, encoding_fallback 次数)。"""
    try:
        return raw.decode("utf-8"), 0
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gb18030"), 1
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace"), 2


def _iter_text_records_impl(stream: BinaryIO, stats: dict | None) -> Iterator[dict]:
    line_no = 0
    for raw_line in _iter_raw_lines(stream):
        line_no += 1
        _bump(stats, "total_lines")

        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]

        text, fallbacks = _decode_line(raw_line)
        if fallbacks:
            _bump(stats, "encoding_fallbacks", fallbacks)

        stripped = text.strip()
        if stripped == "" or stripped.startswith("#"):
            _bump(stats, "blank_or_comment_lines")
            continue

        raw_payload = text[:RAW_PAYLOAD_LIMIT]
        parse_error: str | None = None
        raw_record: dict | None = None

        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
            except (ValueError, TypeError):
                parse_error = "ERR_INVALID_JSON"
            else:
                if isinstance(obj, dict):
                    raw_record = obj
                else:
                    parse_error = "ERR_INVALID_JSON"
        else:
            kv = _parse_kv(stripped)
            if kv is None:
                parse_error = "ERR_INVALID_KV"
            else:
                raw_record = kv

        if parse_error is not None:
            _bump(stats, "parse_errors")

        yield {
            "raw_record": raw_record,
            "raw_payload": raw_payload,
            "source_offset": line_no,
            "parse_error": parse_error,
        }


def iter_text_records(
    source: str | Path | BinaryIO,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析混合编码文本日志。"""
    if stats is not None:
        for key in _TEXT_STATS_KEYS:
            stats.setdefault(key, 0)

    owned = False
    if isinstance(source, (str, Path)):
        stream = open(os.fspath(source), "rb")
        owned = True
    else:
        stream = source

    try:
        yield from _iter_text_records_impl(stream, stats)
    finally:
        if owned:
            stream.close()


# ---------------------------------------------------------------------------
# 多源统一摄取
# ---------------------------------------------------------------------------

def _classify(name: str) -> str | None:
    """根据文件名判定解析器类型。"""
    lower = name.lower()
    if ".sfb" in lower:
        return "binary"
    if lower.endswith(".log") or lower.endswith(".txt") or lower.endswith(".ndjson"):
        return "text"
    return None


def _records_for_file(path: Path, kind: str, source_file: str, stats: dict | None) -> Iterator[dict]:
    if kind == "binary":
        for record in iter_binary_frames(path, stats=stats):
            record["source_file"] = source_file
            yield record
    else:
        for record in iter_text_records(path, stats=stats):
            record["source_file"] = source_file
            yield record


def iter_source_records(
    sources: list[str | Path],
    stats: dict | None = None,
) -> Iterator[dict]:
    """确定性地展开多源并统一产出记录，附带 ``source_file``。"""
    if stats is not None:
        for key in _ALL_STATS_KEYS:
            stats.setdefault(key, 0)

    for source in sources:
        path = Path(source)
        if path.is_dir():
            try:
                files = sorted(
                    (item for item in path.rglob("*") if item.is_file()),
                    key=lambda item: str(item),
                )
            except OSError:
                continue
            for item in files:
                kind = _classify(item.name)
                if kind is None:
                    continue
                try:
                    relative = item.relative_to(path).as_posix()
                except ValueError:  # pragma: no cover
                    relative = item.name
                yield from _records_for_file(item, kind, relative, stats)
        elif path.is_file():
            kind = _classify(path.name)
            if kind is None:
                continue
            yield from _records_for_file(path, kind, path.name, stats)
        # 不存在的源静默跳过


__all__ = [
    "iter_binary_frames",
    "iter_text_records",
    "iter_source_records",
]
