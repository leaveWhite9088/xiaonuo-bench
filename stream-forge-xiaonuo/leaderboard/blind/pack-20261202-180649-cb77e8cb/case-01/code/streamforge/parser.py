# -*- coding: utf-8 -*-
"""模块一：协议解析与大文件流式摄取。

- SFB1 自定义二进制帧流式解析（任意读取边界重组、可选 gzip 负载、
  损坏帧精准计数与向前重同步、控制帧统计跳过）；
- 混合文本日志逐行兜底解码（UTF-8 -> GB18030 -> UTF-8 replace）与
  JSON / KV 双格式解析；
- 多源（文件 / 目录 / 混合列表）确定性字典序统一流式摄取。

全部接口为纯流式生成器，按需产出，内存占用与输入规模解耦。
"""
from __future__ import annotations

import json
import re
import struct
import zlib
from pathlib import Path
from typing import BinaryIO, Iterator, Union

MAGIC_V1 = b"SFB1"
MAGIC_V2 = b"SFB2"
HEADER = struct.Struct(">4sBBHHII")
MAX_PAYLOAD_LEN = 65536
MAX_DECOMPRESSED = 2_097_152
MAX_TENANT_LEN = 64
TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
RAW_PAYLOAD_LIMIT = 1024
TEXT_EXTS = {".log", ".txt", ".ndjson"}

Source = Union[str, Path, BinaryIO]


# --------------------------------------------------------------------------- #
# 内部工具
# --------------------------------------------------------------------------- #
def _bump(stats: dict | None, key: str, delta: int = 1) -> None:
    """就地累加统计键（兼容恢复期门控 stats 代理）。"""
    if stats is None:
        return
    stats[key] = stats.get(key, 0) + delta


def _open_source(source: Source) -> tuple[BinaryIO, bool]:
    """返回 (文件对象, 是否需要自行关闭)。"""
    if hasattr(source, "read"):
        return source, False  # type: ignore[return-value]
    return open(source, "rb"), True


def _find_magic(buf: bytearray, start: int = 0) -> int:
    """返回 buf 中 start 起最早的 SFB1/SFB2 魔数偏移，找不到返回 -1。"""
    i1 = buf.find(MAGIC_V1, start)
    i2 = buf.find(MAGIC_V2, start)
    if i1 == -1:
        return i2
    if i2 == -1:
        return i1
    return min(i1, i2)


def _decode_text_line(raw: bytes) -> tuple[str, int]:
    """逐行兜底解码：utf-8 严格 -> gb18030 严格 -> utf-8 replace。

    返回 (文本, 编码回退次数)。
    """
    try:
        return raw.decode("utf-8"), 0
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gb18030"), 1
    except (UnicodeDecodeError, ValueError):
        return raw.decode("utf-8", "replace"), 1


def _parse_json_obj(text: str) -> dict | None:
    """解析 JSON 对象，非对象或语法损坏返回 None。"""
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


def _parse_kv(text: str) -> dict | None:
    """解析空格分隔的 key=value 对（支持双引号包裹含空格的值）。"""
    result: dict = {}
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i] in " \t":
            i += 1
        if i >= n:
            break
        j = i
        while j < n and text[j] not in "= \t":
            j += 1
        if j >= n or text[j] != "=" or j == i:
            return None
        key = text[i:j]
        i = j + 1
        if i < n and text[i] == '"':
            end = text.find('"', i + 1)
            if end == -1:
                return None
            value = text[i + 1 : end]
            i = end + 1
        else:
            j = i
            while j < n and text[j] not in " \t":
                j += 1
            value = text[i:j]
            i = j
        if not key:
            return None
        result[key] = value
    return result if result else None


def _gunzip_limited(data: bytes, limit: int = MAX_DECOMPRESSED) -> tuple[bytes | None, bool]:
    """带解压上限的 gzip 解压。

    返回 (解压结果, 是否超出协议上限)：
    - (data, False)：解压成功且未超限；
    - (None, True)：解压后超过 limit（解压炸弹，按损坏帧处理）；
    - (None, False)：gzip 流损坏 / 截断（按负载损坏 parse_error 处理）。
    """
    try:
        d = zlib.decompressobj(31)  # gzip wrapper (16 + MAX_WBITS)
        out = bytearray()
        out += d.decompress(data, limit + 1)
        while not d.eof:
            if len(out) > limit:
                return None, True
            more = d.decompress(d.unconsumed_tail or b"", limit + 1 - len(out))
            if not more:
                break
            out += more
        if len(out) > limit:
            return None, True
        if d.eof:
            return bytes(out), False
        return None, False
    except zlib.error:
        return None, False


