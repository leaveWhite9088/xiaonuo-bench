# -*- coding: utf-8 -*-
"""模块二：大规模数据清洗、幂等去重、优先级抢占调度与多阶段异步任务流水线（Stage 2）。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import itertools
import json
import math
from pathlib import Path
import re
from typing import Any

from streamforge.clients import DownstreamClients
from streamforge.parser import (
    expand_sources,
    is_valid_tenant_id,
    iter_binary_stream_events,
    iter_text_stream_events,
    parse_kv_line,
)
from streamforge.storage import StateStore, utc_now_iso

_NUMERIC_TS_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_THOUSANDS_RE = re.compile(r"^[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?$")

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

PRIORITY_RANK: dict[str, int] = {
    "high": 0,
    "normal": 1,
    "low": 2,
}

BATCH_RECORD_SIZE = 1000


def _pick_alias(raw: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in raw and raw[k] is not None:
            return raw[k]
    return None


def _normalize_timestamp(raw_ts: Any) -> str | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None

    dt: datetime | None = None
    if isinstance(raw_ts, (int, float)):
        v = float(raw_ts)
        if math.isnan(v) or math.isinf(v):
            return None
        if v > 1e11:
            v /= 1000.0
        try:
            dt = datetime.fromtimestamp(v, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        if _NUMERIC_TS_RE.match(s):
            try:
                v = float(s)
                if math.isnan(v) or math.isinf(v):
                    return None
                if v > 1e11:
                    v /= 1000.0
                dt = datetime.fromtimestamp(v, tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                return None
        elif "/" in s:
            for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M:%S.%f", "%Y/%m/%dT%H:%M:%S"):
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
    if raw_val is None or isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, (int, float)):
        v = float(raw_val)
    elif isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return None
        if "," in s:
            if not _THOUSANDS_RE.match(s):
                return None
            s = s.replace(",", "")
        try:
            v = float(s)
        except ValueError:
            return None
    else:
        return None

    if math.isnan(v) or math.isinf(v) or abs(v) > 1e9:
        return None
    return v


def _resolve_record_tenant_id(
    raw_record: dict[str, Any],
    default_tenant_id: str | None,
    frame_tenant_id: str | None,
    protocol_version: int | None,
) -> str | None:
    if protocol_version == 2 and frame_tenant_id and is_valid_tenant_id(frame_tenant_id):
        return frame_tenant_id
    raw_tid = raw_record.get("tenant_id")
    if isinstance(raw_tid, str):
        cand = raw_tid.strip()
        if is_valid_tenant_id(cand):
            return cand
    if default_tenant_id and is_valid_tenant_id(default_tenant_id):
        return default_tenant_id
    return None


def clean_record(
    raw_record: dict[str, Any],
    *,
    default_tenant_id: str | None = None,
    frame_tenant_id: str | None = None,
    protocol_version: int | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """按 CONTRACT.md 与 CONTRACT_STAGE2.md 执行字段标准化、单位换算、范围校验与租户归属解析。"""
    if not isinstance(raw_record, dict):
        return None, "ERR_BAD_PAYLOAD", "Record payload must be a JSON/KV object"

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
    ts = _normalize_timestamp(raw_ts)
    if ts is None:
        return None, "ERR_INVALID_TS", f"Invalid or out-of-range timestamp: {raw_ts!r}"

    # 4. metric
    raw_metric = _pick_alias(raw_record, ("metric", "name"))
    if not isinstance(raw_metric, str) or not raw_metric.strip():
        return None, "ERR_MISSING_METRIC", "Missing or empty metric"
    metric = raw_metric.strip().lower()

    # 5. value & unit
    raw_val = _pick_alias(raw_record, ("value", "val"))
    val = _parse_numeric_value(raw_val)
    if val is None:
        return None, "ERR_INVALID_VALUE", f"Invalid numeric value: {raw_val!r}"

    raw_unit = _pick_alias(raw_record, ("unit",))
    if raw_unit is None:
        unit = ""
    elif isinstance(raw_unit, str):
        unit = raw_unit.strip()
    else:
        unit = str(raw_unit).strip()

    u_low = unit.lower()
    if metric == "temp":
        if u_low in ("f", "fahrenheit"):
            val = (val - 32.0) * 5.0 / 9.0
            unit = "C"
        elif u_low in ("c", "celsius"):
            unit = "C"
    elif u_low in ("c", "celsius"):
        unit = "C"
    elif metric == "latency_ms":
        if u_low in ("s", "sec"):
            val = val * 1000.0
            unit = "ms"
        elif u_low == "ms":
            unit = "ms"
    elif metric == "voltage":
        if u_low == "mv":
            val = val / 1000.0
            unit = "V"
        elif u_low == "v":
            unit = "V"

    val = round(val, 4)
    if val == 0.0:
        val = 0.0

    if metric == "temp" and not (-100.0 <= val <= 300.0):
        return None, "ERR_INVALID_VALUE", f"Temperature out of [-100, 300] Celsius range: {val}"

    # 6. level
    raw_lvl = _pick_alias(raw_record, ("level", "severity", "lvl"))
    if raw_lvl is None or (isinstance(raw_lvl, str) and not raw_lvl.strip()):
        level = "INFO"
    elif not isinstance(raw_lvl, str):
        return None, "ERR_INVALID_LEVEL", f"Invalid log level type: {raw_lvl!r}"
    else:
        mapped = _LEVEL_MAP.get(raw_lvl.strip().upper())
        if mapped is None:
            return None, "ERR_INVALID_LEVEL", f"Unknown log level: {raw_lvl!r}"
        level = mapped

    # 7. region
    raw_reg = _pick_alias(raw_record, ("region", "zone"))
    if raw_reg is None:
        region = "UNKNOWN"
    elif isinstance(raw_reg, str):
        region = raw_reg.strip() or "UNKNOWN"
    else:
        region = str(raw_reg).strip() or "UNKNOWN"

    normalized: dict[str, Any] = {
        "event_id": event_id,
        "device_id": device_id,
        "ts": ts,
        "metric": metric,
        "value": val,
        "unit": unit,
        "level": level,
        "region": region,
    }

    resolved_tid = _resolve_record_tenant_id(
        raw_record, default_tenant_id, frame_tenant_id, protocol_version
    )
    if resolved_tid is not None:
        normalized["tenant_id"] = resolved_tid

    return normalized, None, None


def make_dlq_id(
    job_id: str,
    source_file: str,
    source_offset: int,
    stage: str,
    error_code: str,
) -> str:
    seed = f"{job_id}|{source_file}|{source_offset}|{stage}|{error_code}".encode("utf-8")
    return "dlq-" + hashlib.sha256(seed).hexdigest()[:24]


def _read_next_parsed_batch(
    gen: Any,
    source_file: str,
    batch_size: int = BATCH_RECORD_SIZE,
) -> dict[str, Any] | None:
    records: list[dict[str, Any]] = []
    agg_delta = {"total_frames": 0, "control_frames": 0, "corrupt_frames": 0, "encoding_fallbacks": 0}
    last_offset = -1
    last_line = 0
    reached_eof = False

    while len(records) < batch_size:
        try:
            ev = next(gen)
        except StopIteration:
            break

        d = ev["delta"]
        agg_delta["total_frames"] += d["total_frames"]
        agg_delta["control_frames"] += d["control_frames"]
        agg_delta["corrupt_frames"] += d["corrupt_frames"]
        agg_delta["encoding_fallbacks"] += d["encoding_fallbacks"]
        last_offset = ev["next_offset"]
        last_line = ev["next_line"]

        if ev["kind"] == "eof":
            reached_eof = True
            break

        rec = ev["record"]
        rec["source_file"] = source_file
        records.append(rec)

    if not records and not reached_eof and last_offset < 0:
        return None

    return {
        "source_file": source_file,
        "records": records,
        "delta": agg_delta,
        "next_offset": max(0, last_offset),
        "next_line": last_line,
        "eof": reached_eof,
    }


def _clean_batch_sync(
    job_id: str,
    job_tenant_id: str,
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    now = utc_now_iso()
    cleaned: list[dict[str, Any]] = []
    dlqs: list[dict[str, Any]] = []

    for item in records:
        src_file = item["source_file"]
        src_off = int(item["source_offset"])
        raw_payload = item.get("raw_payload") or ""
        parse_err = item.get("parse_error")
        proto_ver = item.get("protocol_version")
        frame_tid = item.get("tenant_id") if proto_ver == 2 else None

        if parse_err is not None:
            dlq_id = make_dlq_id(job_id, src_file, src_off, "parse", parse_err)
            dlqs.append(
                {
                    "dlq_id": dlq_id,
                    "job_id": job_id,
                    "stage": "parse",
                    "error_code": parse_err,
                    "error_message": f"Failed to parse record at {src_file}:{src_off} ({parse_err})",
                    "source_file": src_file,
                    "source_offset": src_off,
                    "raw_payload": raw_payload[:1024],
                    "raw_record": None,
                    "created_at": now,
                    "replayed": False,
                    "replay_attempts": 0,
                    "frame_tenant_id": frame_tid,
                    "protocol_version": proto_ver,
                }
            )
            continue

        raw_rec = item.get("raw_record")
        norm, err_code, err_msg = clean_record(
            raw_rec,
            default_tenant_id=job_tenant_id,
            frame_tenant_id=frame_tid,
            protocol_version=proto_ver,
        )
        if err_code is not None or norm is None:
            code = err_code or "ERR_BAD_PAYLOAD"
            dlq_id = make_dlq_id(job_id, src_file, src_off, "clean", code)
            dlqs.append(
                {
                    "dlq_id": dlq_id,
                    "job_id": job_id,
                    "stage": "clean",
                    "error_code": code,
                    "error_message": err_msg or code,
                    "source_file": src_file,
                    "source_offset": src_off,
                    "raw_payload": raw_payload[:1024],
                    "raw_record": raw_rec if isinstance(raw_rec, dict) else None,
                    "created_at": now,
                    "replayed": False,
                    "replay_attempts": 0,
                    "frame_tenant_id": frame_tid,
                    "protocol_version": proto_ver,
                }
            )
        else:
            cleaned.append(norm)

    return cleaned, dlqs


class StageMetrics:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, int]] = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    def snapshot(self) -> dict[str, dict[str, int]]:
        return {k: dict(v) for k, v in self.data.items()}


class PipelineEngine:
    """支持 high > normal > low 优先级抢占调度、多租户隔离与老库无缝接管的流水线引擎。"""

    def __init__(
        self,
        store: StateStore,
        clients: DownstreamClients,
        max_concurrency: int = 4,
        queue_capacity: int = 16,
        default_bucket: str = "streamforge",
    ) -> None:
        self.store = store
        self.clients = clients
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_capacity = max(1, int(queue_capacity))
        self.default_bucket = default_bucket

        self.stage_metrics = StageMetrics()
        self._job_queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue(
            maxsize=self.queue_capacity
        )
        self._fifo_counter = itertools.count(1)
        self._queued_set: set[str] = set()
        self._active_jobs: set[str] = set()
        self._job_locks: dict[str, asyncio.Lock] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._executor = ThreadPoolExecutor(
            max_workers=max(8, self.max_concurrency * 4),
            thread_name_prefix="sf-worker",
        )
        self._closed = False

    def get_job_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._job_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._job_locks[job_id] = lock
        return lock

    @property
    def queue_depth(self) -> int:
        return self._job_queue.qsize()

    @property
    def active_jobs_count(self) -> int:
        return len(self._active_jobs)

    def is_queue_full(self) -> bool:
        return self._job_queue.qsize() >= self.queue_capacity

    async def start(self) -> None:
        for idx in range(self.max_concurrency):
            self._workers.append(
                asyncio.create_task(self._job_worker_loop(idx), name=f"sf-job-worker-{idx}")
            )
        # 自动接管 Stage 1 / 重启前遗留的所有未完成在途作业（按优先级与创建时间排序）
        unfinished = await asyncio.to_thread(self.store.list_unfinished_jobs)
        for j in unfinished:
            await self.enqueue_job(
                j["job_id"],
                priority=str(j.get("priority") or "normal"),
                allow_overflow=True,
            )

    async def stop(self) -> None:
        self._closed = True
        for w in self._workers:
            w.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        self._executor.shutdown(wait=False, cancel_futures=True)

    async def enqueue_job(
        self,
        job_id: str,
        priority: str = "normal",
        allow_overflow: bool = False,
    ) -> bool:
        if job_id in self._queued_set or job_id in self._active_jobs:
            return True
        if not allow_overflow and self._job_queue.full():
            return False
        rank = PRIORITY_RANK.get(priority, 1)
        seq = next(self._fifo_counter)
        item = (rank, seq, job_id)
        self._queued_set.add(job_id)
        if allow_overflow and self._job_queue.full():
            asyncio.create_task(self._put_when_space(item))
        else:
            self._job_queue.put_nowait(item)
        return True

    async def _put_when_space(self, item: tuple[int, int, str]) -> None:
        await self._job_queue.put(item)

    async def _job_worker_loop(self, _worker_idx: int) -> None:
        while not self._closed:
            _rank, _seq, job_id = await self._job_queue.get()
            self._queued_set.discard(job_id)
            self._active_jobs.add(job_id)
            try:
                lock = self.get_job_lock(job_id)
                async with lock:
                    await self._execute_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                try:
                    await asyncio.to_thread(
                        self.store.set_job_status, job_id, "failed", str(exc)
                    )
                except Exception:
                    pass
            finally:
                self._active_jobs.discard(job_id)
                self._job_queue.task_done()

    async def _flush_outbox(self, job_id: str, concurrency: int) -> None:
        sem = asyncio.Semaphore(max(1, concurrency))

        pending_uploads = await asyncio.to_thread(self.store.get_pending_uploads, job_id)
        if pending_uploads:
            async def _upload_one(u: dict[str, Any]) -> None:
                async with sem:
                    self.stage_metrics.data["aggregate_sink"]["inflight"] += 1
                    try:
                        await self.clients.put_object(
                            bucket=u["bucket"],
                            key=u["object_key"],
                            body=bytes(u["body_bytes"]),
                            sha256_hex=u["sha256_hex"],
                        )
                        await asyncio.to_thread(
                            self.store.mark_upload_done, job_id, u["object_key"]
                        )
                        self.stage_metrics.data["aggregate_sink"]["processed"] += 1
                    finally:
                        self.stage_metrics.data["aggregate_sink"]["inflight"] -= 1

            await asyncio.gather(*(_upload_one(u) for u in pending_uploads))

        unpub_dlqs = await asyncio.to_thread(self.store.get_unpublished_dlq, job_id)
        if unpub_dlqs:
            published_ids: list[str] = []

            async def _pub_one(d: dict[str, Any]) -> None:
                async with sem:
                    await self.clients.publish_dlq_record(job_id, d)
                    published_ids.append(d["dlq_id"])

            await asyncio.gather(*(_pub_one(d) for d in unpub_dlqs))
            await asyncio.to_thread(self.store.mark_dlq_published, job_id, published_ids)

    async def _write_summary_object(self, job_id: str, bucket: str) -> None:
        res = await asyncio.to_thread(self.store.get_summary_with_version, job_id)
        if res is None:
            return
        summary_dict, _ver = res
        summary_out = dict(summary_dict)
        summary_out["degraded_cache"] = False
        body = json.dumps(summary_out, ensure_ascii=False).encode("utf-8")
        sha = hashlib.sha256(body).hexdigest()
        await self.clients.put_object(
            bucket=bucket,
            key=f"jobs/{job_id}/summary.json",
            body=body,
            sha256_hex=sha,
        )

    async def _process_single_file(
        self,
        job_id: str,
        job_tenant_id: str,
        bucket: str,
        ckpt: dict[str, Any],
        sink_sem: asyncio.Semaphore,
    ) -> None:
        if int(ckpt["completed"]) == 1:
            return

        loop = asyncio.get_running_loop()
        abs_path = Path(ckpt["abs_path"])
        source_file = str(ckpt["source_file"])
        file_kind = str(ckpt["file_kind"])
        start_offset = int(ckpt["byte_offset"])
        start_line = int(ckpt["line_no"])

        if file_kind == "binary":
            gen = iter_binary_stream_events(abs_path, start_offset=start_offset)
        else:
            gen = iter_text_stream_events(
                abs_path, start_offset=start_offset, start_line=start_line
            )

        batch_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=3)
        sink_queue: asyncio.Queue[tuple[dict[str, Any] | None, list[dict[str, Any]]] | None] = (
            asyncio.Queue(maxsize=4)
        )

        async def _stage_ingest_and_parse() -> None:
            try:
                while True:
                    self.stage_metrics.data["ingest"]["inflight"] += 1
                    self.stage_metrics.data["parse"]["inflight"] += 1
                    try:
                        batch = await loop.run_in_executor(
                            self._executor,
                            _read_next_parsed_batch,
                            gen,
                            source_file,
                            BATCH_RECORD_SIZE,
                        )
                    finally:
                        self.stage_metrics.data["ingest"]["inflight"] -= 1
                        self.stage_metrics.data["parse"]["inflight"] -= 1

                    if batch is None:
                        break
                    rec_cnt = len(batch["records"])
                    self.stage_metrics.data["ingest"]["processed"] += 1
                    self.stage_metrics.data["parse"]["processed"] += rec_cnt
                    await batch_queue.put(batch)
                    if batch["eof"]:
                        break
            finally:
                await batch_queue.put(None)

        async def _stage_clean_and_commit() -> None:
            try:
                while True:
                    batch = await batch_queue.get()
                    if batch is None:
                        break
                    records = batch["records"]
                    self.stage_metrics.data["clean_dedup"]["inflight"] += len(records)
                    try:
                        cleaned, dlqs = await loop.run_in_executor(
                            self._executor,
                            _clean_batch_sync,
                            job_id,
                            job_tenant_id,
                            records,
                        )
                        upload_task, dlq_to_pub = await loop.run_in_executor(
                            self._executor,
                            self.store.commit_pipeline_batch,
                            job_id,
                            bucket,
                            source_file,
                            batch["next_offset"],
                            batch["next_line"],
                            bool(batch["eof"]),
                            batch["delta"],
                            cleaned,
                            dlqs,
                        )
                        self.stage_metrics.data["clean_dedup"]["processed"] += len(records)
                    finally:
                        self.stage_metrics.data["clean_dedup"]["inflight"] -= len(records)

                    if upload_task is not None or dlq_to_pub:
                        await sink_queue.put((upload_task, dlq_to_pub))
            finally:
                await sink_queue.put(None)

        async def _stage_sink() -> None:
            in_flight_tasks: set[asyncio.Task[None]] = set()

            async def _flush_pair(
                up_task: dict[str, Any] | None, dlq_list: list[dict[str, Any]]
            ) -> None:
                async with sink_sem:
                    self.stage_metrics.data["aggregate_sink"]["inflight"] += 1
                    try:
                        if up_task is not None:
                            await self.clients.put_object(
                                bucket=up_task["bucket"],
                                key=up_task["object_key"],
                                body=up_task["body_bytes"],
                                sha256_hex=up_task["sha256_hex"],
                            )
                            await loop.run_in_executor(
                                self._executor,
                                self.store.mark_upload_done,
                                job_id,
                                up_task["object_key"],
                            )
                        if dlq_list:
                            pub_ids: list[str] = []
                            for d in dlq_list:
                                await self.clients.publish_dlq_record(job_id, d)
                                pub_ids.append(d["dlq_id"])
                            await loop.run_in_executor(
                                self._executor,
                                self.store.mark_dlq_published,
                                job_id,
                                pub_ids,
                            )
                        self.stage_metrics.data["aggregate_sink"]["processed"] += 1
                    finally:
                        self.stage_metrics.data["aggregate_sink"]["inflight"] -= 1

            while True:
                item = await sink_queue.get()
                if item is None:
                    break
                up_t, dlq_l = item
                while len(in_flight_tasks) >= 4:
                    done, in_flight_tasks = await asyncio.wait(
                        in_flight_tasks, return_when=asyncio.FIRST_COMPLETED
                    )
                    for d_task in done:
                        d_task.result()
                t = asyncio.create_task(_flush_pair(up_t, dlq_l))
                in_flight_tasks.add(t)

            if in_flight_tasks:
                await asyncio.gather(*in_flight_tasks)

        try:
            await asyncio.gather(
                _stage_ingest_and_parse(),
                _stage_clean_and_commit(),
                _stage_sink(),
            )
        finally:
            try:
                gen.close()
            except Exception:
                pass

    async def _execute_job(self, job_id: str) -> None:
        j_info = await asyncio.to_thread(self.store.get_job_with_version, job_id)
        if j_info is None:
            return
        job, _ = j_info
        if job["status"] == "completed":
            return

        meta = await asyncio.to_thread(self.store.get_job_meta, job_id)
        bucket = meta[1] if meta is not None else self.default_bucket
        job_tenant_id = meta[2] if meta is not None else str(job.get("tenant_id") or "default")
        job_concurrency = max(1, min(64, int(job.get("max_concurrency") or self.max_concurrency)))

        await asyncio.to_thread(self.store.set_job_status, job_id, "running", None)

        await self._flush_outbox(job_id, job_concurrency)

        expanded = await asyncio.to_thread(expand_sources, job["sources"])
        checkpoints = await asyncio.to_thread(
            self.store.init_or_get_checkpoints, job_id, expanded
        )

        file_sem = asyncio.Semaphore(job_concurrency)
        sink_sem = asyncio.Semaphore(max(2, job_concurrency * 2))

        async def _bounded_file(c: dict[str, Any]) -> None:
            async with file_sem:
                await self._process_single_file(job_id, job_tenant_id, bucket, c, sink_sem)

        await asyncio.gather(*(_bounded_file(c) for c in checkpoints))

        await self._flush_outbox(job_id, job_concurrency)
        await asyncio.to_thread(self.store.set_job_status, job_id, "completed", None)
        await self._write_summary_object(job_id, bucket)

    async def replay_dlq(
        self,
        job_id: str,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        dry_run: bool = False,
        override_fixes: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """加作业级互斥锁执行幂等死信重放，兼容 Stage 1 历史死信与 Stage 2 多租户死信。"""
        lock = self.get_job_lock(job_id)
        async with lock:
            meta = await asyncio.to_thread(self.store.get_job_meta, job_id)
            if meta is None:
                return None
            _, bucket, job_tenant_id, _ = meta

            candidates = await asyncio.to_thread(
                self.store.select_dlq_for_replay,
                job_id,
                error_code,
                stage,
                dlq_ids,
            )
            if candidates is None:
                return None

            matched = len(candidates)
            skipped_already_replayed = 0
            to_attempt: list[dict[str, Any]] = []
            for c in candidates:
                if c["replayed"]:
                    skipped_already_replayed += 1
                else:
                    to_attempt.append(c)

            replayed_count = len(to_attempt)
            resolved_items: list[tuple[str, dict[str, Any]]] = []
            failed_ids: list[str] = []
            fixes = override_fixes if isinstance(override_fixes, dict) else {}

            for item in to_attempt:
                base_rec: dict[str, Any] | None = None
                if isinstance(item.get("raw_record"), dict):
                    base_rec = dict(item["raw_record"])
                elif item.get("raw_payload"):
                    raw_p = str(item["raw_payload"]).strip()
                    if raw_p.startswith("{"):
                        try:
                            parsed_obj = json.loads(raw_p)
                            if isinstance(parsed_obj, dict):
                                base_rec = parsed_obj
                        except Exception:
                            pass
                    else:
                        kv_obj = parse_kv_line(raw_p)
                        if isinstance(kv_obj, dict):
                            base_rec = kv_obj
                    if base_rec is None and fixes:
                        base_rec = {}

                if base_rec is None:
                    failed_ids.append(item["dlq_id"])
                    continue

                if fixes:
                    base_rec.update(fixes)

                norm, err_c, _ = clean_record(
                    base_rec,
                    default_tenant_id=job_tenant_id,
                    frame_tenant_id=item.get("frame_tenant_id"),
                    protocol_version=item.get("protocol_version"),
                )
                if err_c is None and norm is not None:
                    resolved_items.append((item["dlq_id"], norm))
                else:
                    failed_ids.append(item["dlq_id"])

            if dry_run:
                return {
                    "job_id": job_id,
                    "matched": matched,
                    "replayed": replayed_count,
                    "resolved": len(resolved_items),
                    "still_failed": len(failed_ids),
                    "skipped_already_replayed": skipped_already_replayed,
                    "dry_run": True,
                }

            upload_task, actually_resolved = await asyncio.to_thread(
                self.store.apply_dlq_replay_atomic,
                job_id,
                bucket,
                resolved_items,
                failed_ids,
            )

            if upload_task is not None:
                await self.clients.put_object(
                    bucket=upload_task["bucket"],
                    key=upload_task["object_key"],
                    body=upload_task["body_bytes"],
                    sha256_hex=upload_task["sha256_hex"],
                )
                await asyncio.to_thread(
                    self.store.mark_upload_done,
                    job_id,
                    upload_task["object_key"],
                )

            if actually_resolved > 0:
                await self._write_summary_object(job_id, bucket)

            return {
                "job_id": job_id,
                "matched": matched,
                "replayed": replayed_count,
                "resolved": actually_resolved,
                "still_failed": replayed_count - actually_resolved,
                "skipped_already_replayed": skipped_already_replayed,
                "dry_run": False,
            }
