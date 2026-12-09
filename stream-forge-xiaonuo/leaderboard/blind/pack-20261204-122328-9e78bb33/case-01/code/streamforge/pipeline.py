# -*- coding: utf-8 -*-
"""模块二：大规模数据清洗、标准化、幂等去重、断点续传与异步任务流水线（Stage 2：多租户记录归属与隔离）。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from streamforge.clients import DownstreamClients
from streamforge.parser import (
    expand_sources,
    is_valid_tenant_id,
    iter_binary_frames_with_cursor,
    iter_text_records_with_cursor,
)
from streamforge.storage import HubStore, JobStore, utc_now_iso

_NUMERIC_STR_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_COMMA_NUMBER_RE = re.compile(r"^[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?$")

_LEVEL_MAP: dict[str, str] = {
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

BATCH_RECORD_LIMIT = 2000


def _pick_alias(raw: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    for k in aliases:
        if k in raw and raw[k] is not None:
            v = raw[k]
            if isinstance(v, str) and v.strip() == "":
                continue
            return v
    for k in aliases:
        if k in raw:
            return raw[k]
    return None


def _normalize_timestamp(raw_ts: Any) -> str | None:
    if raw_ts is None or isinstance(raw_ts, (bool, list, dict)):
        return None

    dt: datetime | None = None
    if isinstance(raw_ts, (int, float)):
        if not math.isfinite(raw_ts):
            return None
        num = float(raw_ts)
        if num > 1e11:
            num = num / 1000.0
        try:
            dt = datetime.fromtimestamp(num, tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        if _NUMERIC_STR_RE.match(s):
            try:
                num = float(s)
                if not math.isfinite(num):
                    return None
                if num > 1e11:
                    num = num / 1000.0
                dt = datetime.fromtimestamp(num, tz=timezone.utc)
            except (ValueError, OSError, OverflowError):
                return None
        elif "/" in s:
            for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M:%S.%f", "%Y/%m/%dT%H:%M:%S", "%Y/%m/%dT%H:%M:%S.%f"):
                try:
                    dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue
            if dt is None:
                return None
        else:
            if ":" not in s:
                return None
            try:
                iso_s = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
                parsed = datetime.fromisoformat(iso_s)
                if parsed.tzinfo is None:
                    dt = parsed.replace(tzinfo=timezone.utc)
                else:
                    dt = parsed.astimezone(timezone.utc)
            except ValueError:
                return None
    else:
        return None

    if dt is None or not (2000 <= dt.year <= 2100):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_numeric_value(raw_val: Any) -> float | None:
    if raw_val is None or isinstance(raw_val, (bool, list, dict)):
        return None
    if isinstance(raw_val, (int, float)):
        if not math.isfinite(raw_val):
            return None
        return float(raw_val)
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return None
        if "," in s:
            if not _COMMA_NUMBER_RE.match(s):
                return None
            s = s.replace(",", "")
        try:
            v = float(s)
        except ValueError:
            return None
        if not math.isfinite(v):
            return None
        return v
    return None


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """按 CONTRACT.md §2.1 执行字段归一、时间标准化、单位换算与合法性校验。"""
    if not isinstance(raw_record, dict):
        return None, "ERR_BAD_PAYLOAD", "raw_record must be a JSON/KV object"

    # 1. event_id
    raw_eid = _pick_alias(raw_record, ("event_id", "id"))
    if not isinstance(raw_eid, str) or not raw_eid.strip():
        return None, "ERR_MISSING_EVENT_ID", "Missing or empty event_id"
    event_id = raw_eid.strip()

    # 2. device_id
    raw_dev = _pick_alias(raw_record, ("device_id", "device", "dev_id"))
    if not isinstance(raw_dev, str) or not raw_dev.strip():
        return None, "ERR_MISSING_DEVICE", "Missing or empty device_id"
    device_id = raw_dev.strip().upper()

    # 3. ts
    raw_ts = _pick_alias(raw_record, ("ts", "timestamp", "time"))
    ts_norm = _normalize_timestamp(raw_ts)
    if ts_norm is None:
        return None, "ERR_INVALID_TS", f"Invalid or out-of-range timestamp: {raw_ts!r}"

    # 4. metric
    raw_metric = _pick_alias(raw_record, ("metric", "name"))
    if not isinstance(raw_metric, str) or not raw_metric.strip():
        return None, "ERR_MISSING_METRIC", "Missing or empty metric"
    metric = raw_metric.strip().lower()

    # 5. value & unit
    raw_val = _pick_alias(raw_record, ("value", "val"))
    val = _parse_numeric_value(raw_val)
    if val is None or abs(val) > 1e9:
        return None, "ERR_INVALID_VALUE", f"Invalid or out-of-range numeric value: {raw_val!r}"

    raw_unit = raw_record.get("unit")
    if raw_unit is None:
        unit = ""
    elif isinstance(raw_unit, str):
        unit = raw_unit.strip()
    elif isinstance(raw_unit, (bool, list, dict)):
        unit = ""
    else:
        unit = str(raw_unit).strip()

    u_low = unit.lower()
    if metric == "temp":
        if u_low in ("f", "fahrenheit"):
            val = round((val - 32.0) * 5.0 / 9.0, 4)
            unit = "C"
        elif u_low in ("c", "celsius"):
            val = round(val, 4)
            unit = "C"
        else:
            val = round(val, 4)
        if not (-100.0 <= val <= 300.0):
            return None, "ERR_INVALID_VALUE", f"Temperature out of range [-100, 300] C: {val}"
    elif metric == "latency_ms":
        if u_low in ("s", "sec"):
            val = round(val * 1000.0, 4)
            unit = "ms"
        elif u_low == "ms":
            val = round(val, 4)
            unit = "ms"
        else:
            val = round(val, 4)
    elif metric == "voltage":
        if u_low == "mv":
            val = round(val / 1000.0, 4)
            unit = "V"
        elif u_low == "v":
            val = round(val, 4)
            unit = "V"
        else:
            val = round(val, 4)
    else:
        if u_low in ("c", "celsius"):
            unit = "C"
        val = round(val, 4)

    if abs(val) > 1e9:
        return None, "ERR_INVALID_VALUE", f"Converted value exceeds 1e9: {val}"
    if val == 0.0:
        val = 0.0

    # 6. level
    raw_lvl = _pick_alias(raw_record, ("level", "severity", "lvl"))
    if raw_lvl is None or (isinstance(raw_lvl, str) and raw_lvl.strip() == ""):
        level = "INFO"
    elif isinstance(raw_lvl, str):
        mapped = _LEVEL_MAP.get(raw_lvl.strip().upper())
        if mapped is None:
            return None, "ERR_INVALID_LEVEL", f"Unsupported log level: {raw_lvl!r}"
        level = mapped
    else:
        return None, "ERR_INVALID_LEVEL", f"Invalid log level type: {raw_lvl!r}"

    # 7. region
    raw_reg = _pick_alias(raw_record, ("region", "zone"))
    if isinstance(raw_reg, str) and raw_reg.strip():
        region = raw_reg.strip()
    elif raw_reg is not None and not isinstance(raw_reg, (str, bool, list, dict)) and str(raw_reg).strip():
        region = str(raw_reg).strip()
    else:
        region = "UNKNOWN"

    return (
        {
            "event_id": event_id,
            "device_id": device_id,
            "ts": ts_norm,
            "metric": metric,
            "value": val,
            "unit": unit,
            "level": level,
            "region": region,
        },
        None,
        None,
    )


def resolve_record_tenant(
    *,
    protocol_version: int | None,
    frame_tenant_id: str | None,
    raw_record: dict[str, Any] | None,
    job_tenant_id: str,
) -> str:
    """按 CONTRACT_STAGE2.md §1.1 规则确定洁净记录的 tenant_id：
    1. SFB2 帧优先采用帧扩展头中的 tenant_id；
    2. SFB1 或文本记录若原始字典含合法 tenant_id 则沿用；
    3. 否则归属所属作业的 tenant_id。
    """
    if protocol_version == 2 and frame_tenant_id and is_valid_tenant_id(frame_tenant_id):
        return frame_tenant_id
    if isinstance(raw_record, dict):
        cand = raw_record.get("tenant_id")
        if isinstance(cand, str) and is_valid_tenant_id(cand.strip()):
            return cand.strip()
    return job_tenant_id


def make_dlq_id(job_id: str, source_file: str, source_offset: int, error_code: str) -> str:
    seed = f"{job_id}|{source_file}|{source_offset}|{error_code}".encode("utf-8")
    return f"dlq-{hashlib.sha256(seed).hexdigest()[:24]}"


class StageMetrics:
    def __init__(self) -> None:
        self._data: dict[str, dict[str, int]] = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    def enter(self, stage: str, count: int = 1) -> None:
        self._data[stage]["inflight"] += count

    def leave(self, stage: str, in_count: int = 1, processed_delta: int = 0) -> None:
        self._data[stage]["inflight"] = max(0, self._data[stage]["inflight"] - in_count)
        self._data[stage]["processed"] += processed_delta

    def snapshot(self) -> dict[str, dict[str, int]]:
        return {k: dict(v) for k, v in self._data.items()}


class _SourceBatchReader:
    """在工作线程中迭代单文件的解析+初洗微批（支持 SFB1/SFB2/混合日志）。"""

    def __init__(
        self,
        *,
        job_id: str,
        job_tenant_id: str,
        source_label: str,
        file_path: Path,
        kind: str,
        start_offset: int,
        start_line_no: int,
        batch_limit: int = BATCH_RECORD_LIMIT,
    ) -> None:
        self.job_id = job_id
        self.job_tenant_id = job_tenant_id
        self.source_label = source_label
        self.file_path = file_path
        self.kind = kind
        self.batch_limit = batch_limit
        self.stats: dict[str, int] = {
            "total_frames": 0,
            "control_frames": 0,
            "corrupt_frames": 0,
            "data_frames": 0,
            "total_lines": 0,
            "encoding_fallbacks": 0,
            "blank_or_comment_lines": 0,
            "parse_errors": 0,
        }
        self._prev_stats = dict(self.stats)
        self._last_offset = start_offset
        self._last_line_no = start_line_no
        self._exhausted = False
        if kind == "binary":
            self._iter = iter_binary_frames_with_cursor(
                file_path, stats=self.stats, start_offset=start_offset
            )
        else:
            self._iter = iter_text_records_with_cursor(
                file_path, stats=self.stats, start_offset=start_offset, start_line_no=start_line_no
            )

    def next_batch(self) -> dict[str, Any] | None:
        if self._exhausted:
            return None

        cleaned_candidates: list[dict[str, Any]] = []
        dlq_items: list[dict[str, Any]] = []
        raw_count = 0
        now_iso = utc_now_iso()

        while raw_count < self.batch_limit:
            try:
                item = next(self._iter)
            except StopIteration:
                self._exhausted = True
                break

            raw_count += 1
            if self.kind == "binary":
                rec, next_off = item
                self._last_offset = next_off
            else:
                rec, next_off, line_no = item
                self._last_offset = next_off
                self._last_line_no = line_no

            parse_err = rec.get("parse_error")
            src_offset = int(rec["source_offset"])
            proto_ver = rec.get("protocol_version")
            frame_tid = rec.get("tenant_id") if proto_ver == 2 else None

            if parse_err is not None or rec.get("raw_record") is None:
                err_code = parse_err or "ERR_BAD_PAYLOAD"
                dlq_items.append(
                    {
                        "dlq_id": make_dlq_id(self.job_id, self.source_label, src_offset, err_code),
                        "job_id": self.job_id,
                        "stage": "parse",
                        "error_code": err_code,
                        "error_message": f"Parse stage error: {err_code}",
                        "source_file": self.source_label,
                        "source_offset": src_offset,
                        "raw_payload": rec.get("raw_payload", "")[:1024],
                        "raw_record": rec.get("raw_record") or {},
                        "created_at": now_iso,
                        "record_tenant_id": frame_tid,
                    }
                )
            else:
                raw_obj = rec["raw_record"]
                norm, clean_err, clean_msg = clean_record(raw_obj)
                if clean_err is not None or norm is None:
                    ecode = clean_err or "ERR_INVALID_VALUE"
                    dlq_items.append(
                        {
                            "dlq_id": make_dlq_id(self.job_id, self.source_label, src_offset, ecode),
                            "job_id": self.job_id,
                            "stage": "clean",
                            "error_code": ecode,
                            "error_message": clean_msg or f"Validation error: {ecode}",
                            "source_file": self.source_label,
                            "source_offset": src_offset,
                            "raw_payload": rec.get("raw_payload", "")[:1024],
                            "raw_record": raw_obj,
                            "created_at": now_iso,
                            "record_tenant_id": frame_tid,
                        }
                    )
                else:
                    norm["tenant_id"] = resolve_record_tenant(
                        protocol_version=proto_ver,
                        frame_tenant_id=frame_tid,
                        raw_record=raw_obj,
                        job_tenant_id=self.job_tenant_id,
                    )
                    cleaned_candidates.append(norm)

        stats_delta = {
            k: self.stats[k] - self._prev_stats[k]
            for k in ("total_frames", "control_frames", "corrupt_frames", "encoding_fallbacks")
        }
        self._prev_stats = dict(self.stats)

        if self._exhausted and raw_count == 0 and not any(stats_delta.values()):
            return {
                "raw_count": 0,
                "cleaned_candidates": [],
                "dlq_items": [],
                "stats_delta": stats_delta,
                "next_offset": self._last_offset,
                "next_line_no": self._last_line_no,
                "is_eof": True,
            }

        return {
            "raw_count": raw_count,
            "cleaned_candidates": cleaned_candidates,
            "dlq_items": dlq_items,
            "stats_delta": stats_delta,
            "next_offset": self._last_offset,
            "next_line_no": self._last_line_no,
            "is_eof": self._exhausted,
        }

    def close(self) -> None:
        close_fn = getattr(self._iter, "close", None)
        if callable(close_fn):
            close_fn()


class PipelineEngine:
    """多阶段异步流水线执行器（支持断点续传、受控并发、多租户隔离与并发安全死信重放）。"""

    def __init__(
        self,
        *,
        hub_store: HubStore,
        clients: DownstreamClients,
        bucket: str,
        worker_threads: int = 8,
    ) -> None:
        self.hub_store = hub_store
        self.clients = clients
        self.bucket = bucket
        self.stage_metrics = StageMetrics()
        self._executor = ThreadPoolExecutor(max_workers=max(4, worker_threads), thread_name_prefix="sf-worker")
        self._job_locks: dict[str, asyncio.Lock] = {}
        self._job_stores: dict[str, JobStore] = {}

    def get_job_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._job_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._job_locks[job_id] = lock
        return lock

    def open_job_store(self, job_id: str) -> JobStore:
        js = self._job_stores.get(job_id)
        if js is None:
            js = JobStore(self.hub_store.job_db_path(job_id), job_id)
            self._job_stores[job_id] = js
        return js

    def close(self) -> None:
        for js in list(self._job_stores.values()):
            try:
                js.close()
            except Exception:
                pass
        self._job_stores.clear()
        self._executor.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def clean_object_prefix(job_id: str) -> str:
        return f"jobs/{job_id}/clean"

    @staticmethod
    def summary_object_key(job_id: str) -> str:
        return f"jobs/{job_id}/summary.json"

    @staticmethod
    def dlq_topic(job_id: str) -> str:
        return f"dlq:{job_id}"

    async def _run_in_worker(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, lambda: fn(*args, **kwargs))

    async def _flush_pending_sinks(self, job_store: JobStore) -> None:
        pending = await self._run_in_worker(job_store.get_pending_sinks)
        for item in pending:
            self.stage_metrics.enter("aggregate_sink", 1)
            try:
                await self.clients.objectstore_put(
                    bucket=self.bucket,
                    key=item["object_key"],
                    data=item["payload"],
                    content_type="application/x-ndjson",
                    idempotency_key=f"put:{self.bucket}:{item['object_key']}:{item['sha256']}",
                )
                await self._run_in_worker(job_store.delete_pending_sink, item["part_seq"])
            finally:
                self.stage_metrics.leave("aggregate_sink", 1, 1)

    async def _flush_unpublished_dlqs(self, job_id: str, job_store: JobStore) -> None:
        topic = self.dlq_topic(job_id)
        while True:
            unpub = await self._run_in_worker(job_store.get_unpublished_dlqs, 256)
            if not unpub:
                break
            # 限制单作业死信并发发送配额为 8，防止单一毒丸租户耗尽全局连接池拖垮健康租户
            sem = asyncio.Semaphore(8)
            published_ids: list[str] = []

            async def _pub_one(dlq_obj: dict[str, Any]) -> None:
                async with sem:
                    await self.clients.broker_publish(
                        topic=topic,
                        payload=dlq_obj,
                        idempotency_key=f"dlq:{job_id}:{dlq_obj['dlq_id']}",
                        fail_fast_on_429=False,
                    )
                    published_ids.append(dlq_obj["dlq_id"])

            await asyncio.gather(*(_pub_one(d) for d in unpub))
            await self._run_in_worker(job_store.mark_dlqs_published, published_ids)
            await asyncio.sleep(0)

    def build_summary_dict(
        self,
        job_id: str,
        tenant_id: str,
        status: str,
        counters: dict[str, int],
        aggregates: dict[str, dict[str, Any]],
        degraded_cache: bool = False,
    ) -> dict[str, Any]:
        total_rec = int(counters["total_records"])
        valid_rec = int(counters["valid_records"])
        dup_rec = int(counters["duplicate_records"])
        dlq_rec = int(counters["dlq_records"])
        return {
            "job_id": job_id,
            "tenant_id": tenant_id,
            "status": status,
            "conservation": {
                "total_records": total_rec,
                "valid_records": valid_rec,
                "duplicate_records": dup_rec,
                "dlq_records": dlq_rec,
                "balanced": total_rec == (valid_rec + dup_rec + dlq_rec),
            },
            "aggregates": aggregates,
            "degraded_cache": degraded_cache,
        }

    async def _upload_summary_json(
        self, job_id: str, tenant_id: str, status: str, job_store: JobStore
    ) -> None:
        counters = await self._run_in_worker(job_store.get_counters)
        aggregates = await self._run_in_worker(job_store.get_aggregates_dict)
        summary_obj = self.build_summary_dict(
            job_id, tenant_id, status, counters, aggregates, degraded_cache=False
        )
        body = json.dumps(summary_obj, ensure_ascii=False, indent=2).encode("utf-8")
        await self.clients.objectstore_put(
            bucket=self.bucket,
            key=self.summary_object_key(job_id),
            data=body,
            content_type="application/json",
        )

    async def execute_job(self, job_id: str) -> None:
        job_dict, _ = await self._run_in_worker(self.hub_store.get_job_with_version, job_id)
        if job_dict is None or job_dict["status"] == "completed":
            return

        job_tenant_id = job_dict.get("tenant_id") or "default"
        job_store = self.open_job_store(job_id)
        await self._run_in_worker(self.hub_store.set_job_status, job_id, "running", None)

        job_lock = self.get_job_lock(job_id)
        async with job_lock:
            await self._flush_pending_sinks(job_store)
            await self._flush_unpublished_dlqs(job_id, job_store)
            recovered_counters = await self._run_in_worker(job_store.get_counters)
            await self._run_in_worker(
                self.hub_store.sync_job_counters,
                job_id,
                total_frames=recovered_counters["total_frames"],
                control_frames=recovered_counters["control_frames"],
                corrupt_frames=recovered_counters["corrupt_frames"],
                encoding_fallbacks=recovered_counters["encoding_fallbacks"],
                total_records=recovered_counters["total_records"],
                valid_records=recovered_counters["valid_records"],
                duplicate_records=recovered_counters["duplicate_records"],
                dlq_records=recovered_counters["dlq_records"],
            )

        sources = job_dict["sources"]
        expanded = await self._run_in_worker(expand_sources, sources)
        queue_cap = max(2, min(8, int(job_dict.get("max_concurrency", 4)) * 2))
        batch_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=queue_cap)
        producer_err: list[BaseException] = []

        async def _producer() -> None:
            try:
                for source_label, file_path, kind in expanded:
                    byte_off, line_no, is_done = await self._run_in_worker(
                        job_store.get_source_checkpoint, source_label
                    )
                    if is_done:
                        continue
                    self.stage_metrics.enter("ingest", 1)
                    reader = await self._run_in_worker(
                        lambda lbl=source_label, fp=file_path, kd=kind, bo=byte_off, ln=line_no: _SourceBatchReader(
                            job_id=job_id,
                            job_tenant_id=job_tenant_id,
                            source_label=lbl,
                            file_path=fp,
                            kind=kd,
                            start_offset=bo,
                            start_line_no=ln,
                        )
                    )
                    try:
                        while True:
                            self.stage_metrics.enter("parse", 1)
                            try:
                                batch = await self._run_in_worker(reader.next_batch)
                            finally:
                                self.stage_metrics.leave("parse", 1, 0)
                            if batch is None:
                                break
                            rc = int(batch["raw_count"])
                            if rc > 0:
                                self.stage_metrics.leave("parse", 0, rc)
                            batch["source_label"] = source_label
                            await batch_queue.put(batch)
                            if batch["is_eof"]:
                                break
                    finally:
                        await self._run_in_worker(reader.close)
                        self.stage_metrics.leave("ingest", 1, 1)
            except BaseException as exc:
                producer_err.append(exc)
            finally:
                await batch_queue.put(None)

        prod_task = asyncio.create_task(_producer())
        try:
            while True:
                batch = await batch_queue.get()
                if batch is None:
                    break
                raw_cnt = int(batch["raw_count"])
                self.stage_metrics.enter("clean_dedup", 1)
                try:
                    async with job_lock:
                        _pending_sink, counters = await self._run_in_worker(
                            lambda b=batch: job_store.commit_ingest_batch(
                                object_prefix=self.clean_object_prefix(job_id),
                                cleaned_candidates=b["cleaned_candidates"],
                                dlq_items=b["dlq_items"],
                                stats_delta=b["stats_delta"],
                                checkpoint=(
                                    b["source_label"],
                                    b["next_offset"],
                                    b["next_line_no"],
                                    b["is_eof"],
                                ),
                            )
                        )
                        await self._flush_pending_sinks(job_store)
                        if batch["dlq_items"]:
                            await self._flush_unpublished_dlqs(job_id, job_store)
                        await self._run_in_worker(
                            self.hub_store.sync_job_counters,
                            job_id,
                            total_frames=counters["total_frames"],
                            control_frames=counters["control_frames"],
                            corrupt_frames=counters["corrupt_frames"],
                            encoding_fallbacks=counters["encoding_fallbacks"],
                            total_records=counters["total_records"],
                            valid_records=counters["valid_records"],
                            duplicate_records=counters["duplicate_records"],
                            dlq_records=counters["dlq_records"],
                        )
                finally:
                    self.stage_metrics.leave("clean_dedup", 1, raw_cnt)
                await asyncio.sleep(0)

            await prod_task
            if producer_err:
                raise producer_err[0]

            async with job_lock:
                await self._flush_pending_sinks(job_store)
                await self._flush_unpublished_dlqs(job_id, job_store)
                await self._upload_summary_json(job_id, job_tenant_id, "completed", job_store)
                await self._run_in_worker(self.hub_store.set_job_status, job_id, "completed", None)
        except asyncio.CancelledError:
            prod_task.cancel()
            raise
        except Exception as exc:
            prod_task.cancel()
            await self._run_in_worker(self.hub_store.set_job_status, job_id, "failed", str(exc))
            raise

    async def replay_dlq(
        self,
        job_id: str,
        *,
        job_tenant_id: str,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        dry_run: bool = False,
        override_fixes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        job_lock = self.get_job_lock(job_id)
        async with job_lock:
            job_dict, _ = await self._run_in_worker(self.hub_store.get_job_with_version, job_id)
            if job_dict is None:
                raise KeyError(job_id)
            job_store = self.open_job_store(job_id)
            candidates = await self._run_in_worker(
                lambda: job_store.select_dlq_for_replay(
                    error_code=error_code,
                    stage=stage,
                    dlq_ids=dlq_ids,
                )
            )

            matched = len(candidates)
            skipped_already = 0
            resolved_pairs: list[tuple[str, dict[str, Any]]] = []
            failed_ids: list[str] = []

            for item in candidates:
                if item["replayed"]:
                    skipped_already += 1
                    continue
                base_rec = dict(item["raw_record"] or {})
                if override_fixes:
                    base_rec.update(override_fixes)
                norm, err_code, _err_msg = clean_record(base_rec)
                if err_code is None and norm is not None:
                    saved_frame_tid = item.get("_record_tenant_id")
                    norm["tenant_id"] = resolve_record_tenant(
                        protocol_version=2 if saved_frame_tid else None,
                        frame_tenant_id=saved_frame_tid,
                        raw_record=base_rec,
                        job_tenant_id=job_tenant_id,
                    )
                    resolved_pairs.append((item["dlq_id"], norm))
                else:
                    failed_ids.append(item["dlq_id"])

            replayed_cnt = len(resolved_pairs) + len(failed_ids)
            resolved_cnt = len(resolved_pairs)
            still_failed_cnt = len(failed_ids)

            if not dry_run and replayed_cnt > 0:
                _pending_sink, counters = await self._run_in_worker(
                    lambda: job_store.apply_dlq_replay_tx(
                        object_prefix=self.clean_object_prefix(job_id),
                        resolved_items=resolved_pairs,
                        failed_dlq_ids=failed_ids,
                    )
                )
                await self._flush_pending_sinks(job_store)
                await self._run_in_worker(
                    self.hub_store.sync_job_counters,
                    job_id,
                    total_frames=counters["total_frames"],
                    control_frames=counters["control_frames"],
                    corrupt_frames=counters["corrupt_frames"],
                    encoding_fallbacks=counters["encoding_fallbacks"],
                    total_records=counters["total_records"],
                    valid_records=counters["valid_records"],
                    duplicate_records=counters["duplicate_records"],
                    dlq_records=counters["dlq_records"],
                )
                latest_job, _ = await self._run_in_worker(self.hub_store.get_job_with_version, job_id)
                cur_status = latest_job["status"] if latest_job else "completed"
                if cur_status == "completed" or resolved_cnt > 0:
                    await self._upload_summary_json(job_id, job_tenant_id, cur_status, job_store)

            return {
                "job_id": job_id,
                "matched": matched,
                "replayed": replayed_cnt,
                "resolved": resolved_cnt,
                "still_failed": still_failed_cnt,
                "skipped_already_replayed": skipped_already,
                "dry_run": bool(dry_run),
            }