def _decode_frame_payload(msg_type: int, payload: bytes) -> tuple[dict | None, str | None, str]:
    """解码帧负载文本 -> (raw_record, parse_error, 文本)。"""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        text = payload.decode("utf-8", "replace")
        return None, ("ERR_INVALID_JSON" if msg_type == 1 else "ERR_INVALID_KV"), text
    if msg_type == 1:
        rec = _parse_json_obj(text)
        return rec, (None if rec is not None else "ERR_INVALID_JSON"), text
    rec = _parse_kv(text)
    return rec, (None if rec is not None else "ERR_INVALID_KV"), text


# --------------------------------------------------------------------------- #
# 模块 1.1：二进制帧流式解析
# --------------------------------------------------------------------------- #
def iter_binary_frames(
    source: Source,
    chunk_size: int = 65536,
    stats: dict | None = None,
) -> Iterator[dict]:
    """流式解析 SFB1 二进制帧。

    每次产出一条业务帧（msg_type==3 的控制帧被统计但不产出）。
    就地累加 stats：total_frames / control_frames / corrupt_frames / data_frames。
    """
    fp, need_close = _open_source(source)
    eof = False
    buf = bytearray()
    base = 0  # buf[0] 在流中的绝对偏移

    def _pump() -> bool:
        nonlocal eof
        if eof:
            return False
        data = fp.read(chunk_size)
        if not data:
            eof = True
            return False
        buf.extend(data)
        return True

    def _drop_head(n: int) -> None:
        nonlocal base
        if n > 0:
            del buf[:n]
            base += n

    def _resync() -> None:
        """从 buf[1:] 起寻找下一处 SFB1/SFB2 魔数；找不到则仅保留末尾 3 字节防止截断魔数。"""
        idx = _find_magic(buf, 1)
        if idx > 0:
            _drop_head(idx)
        else:
            _drop_head(max(0, len(buf) - 3))

    try:
        while True:
            idx = _find_magic(buf)
            if idx == -1:
                if eof:
                    _drop_head(len(buf))  # 流末尾纯噪声字节直接跳过
                    break
                _drop_head(max(0, len(buf) - 3))
                _pump()
                continue
            if idx > 0:
                _drop_head(idx)

            # ---- 帧头阶段 ----
            if len(buf) < HEADER.size:
                if eof:
                    _bump(stats, "corrupt_frames")  # 流末尾截断半帧
                    break
                _pump()
                continue
            magic, version, msg_type, flags, tenant_len_or_reserved, seq, payload_len = HEADER.unpack_from(buf, 0)
            is_v2 = magic == MAGIC_V2
            tenant_len = 0
            if is_v2:
                tenant_len = tenant_len_or_reserved
                header_ok = (
                    version == 2
                    and msg_type in (1, 2, 3)
                    and 1 <= tenant_len <= MAX_TENANT_LEN
                    and 0 <= payload_len <= MAX_PAYLOAD_LEN
                )
            else:
                header_ok = (
                    version == 1
                    and msg_type in (1, 2, 3)
                    and 0 <= payload_len <= MAX_PAYLOAD_LEN
                )
            if header_ok and is_v2:
                # 校验 tenant_bytes（合法 UTF-8 且匹配租户 ID 字符集）
                if len(buf) < HEADER.size + tenant_len and not eof:
                    _pump()
                    continue
                tenant_bytes = bytes(buf[HEADER.size : HEADER.size + tenant_len])
                try:
                    tenant_str = tenant_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    tenant_str = None
                if tenant_str is None or not TENANT_RE.match(tenant_str):
                    header_ok = False
            if not header_ok:
                _bump(stats, "corrupt_frames")
                _resync()
                continue

            # ---- 帧体阶段 ----
            total_need = HEADER.size + tenant_len + payload_len + 4
            while len(buf) < total_need:
                if eof:
                    break
                _pump()
            if len(buf) < total_need:
                _bump(stats, "corrupt_frames")  # 流末尾截断半帧
                break
            frame_end = total_need
            body_end = HEADER.size + tenant_len + payload_len
            crc_stored = struct.unpack_from(">I", buf, body_end)[0]
            crc_calc = zlib.crc32(bytes(buf[:body_end])) & 0xFFFFFFFF
            if crc_stored != crc_calc:
                _bump(stats, "corrupt_frames")
                _resync()
                continue

            payload = bytes(buf[HEADER.size + tenant_len : body_end])
            tenant_id = (
                bytes(buf[HEADER.size : HEADER.size + tenant_len]).decode("utf-8")
                if is_v2
                else "default"
            )

            # ---- 负载（可选 gzip）----
            bad_payload = False
            if flags & 0x0001:
                data, oversize = _gunzip_limited(payload)
                if oversize:
                    # 解压后超出协议上限：按损坏帧处理（帧长已知，精确跳过）
                    _bump(stats, "corrupt_frames")
                    _drop_head(frame_end)
                    continue
                if data is None:
                    bad_payload = True  # 解压失败：合法帧 + parse_error 记录
                else:
                    payload = data

            if msg_type == 3:
                _bump(stats, "control_frames")
                _bump(stats, "total_frames")
                _drop_head(frame_end)
                continue

            # msg_type in (1, 2)：业务数据帧（含负载损坏帧）
            raw_record, parse_error, text = (
                (None, "ERR_BAD_PAYLOAD", "") if bad_payload else _decode_frame_payload(msg_type, payload)
            )
            _bump(stats, "data_frames")
            _bump(stats, "total_frames")
            yield {
                "raw_record": raw_record,
                "raw_payload": text[:RAW_PAYLOAD_LIMIT],
                "source_offset": base,
                "seq": seq,
                "msg_type": msg_type,
                "parse_error": parse_error,
                "protocol_version": 2 if is_v2 else 1,
                "tenant_id": tenant_id,
                "flags": flags,
            }
            _drop_head(frame_end)
    finally:
        if need_close:
            fp.close()


