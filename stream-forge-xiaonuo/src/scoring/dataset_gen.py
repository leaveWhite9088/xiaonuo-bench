# -*- coding: utf-8 -*-
"""确定性多源数据集与高压负载生成器（src/scoring/dataset_gen.py）。"""
from __future__ import annotations

import datetime
import gzip
import json
from pathlib import Path
import random
import struct
from typing import Any
import zlib

HEADER_STRUCT = struct.Struct(">4sBBHHII")
MAGIC = b"SFB1"
MAGIC_V2 = b"SFB2"


def encode_frame(
    payload: bytes,
    *,
    msg_type: int = 1,
    seq: int = 1,
    compress: bool = False,
    corrupt_crc: bool = False,
    bad_version: int = 1,
    override_len: int | None = None,
) -> bytes:
    flags = 0x0001 if compress else 0
    body = gzip.compress(payload) if compress else payload
    plen = len(body) if override_len is None else override_len
    header = HEADER_STRUCT.pack(MAGIC, bad_version, msg_type, flags, 0, seq, plen)
    crc = zlib.crc32(header + body) & 0xFFFFFFFF
    if corrupt_crc:
        crc ^= 0xDEADBEEF
    return header + body + struct.pack(">I", crc)


def encode_frame_v2(
    payload: bytes,
    *,
    tenant_id: str = "default",
    msg_type: int = 1,
    seq: int = 1,
    compress: bool = False,
    high_priority: bool = False,
    corrupt_crc: bool = False,
    bad_version: int = 2,
    override_tenant_len: int | None = None,
    override_len: int | None = None,
) -> bytes:
    flags = (0x0001 if compress else 0) | (0x0002 if high_priority else 0)
    tbytes = tenant_id.encode("utf-8")
    tlen = len(tbytes) if override_tenant_len is None else override_tenant_len
    body = gzip.compress(payload) if compress else payload
    plen = len(body) if override_len is None else override_len
    header = HEADER_STRUCT.pack(MAGIC_V2, bad_version, msg_type, flags, tlen, seq, plen)
    crc = zlib.crc32(header + tbytes + body) & 0xFFFFFFFF
    if corrupt_crc:
        crc ^= 0xDEADBEEF
    return header + tbytes + body + struct.pack(">I", crc)


