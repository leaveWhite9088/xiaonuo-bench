# -*- coding: utf-8 -*-
"""模块二：数据清洗标准化、跨分片有界内存去重、死信隔离与崩溃可恢复异步流水线。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, BinaryIO

from streamforge.clients import ComponentClients
from streamforge.parser import (
    PROTO_VERSION_2,
    TENANT_ID_RE,
    _iter_binary_frames_cursor,
    _iter_text_records_cursor,
)
from streamforge.storage import HubStorage, utc_now_iso

MAX_RAW_PAYLOAD_CHARS = 1024
BATCH_MAX_RECORDS = 1000
BATCH_MAX_BYTES = 262_144  # 256 KiB

_NUMERIC_STR_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_VALUE_STR_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?$")

_LEVEL_MAP = {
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


def _pick_alias(raw: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    for key in aliases:
        if key in raw and raw[key] is not None:
            return raw[key]
    return None


def _parse_timestamp_utc(raw_ts: Any) -> str | None:
    """将多种格式时间戳统一解析并校验为 UTC YYYY-MM-DDTHH:MM:SSZ。"""
    if raw_ts is None or isinstance(raw_ts, (bool, dict, list)):
        return None

    dt: datetime | None = None
    if isinstance(raw_ts, (int, float)):
        num = float(raw_ts)
        if not math.isfinite(num):
            return None
        if num > 1e11:
            num /= 1000.0
        try:
            dt = datetime.fromtimestamp(num, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        if _NUMERIC_STR_RE.match(s):
            try:
                num = float(s)
            except ValueError:
                return None
            if not math.isfinite(num):
                return None
            if num > 1e11:
                num /= 1000.0
            try:
                dt = datetime.fromtimestamp(num, tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                return None
        elif "/" in s:
            try:
                dt = datetime.strptime(s, "%Y/%m/%d %H:%M:%S").replace(tzinfo=timezone.utc)
            except ValueError:
                return None
        else:
            iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
            try:
                parsed = datetime.fromisoformat(iso)
            except ValueError:
                return None
            if parsed.tzinfo is None:
                dt = parsed.replace(tzinfo=timezone.utc)
            else:
                dt = parsed.astimezone(timezone.utc)
    else:
        return None

    if dt is None or not (2000 <= dt.year <= 2100):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """清洗并标准化单条原始记录。

    返回 (normalized_record, error_code, error_message)。
    """
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_RECORD", "record must be a JSON/KV object"

    # event_id
    raw_eid = _pick_alias(raw_record, ("event_id", "id"))
    if not isinstance(raw_eid, str):
        return None, "ERR_MISSING_EVENT_ID", "missing or non-string event_id"
    event_id = raw_eid.strip()
    if not event_id:
        return None, "ERR_MISSING_EVENT_ID", "empty event_id"

    # device_id
    raw_dev = _pick_alias(raw_record, ("device_id", "device", "dev_id"))
    if not isinstance(raw_dev, str):
        return None, "ERR_MISSING_DEVICE", "missing or non-string device_id"
    device_id = raw_dev.strip().upper()
    if not device_id:
        return None, "ERR_MISSING_DEVICE", "empty device_id"

    # ts
    raw_ts = _pick_alias(raw_record, ("ts", "timestamp", "time"))
    ts_iso = _parse_timestamp_utc(raw_ts)
    if ts_iso is None:
        return None, "ERR_INVALID_TS", f"invalid timestamp: {raw_ts!r}"

    # metric
    raw_metric = _pick_alias(raw_record, ("metric", "name"))
    if not isinstance(raw_metric, str):
        return None, "ERR_MISSING_METRIC", "missing or non-string metric"
    metric = raw_metric.strip().lower()
    if not metric:
        return None, "ERR_MISSING_METRIC", "empty metric"

    # value
    raw_val = _pick_alias(raw_record, ("value", "val"))
    if raw_val is None or isinstance(raw_val, (bool, dict, list)):
        return None, "ERR_INVALID_VALUE", f"invalid value type: {raw_val!r}"
    if isinstance(raw_val, (int, float)):
        num = float(raw_val)
    elif isinstance(raw_val, str):
        s_val = raw_val.strip()
        if not s_val or "_" in s_val or not _VALUE_STR_RE.match(s_val):
            return None, "ERR_INVALID_VALUE", f"invalid numeric string: {raw_val!r}"
        try:
            num = float(s_val.replace(",", ""))
        except ValueError:
            return None, "ERR_INVALID_VALUE", f"cannot parse numeric value: {raw_val!r}"
    else:
        return None, "ERR_INVALID_VALUE", f"unsupported value type: {type(raw_val).__name__}"

    if not math.isfinite(num) or abs(num) > 1e9:
        return None, "ERR_INVALID_VALUE", f"value out of bounds or non-finite: {num!r}"

    # unit & conversion
    raw_unit = raw_record.get("unit")
    if raw_unit is None:
        unit = ""
    elif isinstance(raw_unit, str):
        unit = raw_unit.strip()
    else:
        return None, "ERR_INVALID_VALUE", f"invalid unit type: {raw_unit!r}"

    unit_low = unit.lower()
    if metric == "temp":
        if unit_low in ("f", "fahrenheit"):
            num = (num - 32.0) * 5.0 / 9.0
            unit = "C"
        elif unit_low in ("c", "celsius"):
            unit = "C"
    elif metric == "latency_ms":
        if unit_low in ("s", "sec"):
            num = num * 1000.0
            unit = "ms"
        elif unit_low == "ms":
            unit = "ms"
    elif metric == "voltage":
        if unit_low == "mv":
            num = num / 1000.0
            unit = "V"
        elif unit_low == "v":
            unit = "V"

    num = round(num, 4)
    if num == 0.0:
        num = 0.0
    if not math.isfinite(num) or abs(num) > 1e9:
        return None, "ERR_INVALID_VALUE", f"converted value out of bounds: {num!r}"
    if metric == "temp" and not (-100.0 <= num <= 300.0):
        return None, "ERR_INVALID_VALUE", f"temperature out of range [-100, 300] C: {num}"

    # level
    raw_level = _pick_alias(raw_record, ("level", "severity", "lvl"))
    if raw_level is None:
        level = "INFO"
    elif isinstance(raw_level, str):
        lv_up = raw_level.strip().upper()
        if not lv_up:
            level = "INFO"
        else:
            mapped = _LEVEL_MAP.get(lv_up)
            if mapped is None:
                return None, "ERR_INVALID_LEVEL", f"invalid level: {raw_level!r}"
            level = mapped
    else:
        return None, "ERR_INVALID_LEVEL", f"invalid level type: {raw_level!r}"

    # region
    raw_region = _pick_alias(raw_record, ("region", "zone"))
    if isinstance(raw_region, str):
        region = raw_region.strip() or "UNKNOWN"
    else:
        region = "UNKNOWN"

    return (
        {
            "event_id": event_id,
            "device_id": device_id,
            "ts": ts_iso,
            "metric": metric,
            "value": num,
            "unit": unit,
            "level": level,
            "region": region,
        },
        None,
        None,
    )


def make_dlq_id(job_id: str, source_file: str, source_offset: int, error_code: str) -> str:
    digest = hashlib.sha256(f"{job_id}|{source_file}|{source_offset}|{error_code}".encode("utf-8")).hexdigest()[:24]
    return f"dlq-{digest}"


class _SourceBatchReader:
    """在工作线程内保持单一文件流与游标，按批读取并产出清洗结果与安全检查点。"""

    def __init__(
        self,
        job_id: str,
        job_tenant_id: str,
        abs_path: str,
        rel_name: str,
        kind: str,
        byte_offset: int,
        line_offset: int,
    ) -> None:
        self.job_id = job_id
        self.job_tenant_id = job_tenant_id
        self.abs_path = Path(abs_path)
        self.rel_name = rel_name
        self.kind = kind
        self.byte_offset = int(byte_offset)
        self.line_offset = int(line_offset)
        self.eof = False
        self._fh: BinaryIO | None = None
        self._gen = None

    def open(self) -> None:
        self._fh = open(self.abs_path, "rb")
        self._fh.seek(self.byte_offset)
        if self.kind == "binary":
            self._gen = _iter_binary_frames_cursor(self._fh, base_offset=self.byte_offset)
        else:
            self._gen = _iter_text_records_cursor(
                self._fh,
                base_byte_offset=self.byte_offset,
                start_line_no=self.line_offset,
            )

    def read_batch(self, max_records: int = BATCH_MAX_RECORDS, max_bytes: int = BATCH_MAX_BYTES) -> dict[str, Any]:
        assert self._gen is not None
        cleaned: list[dict[str, Any]] = []
        dlq_items: list[dict[str, Any]] = []
        stats_delta = {
            "total_frames": 0,
            "control_frames": 0,
            "corrupt_frames": 0,
            "encoding_fallbacks": 0,
        }
        records_seen = 0
        est_bytes = 0
        now_iso = utc_now_iso()

        while records_seen < max_records and est_bytes < max_bytes:
            try:
                item = next(self._gen)
            except StopIteration:
                self.eof = True
                break

            if self.kind == "binary":
                rec, safe_off, delta = item
                self.byte_offset = safe_off
                stats_delta["total_frames"] += delta["total_frames"]
                stats_delta["control_frames"] += delta["control_frames"]
                stats_delta["corrupt_frames"] += delta["corrupt_frames"]
            else:
                rec, next_byte_off, next_line_no, delta = item
                self.byte_offset = next_byte_off
                self.line_offset = next_line_no
                stats_delta["encoding_fallbacks"] += delta["encoding_fallbacks"]

            if rec is None:
                continue

            records_seen += 1
            raw_payload = str(rec.get("raw_payload", ""))[:MAX_RAW_PAYLOAD_CHARS]
            est_bytes += len(raw_payload) + 64
            source_offset = int(rec["source_offset"])
            parse_err = rec.get("parse_error")
            frame_tid: str | None = None
            if rec.get("protocol_version") == PROTO_VERSION_2:
                cand_ft = rec.get("tenant_id")
                if isinstance(cand_ft, str) and TENANT_ID_RE.match(cand_ft):
                    frame_tid = cand_ft

            if parse_err:
                dlq_items.append(
                    {
                        "dlq_id": make_dlq_id(self.job_id, self.rel_name, source_offset, parse_err),
                        "job_id": self.job_id,
                        "stage": "parse",
                        "error_code": parse_err,
                        "error_message": f"failed to parse payload: {parse_err}",
                        "source_file": self.rel_name,
                        "source_offset": source_offset,
                        "raw_payload": raw_payload,
                        "raw_record": None,
                        "created_at": now_iso,
                        "frame_tenant_id": frame_tid,
                    }
                )
            else:
                raw_rec = rec.get("raw_record")
                norm, err_code, err_msg = clean_record(raw_rec)
                if err_code is not None or norm is None:
                    code = err_code or "ERR_INVALID_RECORD"
                    dlq_items.append(
                        {
                            "dlq_id": make_dlq_id(self.job_id, self.rel_name, source_offset, code),
                            "job_id": self.job_id,
                            "stage": "clean",
                            "error_code": code,
                            "error_message": err_msg or code,
                            "source_file": self.rel_name,
                            "source_offset": source_offset,
                            "raw_payload": raw_payload,
                            "raw_record": raw_rec,
                            "created_at": now_iso,
                            "frame_tenant_id": frame_tid,
                        }
                    )
                else:
                    # SFB2 优先取帧头 tenant_id；SFB1/文本若含合法 tenant_id 则沿用，否则归属作业租户
                    if frame_tid is not None:
                        norm["tenant_id"] = frame_tid
                    else:
                        raw_tid = raw_rec.get("tenant_id") if isinstance(raw_rec, dict) else None
                        if isinstance(raw_tid, str) and TENANT_ID_RE.match(raw_tid.strip()):
                            norm["tenant_id"] = raw_tid.strip()
                        else:
                            norm["tenant_id"] = self.job_tenant_id
                    cleaned.append(norm)

        return {
            "byte_offset": self.byte_offset,
            "line_offset": self.line_offset,
            "eof": self.eof,
            "records_seen": records_seen,
            "stats_delta": stats_delta,
            "cleaned": cleaned,
            "dlq_items": dlq_items,
        }

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            finally:
                self._fh = None
                self._gen = None


class StageMetrics:
    """线程/协程安全的四阶段流水线指标计数。"""

    def __init__(self) -> None:
        self._data = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    def enter(self, stage: str, count: int = 1) -> None:
        self._data[stage]["inflight"] += count

    def exit(self, stage: str, processed: int = 0, inflight_dec: int = 1) -> None:
        st = self._data[stage]
        st["inflight"] = max(0, st["inflight"] - inflight_dec)
        st["processed"] += processed

    def snapshot(self) -> dict[str, dict[str, int]]:
        return {k: dict(v) for k, v in self._data.items()}


class PipelineExecutor:
    """调度单作业内多分片异步并发执行、持久化提交、可靠落盘与断点恢复。"""

    def __init__(
        self,
        *,
        storage: HubStorage,
        clients: ComponentClients,
        parse_pool: ThreadPoolExecutor,
        db_pool: ThreadPoolExecutor,
        metrics: StageMetrics,
        on_job_rev_updated,
        get_summary_lock,
    ) -> None:
        self.storage = storage
        self.clients = clients
        self.parse_pool = parse_pool
        self.db_pool = db_pool
        self.metrics = metrics
        self._on_job_rev_updated = on_job_rev_updated
        self._get_summary_lock = get_summary_lock

    async def flush_pending_parts(self, job_id: str) -> None:
        parts = await asyncio.get_running_loop().run_in_executor(
            self.db_pool, self.storage.get_pending_clean_parts, job_id
        )
        if not parts:
            return
        sem = asyncio.Semaphore(4)

        async def _upload_one(part: dict[str, Any]) -> None:
            async with sem:
                self.metrics.enter("aggregate_sink")
                try:
                    await self.clients.objectstore_put_bytes(
                        part["object_key"],
                        part["body"],
                        content_type="application/x-ndjson",
                        sha256=part["sha256"],
                    )
                    await asyncio.get_running_loop().run_in_executor(
                        self.db_pool, self.storage.mark_clean_part_uploaded, job_id, part["part_seq"]
                    )
                    self.metrics.exit("aggregate_sink", processed=part["record_count"])
                except Exception:
                    self.metrics.exit("aggregate_sink", processed=0)
                    raise

        await asyncio.gather(*(_upload_one(p) for p in parts))

    async def flush_unpublished_dlq(self, job_id: str) -> None:
        loop = asyncio.get_running_loop()
        topic = f"dlq:{job_id}"
        sem = asyncio.Semaphore(4)

        while True:
            items = await loop.run_in_executor(self.db_pool, self.storage.get_unpublished_dlq, job_id, 200)
            if not items:
                break

            published_ids: list[str] = []

            async def _pub(entry: dict[str, Any]) -> None:
                async with sem:
                    await self.clients.broker_publish_reliable(
                        topic,
                        entry,
                        idem_key=f"dlq:{job_id}:{entry['dlq_id']}",
                    )
                    published_ids.append(entry["dlq_id"])

            results = await asyncio.gather(*(_pub(e) for e in items), return_exceptions=True)
            if published_ids:
                await loop.run_in_executor(self.db_pool, self.storage.mark_dlq_published, job_id, published_ids)
            for res in results:
                if isinstance(res, Exception):
                    raise res

    async def flush_summary_object(self, job_id: str) -> None:
        loop = asyncio.get_running_loop()
        async with self._get_summary_lock(job_id):
            built = await loop.run_in_executor(
                self.db_pool, lambda: self.storage.build_summary_with_rev(job_id, degraded_cache=False)
            )
            if built is None:
                return
            summary, _rev = built
            body = json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8")
            sha256 = hashlib.sha256(body).hexdigest()
            await self.clients.objectstore_put_bytes(
                f"jobs/{job_id}/summary.json",
                body,
                content_type="application/json",
                sha256=sha256,
            )
            await loop.run_in_executor(self.db_pool, self.storage.mark_summary_dirty, job_id, False)

    async def _process_source(self, job_id: str, job_tenant_id: str, src_row: dict[str, Any]) -> None:
        loop = asyncio.get_running_loop()
        reader = _SourceBatchReader(
            job_id=job_id,
            job_tenant_id=job_tenant_id,
            abs_path=src_row["abs_path"],
            rel_name=src_row["rel_name"],
            kind=src_row["kind"],
            byte_offset=int(src_row["byte_offset"]),
            line_offset=int(src_row["line_offset"]),
        )
        source_idx = int(src_row["source_idx"])
        self.metrics.enter("ingest")
        try:
            await loop.run_in_executor(self.parse_pool, reader.open)
            while True:
                self.metrics.enter("parse")
                try:
                    batch = await loop.run_in_executor(self.parse_pool, reader.read_batch)
                except Exception:
                    self.metrics.exit("parse", processed=0)
                    raise
                self.metrics.exit("parse", processed=batch["records_seen"])

                has_stats = any(v > 0 for v in batch["stats_delta"].values())
                if batch["records_seen"] == 0 and not has_stats and not batch["eof"]:
                    continue

                self.metrics.enter("clean_dedup")
                try:
                    commit_res = await loop.run_in_executor(
                        self.db_pool,
                        lambda b=batch: self.storage.commit_source_batch(
                            job_id=job_id,
                            source_idx=source_idx,
                            next_byte_offset=b["byte_offset"],
                            next_line_offset=b["line_offset"],
                            source_completed=b["eof"],
                            frame_stats_delta=b["stats_delta"],
                            cleaned_records=b["cleaned"],
                            dlq_items=b["dlq_items"],
                        ),
                    )
                except Exception:
                    self.metrics.exit("clean_dedup", processed=0)
                    raise
                self.metrics.exit("clean_dedup", processed=batch["records_seen"])

                await self._on_job_rev_updated(job_id, commit_res["old_rev"], commit_res["new_rev"])

                # 提交后立即异步刷出该分片，防止待上传 blob 堆积占用磁盘与 SQLite 页面
                if commit_res["pending_part"] is not None:
                    await self.flush_pending_parts(job_id)

                if batch["dlq_items"]:
                    await self.flush_unpublished_dlq(job_id)

                if batch["eof"]:
                    break
            self.metrics.exit("ingest", processed=1)
        except Exception:
            self.metrics.exit("ingest", processed=0)
            raise
        finally:
            await loop.run_in_executor(self.parse_pool, reader.close)

    async def execute_job(self, job_id: str, max_concurrency: int) -> None:
        """执行或增量恢复指定作业（含历史未上传分片、未发布 DLQ 与脏 summary 自愈）。"""
        loop = asyncio.get_running_loop()
        info = await loop.run_in_executor(self.db_pool, self.storage.get_job_with_rev, job_id)
        if info is None:
            return
        job_dict, _ = info
        current_status = job_dict["status"]
        job_tenant_id = str(job_dict.get("tenant_id", "default"))

        # 若作业已完成但崩溃前残留了未上传分片 / 未发布 DLQ / 脏 summary，直接补刷而不改回 running
        if current_status == "completed":
            await self.flush_pending_parts(job_id)
            await self.flush_unpublished_dlq(job_id)
            await self.flush_summary_object(job_id)
            return

        old_rev, new_rev = await loop.run_in_executor(
            self.db_pool, lambda: self.storage.set_job_status(job_id, "running", error_message=None)
        )
        await self._on_job_rev_updated(job_id, old_rev, new_rev)

        try:
            # 1) 优先补刷重启前已提交事务但尚未确认落盘的分片与死信
            await self.flush_pending_parts(job_id)
            await self.flush_unpublished_dlq(job_id)

            # 2) 增量处理所有尚未 completed 的源文件分片
            sources = await loop.run_in_executor(self.db_pool, self.storage.get_job_sources, job_id)
            pending_sources = [s for s in sources if int(s["completed"]) == 0]
            if pending_sources:
                file_sem = asyncio.Semaphore(max(1, min(max_concurrency, 16)))

                async def _run_one(src_row: dict[str, Any]) -> None:
                    async with file_sem:
                        await self._process_source(job_id, job_tenant_id, src_row)

                await asyncio.gather(*(_run_one(s) for s in pending_sources))

            # 3) 终局兜底补刷分片与死信，先标记 completed（保持 summary_dirty=1），再一次性落盘最终 summary.json
            await self.flush_pending_parts(job_id)
            await self.flush_unpublished_dlq(job_id)

            old_rev, new_rev = await loop.run_in_executor(
                self.db_pool,
                lambda: self.storage.set_job_status(job_id, "completed", error_message=None, completed=True),
            )
            await self._on_job_rev_updated(job_id, old_rev, new_rev)
            await self.flush_summary_object(job_id)
        except Exception as exc:
            old_rev, new_rev = await loop.run_in_executor(
                self.db_pool,
                lambda: self.storage.set_job_status(job_id, "failed", error_message=f"{type(exc).__name__}: {exc}"),
            )
            await self._on_job_rev_updated(job_id, old_rev, new_rev)
            raise