# --------------------------------------------------------------------------- #
# 模块 1.2：混合文本日志流式解析
# --------------------------------------------------------------------------- #
def iter_text_records(
    source: Source,
    stats: dict | None = None,
) -> Iterator[dict]:
    """逐行流式解析混合编码文本日志。

    就地累加 stats：total_lines / encoding_fallbacks /
    blank_or_comment_lines / parse_errors。
    """
    fp, need_close = _open_source(source)
    line_no = 0
    try:
        for raw in fp:
            if raw.endswith(b"\n"):
                raw = raw[:-1]
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            line_no += 1
            _bump(stats, "total_lines")
            text, fallbacks = _decode_text_line(raw)
            if fallbacks:
                _bump(stats, "encoding_fallbacks", fallbacks)
            stripped = text.strip()
            if not stripped or stripped.startswith("#"):
                _bump(stats, "blank_or_comment_lines")
                continue
            if stripped.startswith("{"):
                rec = _parse_json_obj(stripped)
                err = None if rec is not None else "ERR_INVALID_JSON"
            else:
                rec = _parse_kv(stripped)
                err = None if rec is not None else "ERR_INVALID_KV"
            if err is not None:
                _bump(stats, "parse_errors")
            yield {
                "raw_record": rec,
                "raw_payload": stripped[:RAW_PAYLOAD_LIMIT],
                "source_offset": line_no,
                "parse_error": err,
            }
    finally:
        if need_close:
            fp.close()


# --------------------------------------------------------------------------- #
# 模块 1.3：多源统一流式摄取
# --------------------------------------------------------------------------- #
def expand_sources(sources: list[Source]) -> list[Path]:
    """将文件/目录混合列表按确定性字典序展开为有序文件列表。

    目录递归展开（相对路径字典序），文件原样保留；不存在或无法
    读取的条目跳过。同名去重（保持首次出现顺序）。
    """
    files: list[Path] = []
    seen: set[str] = set()
    for src in sources:
        p = Path(src)
        if p.is_dir():
            candidates = sorted(
                (f for f in p.rglob("*") if f.is_file()),
                key=lambda f: str(f.relative_to(p)),
            )
            for f in candidates:
                key = str(f)
                if key not in seen:
                    seen.add(key)
                    files.append(f)
        elif p.is_file():
            key = str(p)
            if key not in seen:
                seen.add(key)
                files.append(p)
    return files


def expand_sources_labeled(sources: list[Source]) -> list[tuple[str, Path]]:
    """与 ``iter_source_records`` 完全一致的确定性展开，返回 (source_file 标签, 路径)。"""
    out: list[tuple[str, Path]] = []
    for src in sources:
        root = Path(src)
        for path in expand_sources([src]):
            name = path.name
            if ".sfb" in name or Path(name).suffix.lower() in TEXT_EXTS:
                out.append((_source_label(path, root), path))
    return out


def _source_label(path: Path, root: Path) -> str:
    """规范化 source_file 标签：目录源使用相对路径，单文件源使用文件名。"""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


def iter_source_records(
    sources: list[Source],
    stats: dict | None = None,
) -> Iterator[dict]:
    """统一遍历文件与目录（按路径字典序确定性展开）。

    文件名含 ``.sfb`` 走二进制帧解析；``.log/.txt/.ndjson`` 走混合文本
    解析；每条记录附加 ``source_file`` 标签。stats 跨文件持续累加。
    """
    for src in sources:
        root = Path(src)
        for path in expand_sources([src]):
            name = path.name
            is_binary = ".sfb" in name
            is_text = Path(name).suffix.lower() in TEXT_EXTS
            if not (is_binary or is_text):
                continue
            label = _source_label(path, root)
            if is_binary:
                for rec in iter_binary_frames(path, stats=stats):
                    rec["source_file"] = label
                    yield rec
            else:
                for rec in iter_text_records(path, stats=stats):
                    rec["source_file"] = label
                    yield rec