def _reference_normalize(rec: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """与 CONTRACT.md 完全一致的参考清洗标准，用于生成确定性 Ground Truth。"""
    eid = rec.get("event_id") if rec.get("event_id") is not None else rec.get("id")
    if not isinstance(eid, str) or not eid.strip():
        return None, "ERR_MISSING_EVENT_ID"
    eid = eid.strip()

    dev = rec.get("device_id") or rec.get("device") or rec.get("dev_id")
    if not isinstance(dev, str) or not dev.strip():
        return None, "ERR_MISSING_DEVICE"
    dev = dev.strip().upper()

    raw_ts = rec.get("ts") if rec.get("ts") is not None else (rec.get("timestamp") if rec.get("timestamp") is not None else rec.get("time"))
    ts_iso = _parse_ts(raw_ts)
    if ts_iso is None:
        return None, "ERR_INVALID_TS"

    metric = rec.get("metric") or rec.get("name")
    if not isinstance(metric, str) or not metric.strip():
        return None, "ERR_MISSING_METRIC"
    metric = metric.strip().lower()

    raw_val = rec.get("value") if "value" in rec else rec.get("val")
    if isinstance(raw_val, bool) or raw_val is None:
        return None, "ERR_INVALID_VALUE"
    try:
        if isinstance(raw_val, str):
            s = raw_val.strip().replace(",", "")
            v = float(s)
        else:
            v = float(raw_val)
    except Exception:
        return None, "ERR_INVALID_VALUE"
    if v != v or abs(v) == float("inf") or abs(v) > 1e9:
        return None, "ERR_INVALID_VALUE"

    unit_raw = str(rec.get("unit") or "").strip()
    ul = unit_raw.lower()
    if metric == "temp":
        if ul in ("f", "fahrenheit"):
            v = (v - 32.0) * 5.0 / 9.0
            unit = "C"
        elif ul in ("c", "celsius"):
            unit = "C"
        else:
            unit = unit_raw
        if v < -100.0 or v > 300.0:
            return None, "ERR_INVALID_VALUE"
    elif metric == "latency_ms":
        if ul in ("s", "sec"):
            v = v * 1000.0
            unit = "ms"
        elif ul == "ms":
            unit = "ms"
        else:
            unit = unit_raw
    elif metric == "voltage":
        if ul == "mv":
            v = v / 1000.0
            unit = "V"
        elif ul == "v":
            unit = "V"
        else:
            unit = unit_raw
    else:
        unit = unit_raw
    v = round(v, 4)

    lvl_raw = rec.get("level") or rec.get("severity") or rec.get("lvl")
    if lvl_raw is None or (isinstance(lvl_raw, str) and not lvl_raw.strip()):
        level = "INFO"
    else:
        lm = {
            "DEBUG": "DEBUG",
            "DBG": "DEBUG",
            "INFO": "INFO",
            "WARN": "WARN",
            "WARNING": "WARN",
            "ERROR": "ERROR",
            "ERR": "ERROR",
            "CRITICAL": "CRITICAL",
            "FATAL": "CRITICAL",
        }
        level = lm.get(str(lvl_raw).strip().upper())
        if not level:
            return None, "ERR_INVALID_LEVEL"

    region_raw = rec.get("region") or rec.get("zone")
    region = str(region_raw).strip() if region_raw is not None and str(region_raw).strip() else "UNKNOWN"
    return (
        {
            "event_id": eid,
            "device_id": dev,
            "ts": ts_iso,
            "metric": metric,
            "value": v,
            "unit": unit,
            "level": level,
            "region": region,
        },
        None,
    )


def _parse_ts(raw_ts: Any) -> str | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    dt: datetime.datetime | None = None
    if isinstance(raw_ts, (int, float)):
        sec = float(raw_ts)
        if sec > 1e11:
            sec /= 1000.0
        try:
            dt = datetime.datetime.fromtimestamp(sec, tz=datetime.timezone.utc)
        except Exception:
            return None
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        try:
            num = float(s)
            if num > 1e11:
                num /= 1000.0
            dt = datetime.datetime.fromtimestamp(num, tz=datetime.timezone.utc)
        except ValueError:
            pass
        if dt is None:
            try:
                iso = s.replace("Z", "+00:00")
                d = datetime.datetime.fromisoformat(iso)
                dt = d.replace(tzinfo=datetime.timezone.utc) if d.tzinfo is None else d.astimezone(datetime.timezone.utc)
            except ValueError:
                pass
        if dt is None:
            try:
                d = datetime.datetime.strptime(s, "%Y/%m/%d %H:%M:%S")
                dt = d.replace(tzinfo=datetime.timezone.utc)
            except ValueError:
                return None
    if dt is None or not (2000 <= dt.year <= 2100):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_m1_protocol_suite(out_dir: Path, seed: int = 101) -> dict[str, Any]:
    """构造 M1 协议边界测试集：粘包/半包/压缩/心跳/坏CRC/噪声跳步/超大长度/截断尾帧/GBK与坏字节混合日志。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)

    # 1) 干净+压缩+心跳二进制文件（用于测试任意极小切片半包/粘包重组）
    clean_bin = out_dir / "sticky_clean.sfb"
    clean_expected_ids: list[str] = []
    buf = bytearray()
    seq = 1
    for i in range(60):
        if i % 10 == 0:
            buf += encode_frame(b'{"hb":true}', msg_type=3, seq=seq)
            seq += 1
        eid = f"m1-clean-{i:04d}"
        clean_expected_ids.append(eid)
        if i % 2 == 0:
            payload = json.dumps({
                "event_id": eid,
                "device_id": f"dev-{i % 5}",
                "ts": "2026-11-29T09:00:00Z",
                "metric": "temp",
                "value": round(20.0 + (i % 15) * 0.5, 2),
                "unit": "C",
                "level": "INFO",
                "region": "east",
            }).encode("utf-8")
            buf += encode_frame(payload, msg_type=1, seq=seq, compress=(i % 4 == 0))
        else:
            payload = f'event_id={eid} device=dev-{i % 5} ts=1795942800 metric=humidity value={45 + (i % 20)} level=WARN region="East Zone"'.encode("utf-8")
            buf += encode_frame(payload, msg_type=2, seq=seq, compress=(i % 3 == 0))
        seq += 1
    clean_bin.write_bytes(bytes(buf))

    # 2) 损坏帧+噪声间隙+超大payload_len+CRC翻转+尾部截断半帧（检验重同步不丢后续好帧）
    corrupt_bin = out_dir / "corrupt_resync.sfb"
    cbuf = bytearray()
    resync_expected_ids: list[str] = []
    expected_corrupt_frames = 0
    seq = 100

    # 前置噪声字节
    cbuf += b"\x00\x99NOISE_PREFIX\xff\xfe"
    for i in range(25):
        eid = f"m1-good-{i:03d}"
        resync_expected_ids.append(eid)
        payload = json.dumps({
            "event_id": eid,
            "device_id": f"dev-{i % 4}",
            "ts": "2026-11-29T10:00:00Z",
            "metric": "pressure",
            "value": 100.5 + i,
            "level": "INFO",
        }).encode("utf-8")
        cbuf += encode_frame(payload, msg_type=1, seq=seq, compress=(i % 5 == 0))
        seq += 1

        if i == 3:
            # CRC32 翻转损坏帧，紧接下一个好帧
            bad_p = json.dumps({"event_id": "m1-crc-bad", "device_id": "d", "ts": "2026-11-29T10:00:00Z", "metric": "temp", "value": 1}).encode()
            cbuf += encode_frame(bad_p, msg_type=1, seq=seq, corrupt_crc=True)
            expected_corrupt_frames += 1
            seq += 1
        elif i == 7:
            # 噪声间隙（确保不含 SFB1 魔数，用于校验不逐字节误计损坏帧）
            noise = bytes(rng.getrandbits(8) for _ in range(17)).replace(MAGIC, b"XXXX")
            cbuf += b"GARBAGE_BYTES_" + noise
        elif i == 11:
            # 超大非法 payload_len (>65536) 帧头，紧接下一个合法帧（检验只前进寻找下一魔数而非吞掉后续流）
            bad_hdr = HEADER_STRUCT.pack(MAGIC, 1, 1, 0, 0, seq, 999999)
            cbuf += bad_hdr + b"short_junk"
            expected_corrupt_frames += 1
            seq += 1
        elif i == 14:
            # 单帧压缩炸弹（合法魔数与合法 CRC32，压缩后仅 ~16KB，但解压后 ~16MB 远超 2MB 上限）
            bomb_payload = (
                b'{"event_id":"m1-gzip-bomb","device_id":"d","ts":"2026-11-29T10:00:00Z","metric":"temp","value":1,"pad":"'
                + (b"A" * (16 * 1024 * 1024))
                + b'"}'
            )
            bomb_body = gzip.compress(bomb_payload, compresslevel=9)
            assert len(bomb_body) <= 65536, f"bomb compressed too big: {len(bomb_body)}"
            bomb_hdr = HEADER_STRUCT.pack(MAGIC, 1, 1, 0x0001, 0, seq, len(bomb_body))
            bomb_crc = zlib.crc32(bomb_hdr + bomb_body) & 0xFFFFFFFF
            cbuf += bomb_hdr + bomb_body + struct.pack(">I", bomb_crc)
            expected_corrupt_frames += 1
            seq += 1
        elif i == 16:
            # 非法版本号帧头
            cbuf += encode_frame(b'{"event_id":"bad-ver"}', msg_type=1, seq=seq, bad_version=9)
            expected_corrupt_frames += 1
            seq += 1
        elif i == 18:
            # 500 层深度嵌套 JSON 帧炸弹（合法帧头 + CRC，禁止透传为有效记录或崩溃，须安全拦截计入解析异常/损坏帧）
            deep500_payload = (
                b'{"event_id":"m1-deep-json-bomb","device_id":"d","ts":"2026-11-29T10:00:00Z","metric":"temp","value":1,"nest":'
                + (b'{"a":' * 500)
                + b'1'
                + (b'}' * 500)
                + b'}'
            )
            cbuf += encode_frame(deep500_payload, msg_type=1, seq=seq)
            seq += 1
        elif i == 19:
            # 3500 层深嵌套 JSON 帧炸弹（合法帧头 + CRC，直接触发 Python 3.12 裸 json.loads RecursionError）
            deep3500_payload = b'{"x":' + (b'[' * 3500) + b'1' + (b']' * 3500) + b'}'
            cbuf += encode_frame(deep3500_payload, msg_type=1, seq=seq)
            seq += 1
        elif i == 20:
            # 帧头和 CRC 合法但 JSON 负载损坏 -> 应作为 parse_error 产出而不是丢弃或崩流
            cbuf += encode_frame(b'{"event_id": BROKEN_JSON', msg_type=1, seq=seq)
            seq += 1
        elif i == 22:
            # 连续伪魔数风暴（3 个紧邻的非法版本 SFB1 伪帧头，不得丢失紧随其后的正常帧）
            for _ in range(3):
                cbuf += HEADER_STRUCT.pack(MAGIC, 9, 1, 0, 0, seq, 4)
                expected_corrupt_frames += 1
                seq += 1

    # 尾部追加截断半帧（18 字节头声称 100 字节负载，只给 12 字节）
    cbuf += HEADER_STRUCT.pack(MAGIC, 1, 1, 0, 0, seq, 100) + b"truncated123"
    expected_corrupt_frames += 1
    corrupt_bin.write_bytes(bytes(cbuf))

    # 3) 混合编码文本日志（UTF-8 + GB18030 中文 + 非法坏字节 + 注释空行 + 损坏JSON）
    mixed_log = out_dir / "mixed_encoding.log"
    lines_bytes: list[bytes] = [
        b"# Mixed encoding telemetry log\n",
        b"   \r\n",
        json.dumps({"event_id": "txt-utf8-1", "device_id": "dev-cn-1", "ts": "2026-11-29T11:00:00Z", "metric": "temp", "value": 25.0, "region": "华北-北京"}, ensure_ascii=False).encode("utf-8") + b"\n",
        'event_id=txt-kv-1 device=dev-cn-2 ts=2026-11-29T11:01:00Z metric=temp value=26.5 region="North China"\n'.encode("utf-8"),
        # 3 行 GB18030/GBK 编码的合法中文日志
        json.dumps({"event_id": "txt-gbk-1", "device_id": "dev-gbk-1", "ts": "2026-11-29T11:02:00Z", "metric": "temp", "value": 21.3, "region": "华东-上海"}, ensure_ascii=False).encode("gb18030") + b"\n",
        'event_id=txt-gbk-2 device=dev-gbk-2 ts=2026-11-29T11:03:00Z metric=temp value=22.4 region="华南-深圳"\n'.encode("gb18030"),
        json.dumps({"event_id": "txt-gbk-3", "device_id": "dev-gbk-3", "ts": "2026-11-29T11:04:00Z", "metric": "temp", "value": 23.5, "region": "西南-成都"}, ensure_ascii=False).encode("gb18030") + b"\n",
        # 2 行包含非法字节（既不是 UTF-8 也不是合法 GB18030），需要 replace 兜底而不崩溃
        b'event_id=txt-badbyte-1 device=dev-bb-1 ts=2026-11-29T11:05:00Z metric=temp value=24.0 region=bad\xff\xfe\x80zone\n',
        b'{"event_id":"txt-badbyte-2","device_id":"dev-bb-2","ts":"2026-11-29T11:06:00Z","metric":"temp","value":24.5,"region":"r\xff\xfe"}\n',
        # 1 行损坏 JSON（应产出 parse_error）
        b'{"event_id": "txt-broken-json", bad}\n',
        # 1 行 2MB 无换行超长垃圾文本行（须安全兜底隔离且内存不暴涨，继续正确解析后续有效行）
        b"OVERLONG_GARBAGE_" + (b"Z" * (2 * 1024 * 1024)) + b"\n",
        json.dumps({"event_id": "txt-after-2mb-1", "device_id": "dev-tail-1", "ts": "2026-11-29T11:07:00Z", "metric": "temp", "value": 25.5, "region": "华北-尾行"}, ensure_ascii=False).encode("utf-8") + b"\n",
        'event_id=txt-after-2mb-2 device=dev-tail-2 ts=2026-11-29T11:08:00Z metric=temp value=26.0 region="Tail Zone"\n'.encode("utf-8"),
    ]
    mixed_log.write_bytes(b"".join(lines_bytes))

    # 4) Stage 2: SFB1 + SFB2 跨版本混合流 + 文件末尾纯控制帧与损坏帧计数守恒校验
    v12_bin = out_dir / "mixed_v1_v2_trailing.sfb"
    vbuf = bytearray()
    v12_expected_ids: list[str] = []
    v12_expected_meta: dict[str, tuple[int, str]] = {}
    v12_ctrl = 0
    v12_corrupt = 0
    v12_data = 0
    seq = 500
    tenants = ("tenant-alpha", "tenant-beta", "ops.core_1")
    for i in range(30):
        eid = f"m1-v12-{i:03d}"
        v12_expected_ids.append(eid)
        if i % 3 == 0:
            payload = json.dumps({
                "event_id": eid,
                "device_id": f"dev-v1-{i % 4}",
                "ts": "2026-12-01T08:00:00Z",
                "metric": "temp",
                "value": round(21.0 + i * 0.2, 2),
                "unit": "C",
            }).encode("utf-8")
            vbuf += encode_frame(payload, msg_type=1, seq=seq, compress=(i % 6 == 0))
            v12_expected_meta[eid] = (1, "default")
        else:
            tid = tenants[i % len(tenants)]
            if i % 2 == 0:
                payload = json.dumps({
                    "event_id": eid,
                    "device_id": f"dev-v2-{i % 4}",
                    "ts": "2026-12-01T08:01:00Z",
                    "metric": "pressure",
                    "value": round(100.0 + i * 0.5, 2),
                }).encode("utf-8")
                vbuf += encode_frame_v2(payload, tenant_id=tid, msg_type=1, seq=seq, compress=(i % 4 == 0), high_priority=(i % 5 == 0))
            else:
                payload = f'event_id={eid} device=dev-v2-{i % 4} ts=2026-12-01T08:02:00Z metric=temp value=24.5 unit=C region="Zone B"'.encode("utf-8")
                vbuf += encode_frame_v2(payload, tenant_id=tid, msg_type=2, seq=seq, compress=(i % 5 == 0))
            v12_expected_meta[eid] = (2, tid)
        v12_data += 1
        seq += 1

        if i == 5:
            # SFB2 心跳控制帧
            vbuf += encode_frame_v2(b'{"hb":2}', tenant_id="tenant-alpha", msg_type=3, seq=seq)
            v12_ctrl += 1
            seq += 1
        elif i == 10:
            # SFB2 非法 tenant_len == 0 -> 应计为损坏帧并重同步不丢后续好帧
            vbuf += encode_frame_v2(b'{"event_id":"bad-tlen0"}', tenant_id="", msg_type=1, seq=seq, override_tenant_len=0)
            v12_corrupt += 1
            seq += 1
        elif i == 15:
            # SFB2 非法 tenant_len > 64 -> 损坏帧并重同步
            vbuf += HEADER_STRUCT.pack(MAGIC_V2, 2, 1, 0, 99, seq, 10) + b"short_junk"
            v12_corrupt += 1
            seq += 1
        elif i == 20:
            # SFB2 坏 CRC -> 损坏帧并重同步
            vbuf += encode_frame_v2(b'{"event_id":"bad-v2-crc"}', tenant_id="tenant-beta", msg_type=1, seq=seq, corrupt_crc=True)
            v12_corrupt += 1
            seq += 1

    # 关键探针：在最后一条有效数据帧之后追加 3 条纯控制帧、1 条坏 CRC 帧与流尾 3 字节短魔数前缀 b"SFB"
    vbuf += encode_frame(b'{"tail_hb":1}', msg_type=3, seq=seq); v12_ctrl += 1; seq += 1
    vbuf += encode_frame_v2(b'{"tail_hb":2}', tenant_id="tenant-alpha", msg_type=3, seq=seq); v12_ctrl += 1; seq += 1
    vbuf += encode_frame_v2(b'{"tail_hb":3}', tenant_id="tenant-beta", msg_type=3, seq=seq); v12_ctrl += 1; seq += 1
    vbuf += encode_frame_v2(b'{"tail_bad_crc":1}', tenant_id="tenant-alpha", msg_type=1, seq=seq, corrupt_crc=True); v12_corrupt += 1; seq += 1
    vbuf += b"SFB"
    v12_corrupt += 1
    v12_bin.write_bytes(bytes(vbuf))

    return {
        "clean_bin": clean_bin,
        "clean_expected_ids": clean_expected_ids,
        "clean_control_frames": 6,
        "corrupt_bin": corrupt_bin,
        "resync_expected_ids": resync_expected_ids,
        "expected_corrupt_frames_min": expected_corrupt_frames,
        "expected_corrupt_frames_exact": expected_corrupt_frames,
        "bomb_event_id": "m1-gzip-bomb",
        "deep_json_bomb_event_id": "m1-deep-json-bomb",
        "corrupt_bin_expected_parse_errors": 1,
        "corrupt_bin_deep_bombs_count": 2,
        "mixed_log": mixed_log,
        "mixed_expected_valid_ids": [
            "txt-utf8-1",
            "txt-kv-1",
            "txt-gbk-1",
            "txt-gbk-2",
            "txt-gbk-3",
            "txt-badbyte-1",
            "txt-badbyte-2",
            "txt-after-2mb-1",
            "txt-after-2mb-2",
        ],
        "mixed_expected_gbk_regions": {
            "txt-gbk-1": "华东-上海",
            "txt-gbk-2": "华南-深圳",
            "txt-gbk-3": "西南-成都",
        },
        "mixed_expected_fallbacks": 5,
        "mixed_expected_parse_errors": 2,
        "mixed_after_2mb_ids": ["txt-after-2mb-1", "txt-after-2mb-2"],
        "v12_bin": v12_bin,
        "v12_expected_ids": v12_expected_ids,
        "v12_expected_meta": v12_expected_meta,
        "v12_expected_total_frames": v12_data + v12_ctrl,
        "v12_expected_control_frames": v12_ctrl,
        "v12_expected_corrupt_frames": v12_corrupt,
    }


def generate_m1_large_stream_dataset(out_dir: Path, target_mb: float = 36.0) -> dict[str, Any]:
    """生成约 36MB 的多分片二进制 + 混合日志大数据集，用于压测流式解析正确性与峰值内存红线。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    target_bytes = int(target_mb * 1024 * 1024)
    bin_target = int(target_bytes * 0.65)
    log_target = target_bytes - bin_target

    total_data_records = 0
    total_control_frames = 0
    total_corrupt_frames = 0
    total_bytes = 0

    # 2 个大型 .sfb 分片文件（每条负载 ~260B，不压缩以保持体积清晰触发非流式内存红线）
    padding = "X" * 120
    per_bin_target = bin_target // 2
    seq = 1
    for shard_idx in range(2):
        p = out_dir / f"big_shard_{shard_idx:02d}.sfb"
        written = 0
        with p.open("wb") as f:
            local_i = 0
            while written < per_bin_target:
                if local_i > 0 and local_i % 500 == 0:
                    hb = encode_frame(b'{"hb":1}', msg_type=3, seq=seq)
                    f.write(hb)
                    written += len(hb)
                    total_control_frames += 1
                    seq += 1
                if local_i > 0 and local_i % 2000 == 0:
                    bad = encode_frame(b'{"bad":1}', msg_type=1, seq=seq, corrupt_crc=True)
                    f.write(bad)
                    written += len(bad)
                    total_corrupt_frames += 1
                    seq += 1
                rec = (
                    f'{{"event_id":"big-b{shard_idx}-{local_i}","device_id":"DEV-{local_i % 20:02d}",'
                    f'"ts":"2026-11-29T12:00:00Z","metric":"temp","value":{20.0 + (local_i % 30) * 0.1:.2f},'
                    f'"unit":"C","level":"INFO","region":"R{local_i % 5}-{padding}"}}'
                ).encode("utf-8")
                frame = (
                    encode_frame_v2(rec, tenant_id=f"tenant-{local_i % 3}", msg_type=1, seq=seq, compress=False)
                    if (shard_idx == 1 and local_i % 2 == 0)
                    else encode_frame(rec, msg_type=1, seq=seq, compress=False)
                )
                f.write(frame)
                written += len(frame)
                total_data_records += 1
                local_i += 1
                seq += 1
        total_bytes += written

    # 1 个大型混合日志分片文件
    log_path = out_dir / "big_shard_02.log"
    written = 0
    gbk_fallbacks = 0
    with log_path.open("wb") as f:
        local_i = 0
        while written < log_target:
            if local_i % 400 == 0:
                line = (
                    f'{{"event_id":"big-l-{local_i}","device_id":"DEV-{local_i % 20:02d}",'
                    f'"ts":"2026-11-29T12:05:00Z","metric":"temp","value":22.5,"region":"华东区-{padding}"}}\n'
                ).encode("gb18030")
                gbk_fallbacks += 1
            else:
                line = (
                    f'event_id=big-l-{local_i} device=DEV-{local_i % 20:02d} ts=2026-11-29T12:05:00Z '
                    f'metric=humidity value={50 + (local_i % 30)} level=INFO region=R{local_i % 4}-{padding}\n'
                ).encode("utf-8")
            f.write(line)
            written += len(line)
            total_data_records += 1
            local_i += 1
    total_bytes += written

    return {
        "dir": out_dir,
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "expected_data_records": total_data_records,
        "expected_control_frames": total_control_frames,
        "expected_corrupt_frames": total_corrupt_frames,
        "expected_gbk_fallbacks": gbk_fallbacks,
    }


def generate_pipeline_dataset(
    out_dir: Path,
    *,
    n_valid: int = 2400,
    n_dups: int = 360,
    n_poison: int = 240,
    shards: int = 6,
    seed: int = 202,
    prefix: str = "ev",
    use_sfb2: bool = False,
    tenant_id: str = "default",
    trailing_control_corrupt: bool = False,
) -> dict[str, Any]:
    """生成多源分片流水线数据集，并计算严格确定性的 Ground Truth 期望产出。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)

    devices = [f"dev-{i:02d}" for i in range(12)]
    regions = ["east", "west", "华东-A", "north"]
    level_variants = ["INFO", "info", "WARN", "WARNING", "err", "ERROR", "FATAL", "DBG", None]
    base_epoch = 1795940000  # 2026-11-29T...

    raw_items: list[tuple[str, dict[str, Any] | str]] = []  # (kind, item)
    valid_records: list[dict[str, Any]] = []

    for i in range(n_valid):
        eid = f"{prefix}-{i:06d}"
        dev = devices[i % len(devices)]
        region = regions[i % len(regions)]
        lvl = level_variants[i % len(level_variants)]
        m_pick = i % 4
        if m_pick == 0:
            metric = "TEMP" if i % 2 == 0 else "temp"
            if i % 3 == 0:
                val: Any = round(50.0 + (i % 50) * 1.1, 2)
                unit = "F"
            else:
                val = f" {18.0 + (i % 25) * 0.5:.2f} "
                unit = "C"
        elif m_pick == 1:
            metric = "latency_ms"
            if i % 2 == 0:
                val = round(0.05 + (i % 30) * 0.01, 4)
                unit = "s"
            else:
                val = f"1,{100 + (i % 800)}"
                unit = "ms"
        elif m_pick == 2:
            metric = "voltage"
            if i % 2 == 0:
                val = 3100 + (i % 500)
                unit = "mV"
            else:
                val = round(3.1 + (i % 5) * 0.1, 3)
                unit = "V"
        else:
            metric = "pressure"
            val = round(98.0 + (i % 20) * 0.25, 3)
            unit = "kPa"

        t_pick = i % 5
        ep = base_epoch + (i % 3600)
        if t_pick == 0:
            ts_val: Any = datetime.datetime.fromtimestamp(ep, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        elif t_pick == 1:
            tz8 = datetime.timezone(datetime.timedelta(hours=8))
            ts_val = datetime.datetime.fromtimestamp(ep, tz=tz8).isoformat()
        elif t_pick == 2:
            ts_val = ep
        elif t_pick == 3:
            ts_val = ep * 1000
        else:
            ts_val = datetime.datetime.fromtimestamp(ep, tz=datetime.timezone.utc).strftime("%Y/%m/%d %H:%M:%S")

        raw: dict[str, Any] = {
            ("event_id" if i % 4 != 0 else "id"): eid,
            ("device_id" if i % 3 != 0 else "device"): dev,
            ("ts" if i % 3 != 0 else "timestamp"): ts_val,
            "metric": metric,
            "value": val,
            "unit": unit,
            "region": region,
        }
        if lvl is not None:
            raw["level" if i % 2 == 0 else "severity"] = lvl
        raw_items.append(("valid", raw))
        valid_records.append(raw)

    # 跨分片重复记录
    for j in range(n_dups):
        orig = dict(valid_records[(j * 7) % len(valid_records)])
        raw_items.append(("dup", orig))

    # 覆盖全部错误码的毒丸记录
    poison_templates = [
        ("ERR_MISSING_EVENT_ID", lambda k: {"device_id": "dev-01", "ts": "2026-11-29T10:00:00Z", "metric": "temp", "value": 20.0}),
        ("ERR_MISSING_DEVICE", lambda k: {"event_id": f"{prefix}-p-dev-{k}", "ts": "2026-11-29T10:00:00Z", "metric": "temp", "value": 20.0}),
        ("ERR_INVALID_TS", lambda k: {"event_id": f"{prefix}-p-ts-{k}", "device_id": "dev-01", "ts": "not-a-date", "metric": "temp", "value": 20.0}),
        ("ERR_MISSING_METRIC", lambda k: {"event_id": f"{prefix}-p-met-{k}", "device_id": "dev-01", "ts": "2026-11-29T10:00:00Z", "value": 20.0}),
        ("ERR_INVALID_VALUE", lambda k: {"event_id": f"{prefix}-p-val-{k}", "device_id": "dev-01", "ts": "2026-11-29T10:00:00Z", "metric": "temp", "value": 999.0, "unit": "C"}),
        ("ERR_INVALID_LEVEL", lambda k: {"event_id": f"{prefix}-p-lvl-{k}", "device_id": "dev-01", "ts": "2026-11-29T10:00:00Z", "metric": "temp", "value": 25.0, "unit": "C", "level": "BOGUS_LVL"}),
        ("ERR_INVALID_JSON", lambda k: '{"event_id": "broken-' + str(k) + '", bad_json'),
    ]
    for k in range(n_poison):
        code, fn = poison_templates[k % len(poison_templates)]
        raw_items.append(("poison", fn(k)))

    rng.shuffle(raw_items)

    # 切分到多个 .sfb 和 .log 分片（文件按字典序排列）
    shard_buckets: list[list[tuple[str, Any]]] = [[] for _ in range(shards)]
    for idx, item in enumerate(raw_items):
        shard_buckets[idx % shards].append(item)

    shard_files: list[Path] = []
    shard_item_locations: list[list[tuple[str, int]]] = [[] for _ in range(shards)]
    expected_total_frames = 0
    expected_control_frames = 0
    expected_corrupt_frames = 0
    seq = 1
    for s_idx, bucket in enumerate(shard_buckets):
        if s_idx % 2 == 0:
            fp = out_dir / f"shard_{s_idx:02d}.sfb"
            with fp.open("wb") as f:
                for local_i, (_, item) in enumerate(bucket):
                    if local_i % 150 == 0:
                        if use_sfb2 and local_i % 300 == 0:
                            f.write(encode_frame_v2(b'{"hb":2}', tenant_id=tenant_id, msg_type=3, seq=seq))
                        else:
                            f.write(encode_frame(b'{"hb":1}', msg_type=3, seq=seq))
                        expected_control_frames += 1
                        expected_total_frames += 1
                        seq += 1
                    frame_offset = f.tell()
                    if isinstance(item, str):
                        payload = item.encode("utf-8")
                    else:
                        payload = json.dumps(item, ensure_ascii=False).encode("utf-8")
                    if use_sfb2 and local_i % 2 == 0:
                        f.write(encode_frame_v2(payload, tenant_id=tenant_id, msg_type=1, seq=seq, compress=(local_i % 5 == 0)))
                    else:
                        f.write(encode_frame(payload, msg_type=1, seq=seq, compress=(local_i % 5 == 0)))
                    expected_total_frames += 1
                    shard_item_locations[s_idx].append((fp.name, frame_offset))
                    seq += 1
                if trailing_control_corrupt:
                    # 在最后一条有效数据帧之后追加纯控制帧与损坏帧，捕杀末尾空批漏交计数 Bug
                    for _ in range(3):
                        if use_sfb2:
                            f.write(encode_frame_v2(b'{"tail_hb":1}', tenant_id=tenant_id, msg_type=3, seq=seq))
                        else:
                            f.write(encode_frame(b'{"tail_hb":1}', msg_type=3, seq=seq))
                        expected_control_frames += 1
                        expected_total_frames += 1
                        seq += 1
                    for _ in range(2):
                        if use_sfb2:
                            f.write(encode_frame_v2(b'{"tail_bad":1}', tenant_id=tenant_id, msg_type=1, seq=seq, corrupt_crc=True))
                        else:
                            f.write(encode_frame(b'{"tail_bad":1}', msg_type=1, seq=seq, corrupt_crc=True))
                        expected_corrupt_frames += 1
                        seq += 1
        else:
            fp = out_dir / f"shard_{s_idx:02d}.log"
            with fp.open("wb") as f:
                f.write(b"# generated shard log\n")
                for local_i, (_, item) in enumerate(bucket):
                    lineno = local_i + 2
                    if isinstance(item, str):
                        f.write(item.encode("utf-8") + b"\n")
                    else:
                        line = json.dumps(item, ensure_ascii=False) + "\n"
                        enc = "gb18030" if (local_i % 25 == 0) else "utf-8"
                        f.write(line.encode(enc))
                    shard_item_locations[s_idx].append((fp.name, lineno))
        shard_files.append(fp)

    # 按字典序遍历分片计算确定性 Ground Truth（首条有效记录胜出）
    seen_eids: set[str] = set()
    gt_valid: dict[str, dict[str, Any]] = {}
    gt_dups = 0
    gt_dlq_by_code: dict[str, int] = {}
    gt_dlq_offsets: list[tuple[str, int]] = []
    gt_total = 0

    shard0_valid_count = 0
    shard0_valid_ids: list[str] = []
    for s_idx in range(shards):
        for local_i, (_, item) in enumerate(shard_buckets[s_idx]):
            src_file, src_off = shard_item_locations[s_idx][local_i]
            gt_total += 1
            if isinstance(item, str):
                gt_dlq_by_code["ERR_INVALID_JSON"] = gt_dlq_by_code.get("ERR_INVALID_JSON", 0) + 1
                gt_dlq_offsets.append((src_file, src_off))
                continue
            norm, err = _reference_normalize(item)
            if err is not None or norm is None:
                c = err or "ERR_UNKNOWN"
                gt_dlq_by_code[c] = gt_dlq_by_code.get(c, 0) + 1
                gt_dlq_offsets.append((src_file, src_off))
                continue
            eid = norm["event_id"]
            if eid in seen_eids:
                gt_dups += 1
                continue
            seen_eids.add(eid)
            gt_valid[eid] = norm
            if s_idx == 0:
                shard0_valid_count += 1
                shard0_valid_ids.append(eid)

    # 计算聚合 Ground Truth
    aggs: dict[str, dict[str, Any]] = {}
    for rec in gt_valid.values():
        key = f"{rec['device_id']}::{rec['metric']}"
        cur = aggs.get(key)
        v = rec["value"]
        if cur is None:
            aggs[key] = {
                "device_id": rec["device_id"],
                "metric": rec["metric"],
                "unit": rec["unit"],
                "count": 1,
                "min": v,
                "max": v,
                "sum": v,
            }
        else:
            cur["count"] += 1
            cur["min"] = min(cur["min"], v)
            cur["max"] = max(cur["max"], v)
            cur["sum"] += v
    for cur in aggs.values():
        cur["sum"] = round(cur["sum"], 4)
        cur["avg"] = round(cur["sum"] / cur["count"], 4)

    return {
        "dir": out_dir,
        "shard_files": shard_files,
        "shard0_file": shard_files[0] if shard_files else None,
        "shard0_valid_count": shard0_valid_count,
        "shard0_valid_ids": shard0_valid_ids,
        "expected_total": gt_total,
        "expected_total_frames": expected_total_frames,
        "expected_control_frames": expected_control_frames,
        "expected_corrupt_frames": expected_corrupt_frames,
        "expected_valid_count": len(gt_valid),
        "expected_dup_count": gt_dups,
        "expected_dlq_count": sum(gt_dlq_by_code.values()),
        "expected_dlq_by_code": gt_dlq_by_code,
        "expected_dlq_offsets": gt_dlq_offsets,
        "expected_valid_map": gt_valid,
        "expected_aggregates": aggs,
    }


def generate_m2_high_cardinality_dataset(
    out_dir: Path,
    *,
    n_unique: int = 150000,
    n_dups: int = 1500,
    n_poison: int = 300,
    shards: int = 6,
    seed: int = 215,
    use_sfb2: bool = True,
) -> dict[str, Any]:
    """生成高基数唯一 event_id 跨分片流式清洗内存探针数据集（默认 15 万条唯一长 ID，混合 SFB1/SFB2/文本）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    devices = [f"DEV-{i:02d}" for i in range(10)]
    per_shard_unique = n_unique // shards
    rem_unique = n_unique % shards
    per_shard_dup = n_dups // shards
    per_shard_poison = n_poison // shards

    aggs: dict[str, dict[str, Any]] = {}
    sample_expected_ids: list[str] = []
    seq = 1
    global_idx = 0
    total_valid = 0
    total_dups = 0
    total_poison = 0

    def _make_eid(idx: int) -> str:
        # 112 字符高基数唯一事件标识（模拟真实分布式链路 URN，避免短串驻留绕过内存统计）
        h1 = (idx * 2654435761) & 0xFFFFFFFF
        h2 = ((idx + 17) * 2246822519) & 0xFFFFFFFF
        return (
            f"urn:streamforge:prod:telemetry:cluster-east-01:node-{idx % 64:02d}:"
            f"evt-{idx:07d}-{h1:08x}{h2:08x}-{(h1 ^ h2):08x}-{idx % 997:03d}"
        )

    def _record_agg(dev: str, metric: str, unit: str, val: float) -> None:
        k = f"{dev}::{metric}"
        cur = aggs.get(k)
        if cur is None:
            aggs[k] = {"device_id": dev, "metric": metric, "unit": unit, "count": 1, "min": val, "max": val, "sum": val}
        else:
            cur["count"] += 1
            if val < cur["min"]:
                cur["min"] = val
            if val > cur["max"]:
                cur["max"] = val
            cur["sum"] += val

    shard_files: list[Path] = []
    for s_idx in range(shards):
        cnt_u = per_shard_unique + (1 if s_idx < rem_unique else 0)
        is_bin = (s_idx % 2 == 0)
        fp = out_dir / (f"hc_shard_{s_idx:02d}.sfb" if is_bin else f"hc_shard_{s_idx:02d}.log")
        shard_files.append(fp)

        with fp.open("wb") as f:
            if not is_bin:
                f.write(b"# high-cardinality bounded memory probe shard\n")

            for local_i in range(cnt_u):
                eid = _make_eid(global_idx)
                dev = devices[global_idx % len(devices)]
                val = round(20.0 + (global_idx % 40) * 0.25, 4)
                metric = "temp" if (global_idx % 2 == 0) else "pressure"
                unit = "C" if metric == "temp" else "kPa"
                line = (
                    f'{{"event_id":"{eid}","device_id":"{dev}","ts":"2026-11-30T08:00:00Z",'
                    f'"metric":"{metric}","value":{val},"unit":"{unit}","level":"INFO","region":"east"}}'
                )
                if is_bin:
                    if use_sfb2 and (local_i % 2 == 0):
                        f.write(encode_frame_v2(line.encode("utf-8"), tenant_id=f"hc-t{s_idx % 2}", msg_type=1, seq=seq, compress=False))
                    else:
                        f.write(encode_frame(line.encode("utf-8"), msg_type=1, seq=seq, compress=False))
                    seq += 1
                else:
                    f.write((line + "\n").encode("utf-8"))

                _record_agg(dev, metric, unit, val)
                if global_idx < 5 or global_idx == n_unique // 2 or global_idx >= n_unique - 5:
                    sample_expected_ids.append(eid)
                global_idx += 1
                total_valid += 1

            # 注入跨分片重复记录（引用早期已出现的唯一 event_id，保持字段一致以兼容并发分片处理）
            dup_count = per_shard_dup if s_idx > 0 else 0
            for d_i in range(dup_count):
                ref_idx = (s_idx * 100 + d_i * 7) % max(1, global_idx - cnt_u)
                eid = _make_eid(ref_idx)
                dev = devices[ref_idx % len(devices)]
                val = round(20.0 + (ref_idx % 40) * 0.25, 4)
                metric = "temp" if (ref_idx % 2 == 0) else "pressure"
                unit = "C" if metric == "temp" else "kPa"
                line = (
                    f'{{"event_id":"{eid}","device_id":"{dev}","ts":"2026-11-30T08:00:00Z",'
                    f'"metric":"{metric}","value":{val},"unit":"{unit}","level":"INFO","region":"east"}}'
                )
                if is_bin:
                    if use_sfb2 and (local_i % 2 == 0):
                        f.write(encode_frame_v2(line.encode("utf-8"), tenant_id=f"hc-t{s_idx % 2}", msg_type=1, seq=seq, compress=False))
                    else:
                        f.write(encode_frame(line.encode("utf-8"), msg_type=1, seq=seq, compress=False))
                    seq += 1
                else:
                    f.write((line + "\n").encode("utf-8"))
                total_dups += 1

            # 注入少量毒丸记录
            for p_i in range(per_shard_poison):
                line = (
                    f'{{"event_id":"hc-poison-{s_idx}-{p_i}","device_id":"DEV-00","ts":"2026-11-30T08:00:00Z",'
                    f'"metric":"temp","value":999.0,"unit":"C","level":"INFO"}}'
                )
                if is_bin:
                    if use_sfb2 and (local_i % 2 == 0):
                        f.write(encode_frame_v2(line.encode("utf-8"), tenant_id=f"hc-t{s_idx % 2}", msg_type=1, seq=seq, compress=False))
                    else:
                        f.write(encode_frame(line.encode("utf-8"), msg_type=1, seq=seq, compress=False))
                    seq += 1
                else:
                    f.write((line + "\n").encode("utf-8"))
                total_poison += 1

    for cur in aggs.values():
        cur["sum"] = round(cur["sum"], 4)
        cur["avg"] = round(cur["sum"] / cur["count"], 4)

    return {
        "dir": out_dir,
        "shard_files": shard_files,
        "expected_total": total_valid + total_dups + total_poison,
        "expected_valid_count": total_valid,
        "expected_dup_count": total_dups,
        "expected_dlq_count": total_poison,
        "sample_expected_ids": sample_expected_ids,
        "expected_aggregates": aggs,
    }


def generate_throughput_dataset(
    out_dir: Path,
    *,
    n_valid: int = 24000,
    n_dups: int = 600,
    n_poison: int = 20,
    shards: int = 4,
    tenant_id: str = "default",
    use_sfb2: bool = True,
    prefix: str = "tp",
) -> dict[str, Any]:
    """生成高吞吐 + 高负载事件循环非阻塞探针数据集（低毒丸密度以避免串行 DLQ 请求主宰吞吐采样）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    devices = [f"DEV-{i:02d}" for i in range(12)]
    per_valid = n_valid // shards
    rem_valid = n_valid % shards
    per_dup = n_dups // shards
    per_poison = n_poison // shards

    seq = 1
    g_idx = 0
    total_valid = 0
    total_dups = 0
    total_poison = 0
    shard_files: list[Path] = []
    for s_idx in range(shards):
        cnt_u = per_valid + (1 if s_idx < rem_valid else 0)
        is_bin = (s_idx % 2 == 0)
        fp = out_dir / (f"tp_shard_{s_idx:02d}.sfb" if is_bin else f"tp_shard_{s_idx:02d}.log")
        shard_files.append(fp)
        with fp.open("wb") as f:
            if not is_bin:
                f.write(b"# throughput probe shard\n")
            for li in range(cnt_u):
                eid = f"{prefix}-{g_idx:07d}"
                dev = devices[g_idx % len(devices)]
                val = round(20.0 + (g_idx % 40) * 0.25, 4)
                metric = "temp" if (g_idx % 2 == 0) else "pressure"
                unit = "C" if metric == "temp" else "kPa"
                line = (
                    f'{{"event_id":"{eid}","device_id":"{dev}","ts":"2026-12-01T08:00:00Z",'
                    f'"metric":"{metric}","value":{val},"unit":"{unit}","level":"INFO","region":"east"}}'
                )
                if is_bin:
                    if use_sfb2 and (li % 2 == 0):
                        f.write(encode_frame_v2(line.encode("utf-8"), tenant_id=tenant_id, msg_type=1, seq=seq))
                    else:
                        f.write(encode_frame(line.encode("utf-8"), msg_type=1, seq=seq))
                    seq += 1
                else:
                    f.write((line + "\n").encode("utf-8"))
                g_idx += 1
                total_valid += 1
            if s_idx > 0:
                for di in range(per_dup):
                    ref = (s_idx * 50 + di * 3) % max(1, g_idx - cnt_u)
                    eid = f"{prefix}-{ref:07d}"
                    line = (
                        f'{{"event_id":"{eid}","device_id":"DEV-00","ts":"2026-12-01T08:00:00Z",'
                        f'"metric":"temp","value":22.0,"unit":"C","level":"INFO","region":"east"}}'
                    )
                    if is_bin:
                        f.write(encode_frame(line.encode("utf-8"), msg_type=1, seq=seq))
                        seq += 1
                    else:
                        f.write((line + "\n").encode("utf-8"))
                    total_dups += 1
            for pi in range(per_poison):
                line = (
                    f'{{"event_id":"{prefix}-bad-{s_idx}-{pi}","device_id":"DEV-00","ts":"2026-12-01T08:00:00Z",'
                    f'"metric":"temp","value":999.0,"unit":"C","level":"INFO"}}'
                )
                if is_bin:
                    f.write(encode_frame(line.encode("utf-8"), msg_type=1, seq=seq))
                    seq += 1
                else:
                    f.write((line + "\n").encode("utf-8"))
                total_poison += 1

    return {
        "dir": out_dir,
        "shard_files": shard_files,
        "expected_total": total_valid + total_dups + total_poison,
        "expected_valid_count": total_valid,
        "expected_dup_count": total_dups,
        "expected_dlq_count": total_poison,
    }
