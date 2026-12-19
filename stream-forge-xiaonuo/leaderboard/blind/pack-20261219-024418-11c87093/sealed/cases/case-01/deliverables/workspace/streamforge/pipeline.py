# -*- coding: utf-8 -*-
"""模块二：大规模数据清洗、高基数有界幂等去重、断点检查点与异步任务流水线。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import itertools
import json
import math
from pathlib import Path
import re
from typing import Any

from .clients import BrokerClient, CacheClient, ObjectStoreClient
from .parser import (
    expand_sources,
    is_valid_tenant_id,
    iter_binary_frames_with_pos,
    iter_text_records_with_pos,
)
from .storage import HubStore, JobStore, make_dlq_id, public_job_view, utc_now_iso

BATCH_RECORDS = 500
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}

_NUM_STR_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$", re.ASCII)
_VAL_STR_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})*(?:\.\d*)?|\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$", re.ASCII)
_SLASH_TS_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})[ T](\d{2}):(\d{2}):(\d{2})$", re.ASCII)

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


def _sanitize_json_obj(val: Any) -> Any:
    """将非有限浮点（NaN/Inf/-Inf）转为字符串，保证严格 RFC 8259 JSON 兼容。"""
    if isinstance(val, float):
        if not math.isfinite(val):
            return str(val)
        return val
    if isinstance(val, dict):
        return {str(k): _sanitize_json_obj(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_sanitize_json_obj(x) for x in val]
    return val


def _pick_alias(raw: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in raw and raw[k] is not None:
            return raw[k]
    return None


def _parse_timestamp(raw_ts: Any) -> tuple[str | None, str | None]:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None, "missing or invalid timestamp type"

    dt: datetime | None = None
    if isinstance(raw_ts, (int, float)):
        v = float(raw_ts)
        if not math.isfinite(v):
            return None, "non-finite numeric timestamp"
        if abs(v) > 1e11:
            v /= 1000.0
        try:
            dt = datetime.fromtimestamp(v, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None, f"timestamp out of range: {raw_ts}"
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None, "empty timestamp"
        if _NUM_STR_RE.match(s):
            try:
                v = float(s)
            except ValueError:
                return None, f"invalid numeric timestamp: {s}"
            if not math.isfinite(v):
                return None, "non-finite numeric timestamp"
            if abs(v) > 1e11:
                v /= 1000.0
            try:
                dt = datetime.fromtimestamp(v, tz=timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None, f"timestamp out of range: {s}"
        else:
            m = _SLASH_TS_RE.match(s)
            if m:
                try:
                    dt = datetime(
                        int(m.group(1)),
                        int(m.group(2)),
                        int(m.group(3)),
                        int(m.group(4)),
                        int(m.group(5)),
                        int(m.group(6)),
                        tzinfo=timezone.utc,
                    )
                except ValueError:
                    return None, f"invalid slash timestamp: {s}"
            else:
                try:
                    parsed = datetime.fromisoformat(s)
                except ValueError:
                    return None, f"invalid iso timestamp: {s}"
                if parsed.tzinfo is None:
                    dt = parsed.replace(tzinfo=timezone.utc)
                else:
                    dt = parsed.astimezone(timezone.utc)
    else:
        return None, "unsupported timestamp type"

    if dt is None or not (2000 <= dt.year <= 2100):
        return None, f"timestamp year out of [2000, 2100]: {raw_ts}"

    return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), None


def _parse_value(raw_val: Any) -> tuple[float | None, str | None]:
    if raw_val is None or isinstance(raw_val, bool):
        return None, "missing or boolean value"
    if isinstance(raw_val, (int, float)):
        v = float(raw_val)
    elif isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return None, "empty value"
        if not _VAL_STR_RE.match(s):
            return None, f"invalid numeric string: {s}"
        try:
            v = float(s.replace(",", ""))
        except ValueError:
            return None, f"invalid float: {s}"
    else:
        return None, "unsupported value type"

    if not math.isfinite(v):
        return None, "non-finite value"
    if abs(v) > 1e9:
        return None, f"value exceeds absolute limit 1e9: {v}"
    return v, None


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """按 CONTRACT.md 第 2.1 节执行字段归一、单位换算与校验。

    返回 (normalized_record, error_code, error_message)。
    """
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_RECORD", "record must be a JSON object"

    raw_event_id = _pick_alias(raw_record, "event_id", "id")
    if not isinstance(raw_event_id, str) or not raw_event_id.strip():
        return None, "ERR_MISSING_EVENT_ID", "event_id is required and must be a non-empty string"
    event_id = raw_event_id.strip()

    raw_device = _pick_alias(raw_record, "device_id", "device", "dev_id")
    if not isinstance(raw_device, str) or not raw_device.strip():
        return None, "ERR_MISSING_DEVICE", "device_id is required and must be a non-empty string"
    device_id = raw_device.strip().upper()

    raw_ts = _pick_alias(raw_record, "ts", "timestamp", "time")
    ts_str, ts_err = _parse_timestamp(raw_ts)
    if ts_err is not None or ts_str is None:
        return None, "ERR_INVALID_TS", ts_err or "invalid timestamp"

    raw_metric = _pick_alias(raw_record, "metric", "name")
    if not isinstance(raw_metric, str) or not raw_metric.strip():
        return None, "ERR_MISSING_METRIC", "metric is required and must be a non-empty string"
    metric = raw_metric.strip().lower()

    raw_val = _pick_alias(raw_record, "value", "val")
    val, val_err = _parse_value(raw_val)
    if val_err is not None or val is None:
        return None, "ERR_INVALID_VALUE", val_err or "invalid value"

    raw_unit = raw_record.get("unit")
    if raw_unit is None:
        unit = ""
    elif isinstance(raw_unit, str):
        unit = raw_unit.strip()
    else:
        return None, "ERR_INVALID_VALUE", "unit must be a string"

    u_low = unit.lower()
    if metric == "temp":
        if u_low in ("f", "fahrenheit"):
            val = (val - 32.0) * 5.0 / 9.0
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
        return None, "ERR_INVALID_VALUE", f"temperature out of [-100.0, 300.0] C: {val}"

    raw_level = _pick_alias(raw_record, "level", "severity", "lvl")
    if raw_level is None:
        level = "INFO"
    elif isinstance(raw_level, str):
        lvl_s = raw_level.strip().upper()
        if not lvl_s:
            level = "INFO"
        else:
            mapped = _LEVEL_MAP.get(lvl_s)
            if mapped is None:
                return None, "ERR_INVALID_LEVEL", f"unknown log level: {raw_level}"
            level = mapped
    else:
        return None, "ERR_INVALID_LEVEL", "level must be a string"

    raw_region = _pick_alias(raw_record, "region", "zone")
    if isinstance(raw_region, str) and raw_region.strip():
        region = raw_region.strip()
    else:
        region = "UNKNOWN"

    return (
        {
            "event_id": event_id,
            "device_id": device_id,
            "ts": ts_str,
            "metric": metric,
            "value": val,
            "unit": unit,
            "level": level,
            "region": region,
        },
        None,
        None,
    )


class _FileBatchReader:
    """支持精确字节/行号断点续传的单文件有界批量读取器。"""

    def __init__(self, job_id: str, job_tenant_id: str, file_row: dict[str, Any]) -> None:
        self.job_id = job_id
        self.job_tenant_id = job_tenant_id or "default"
        self.file_idx = int(file_row["file_idx"])
        self.source_file = str(file_row["source_file"])
        self.abs_path = Path(str(file_row["abs_path"]))
        self.kind = str(file_row["kind"])
        self.cur_byte_offset = int(file_row["next_byte_offset"])
        self.cur_line_no = int(file_row["next_line_no"])
        self.stats: dict[str, int] = {
            "total_frames": int(file_row["total_frames"]),
            "control_frames": int(file_row["control_frames"]),
            "corrupt_frames": int(file_row["corrupt_frames"]),
            "data_frames": int(file_row["data_frames"]),
            "encoding_fallbacks": int(file_row["encoding_fallbacks"]),
            "total_lines": int(file_row["total_lines"]),
            "blank_or_comment_lines": int(file_row["blank_or_comment_lines"]),
            "parse_errors": int(file_row["parse_errors"]),
        }
        self._progress_byte = self.cur_byte_offset
        self._progress_line = self.cur_line_no
        self._gen: Any = None
        self._exhausted = False

    def _ensure_gen(self) -> None:
        if self._gen is not None:
            return
        if self.kind == "binary":
            def _on_bin_pos(off: int) -> None:
                self._progress_byte = off

            self._gen = iter_binary_frames_with_pos(
                self.abs_path,
                chunk_size=65536,
                stats=self.stats,
                start_offset=self.cur_byte_offset,
                on_progress=_on_bin_pos,
            )
        else:
            def _on_txt_pos(off: int, lno: int) -> None:
                self._progress_byte = off
                self._progress_line = lno

            self._gen = iter_text_records_with_pos(
                self.abs_path,
                stats=self.stats,
                start_byte_offset=self.cur_byte_offset,
                start_line_no=self.cur_line_no,
                on_progress=_on_txt_pos,
            )

    def read_and_commit_batch(
        self,
        job_store: JobStore,
        max_records: int = BATCH_RECORDS,
    ) -> tuple[bool, int, dict[str, int], int | None, int, int, int]:
        """读取最多 max_records 条记录并原子提交至 JobStore。

        返回 (done, raw_count, counters, shard_seq, accepted, dups, dlq_added)。
        """
        self._ensure_gen()
        clean_batch: list[dict[str, Any]] = []
        dlq_batch: list[dict[str, Any]] = []
        raw_count = 0
        done = False
        now_ts = utc_now_iso()

        while raw_count < max_records:
            try:
                item = next(self._gen)
            except StopIteration:
                done = True
                self._exhausted = True
                self.cur_byte_offset = self._progress_byte
                self.cur_line_no = self._progress_line
                break

            if self.kind == "binary":
                rec, next_off = item
                self.cur_byte_offset = next_off
            else:
                rec, next_off, line_no = item
                self.cur_byte_offset = next_off
                self.cur_line_no = line_no

            raw_count += 1
            src_offset = int(rec.get("source_offset", 0))
            raw_payload = str(rec.get("raw_payload", ""))[:1024]
            parse_error = rec.get("parse_error")

            if parse_error is not None:
                dlq_batch.append(
                    {
                        "dlq_id": make_dlq_id(self.job_id, "parse", self.source_file, src_offset, str(parse_error)),
                        "job_id": self.job_id,
                        "stage": "parse",
                        "error_code": str(parse_error),
                        "error_message": f"failed to parse record: {parse_error}",
                        "source_file": self.source_file,
                        "source_offset": src_offset,
                        "raw_payload": raw_payload,
                        "raw_record": None,
                        "created_at": now_ts,
                    }
                )
                continue

            raw_obj = rec.get("raw_record")
            norm, err_code, err_msg = clean_record(raw_obj)
            if norm is None or err_code is not None:
                safe_raw = _sanitize_json_obj(raw_obj) if isinstance(raw_obj, dict) else None
                code_str = str(err_code or "ERR_INVALID_RECORD")
                dlq_batch.append(
                    {
                        "dlq_id": make_dlq_id(self.job_id, "clean", self.source_file, src_offset, code_str),
                        "job_id": self.job_id,
                        "stage": "clean",
                        "error_code": code_str,
                        "error_message": str(err_msg or "validation failed"),
                        "source_file": self.source_file,
                        "source_offset": src_offset,
                        "raw_payload": raw_payload,
                        "raw_record": safe_raw,
                        "created_at": now_ts,
                    }
                )
            else:
                # Stage 2 租户字段规则：SFB2 优先帧头 tenant_id；SFB1/文本若原始记录含合法 tenant_id 则沿用，否则取作业 tenant_id
                rec_tenant = self.job_tenant_id
                if rec.get("protocol_version") == 2 and is_valid_tenant_id(rec.get("tenant_id")):
                    rec_tenant = str(rec["tenant_id"])
                elif isinstance(raw_obj, dict) and is_valid_tenant_id(raw_obj.get("tenant_id")):
                    rec_tenant = str(raw_obj["tenant_id"])
                out_norm = dict(norm)
                out_norm["tenant_id"] = rec_tenant
                clean_batch.append(out_norm)

        counters, shard_seq, accepted, dups, dlq_added = job_store.commit_file_batch(
            file_idx=self.file_idx,
            next_byte_offset=self.cur_byte_offset,
            next_line_no=self.cur_line_no,
            mark_done=done,
            file_stats=self.stats,
            clean_records=clean_batch,
            dlq_items=dlq_batch,
        )
        return done, raw_count, counters, shard_seq, accepted, dups, dlq_added

    def close(self) -> None:
        if self._gen is not None:
            try:
                self._gen.close()
            except Exception:
                pass
            self._gen = None


class StageMetrics:
    """流水线各阶段吞吐与在途计数。"""

    def __init__(self) -> None:
        self._data = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    def inc_inflight(self, stage: str, delta: int = 1) -> None:
        self._data[stage]["inflight"] = max(0, self._data[stage]["inflight"] + delta)

    def add_processed(self, stage: str, count: int) -> None:
        if count > 0:
            self._data[stage]["processed"] += int(count)

    def snapshot(self) -> dict[str, dict[str, int]]:
        return {k: dict(v) for k, v in self._data.items()}


class PipelineEngine:
    """驱动多作业并发调度、分片落盘、DLQ 上报、汇总更新与断点续传。"""

    def __init__(
        self,
        *,
        hub_store: HubStore,
        broker: BrokerClient,
        cache: CacheClient,
        objectstore: ObjectStoreClient,
        bucket: str,
        max_concurrency: int,
        queue_capacity: int,
    ) -> None:
        self.hub_store = hub_store
        self.broker = broker
        self.cache = cache
        self.objectstore = objectstore
        self.bucket = bucket
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_capacity = max(1, int(queue_capacity))
        self.executor = ThreadPoolExecutor(max_workers=min(32, max(8, self.max_concurrency * 2)), thread_name_prefix="sf-work")
        self.stage_metrics = StageMetrics()

        self._job_queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue()
        self._enqueue_seq = itertools.count()
        self._queued_or_active: set[str] = set()
        self._queued_set: set[str] = set()
        self._active_set: set[str] = set()
        self._job_stores: dict[str, JobStore] = {}
        self._job_locks: dict[str, asyncio.Lock] = {}
        self._summary_locks: dict[str, asyncio.Lock] = {}
        self._shard_inflight: set[tuple[str, int]] = set()
        self._worker_tasks: list[asyncio.Task[None]] = []
        self._sweeper_task: asyncio.Task[None] | None = None
        self._drainer_task: asyncio.Task[None] | None = None
        self._stopping = False

    def job_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._job_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._job_locks[job_id] = lock
        return lock

    def _summary_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._summary_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._summary_locks[job_id] = lock
        return lock

    def get_job_store(self, job_id: str) -> JobStore:
        js = self._job_stores.get(job_id)
        if js is None:
            db_path = self.hub_store.get_job_db_path(job_id)
            js = JobStore(db_path, job_id, self.bucket)
            self._job_stores[job_id] = js
        return js

    def queue_depth(self) -> int:
        return len(self._queued_set)

    def active_jobs_count(self) -> int:
        return len(self._active_set)

    def is_queue_full(self) -> bool:
        return len(self._queued_set) >= self.queue_capacity

    async def start(self) -> None:
        self._stopping = False
        for i in range(self.max_concurrency):
            self._worker_tasks.append(asyncio.create_task(self._worker_loop(i), name=f"sf-job-worker-{i}"))
        self._drainer_task = asyncio.create_task(self._broker_drainer_loop(), name="sf-broker-drainer")
        self._sweeper_task = asyncio.create_task(self._recovery_sweeper_loop(), name="sf-recovery-sweeper")

        # 启动时自动扫描并恢复所有未完成作业或待刷汇总作业（按优先级恢复入队）
        loop = asyncio.get_running_loop()
        recoverable = await loop.run_in_executor(self.executor, self.hub_store.list_recoverable_jobs)
        for job in recoverable:
            jid = job["job_id"]
            if job["status"] in ("queued", "running"):
                self.enqueue(jid, priority=job.get("priority", "normal"))
            elif job.get("_summary_dirty"):
                asyncio.create_task(self._flush_dirty_job_artifacts(jid))

    async def stop(self) -> None:
        self._stopping = True
        for t in self._worker_tasks:
            t.cancel()
        if self._drainer_task:
            self._drainer_task.cancel()
        if self._sweeper_task:
            self._sweeper_task.cancel()
        tasks = list(self._worker_tasks)
        if self._drainer_task:
            tasks.append(self._drainer_task)
        if self._sweeper_task:
            tasks.append(self._sweeper_task)
        await asyncio.gather(*tasks, return_exceptions=True)
        self._worker_tasks.clear()
        for js in self._job_stores.values():
            try:
                js.close()
            except Exception:
                pass
        self._job_stores.clear()
        self.executor.shutdown(wait=False, cancel_futures=True)

    def enqueue(self, job_id: str, priority: str = "normal") -> bool:
        if job_id in self._queued_or_active:
            return False
        rank = PRIORITY_RANK.get(priority, 1)
        seq = next(self._enqueue_seq)
        self._queued_or_active.add(job_id)
        self._queued_set.add(job_id)
        self._job_queue.put_nowait((rank, seq, job_id))
        return True

    async def _invalidate_job_caches(self, job_id: str, version: int, tenant_id: str | None = None) -> None:
        tid = tenant_id
        if tid is None:
            info = self.hub_store.get_job_owner_and_version(job_id)
            tid = info[0] if info is not None else "default"
        await asyncio.gather(
            self.cache.invalidate(f"sf:t:{tid}:job:{job_id}", version),
            self.cache.invalidate(f"sf:t:{tid}:summary:{job_id}", version),
            return_exceptions=True,
        )

    async def _broker_drainer_loop(self) -> None:
        while not self._stopping:
            try:
                consumed = await self.broker.consume_and_ack("jobs", limit=32)
                if consumed == 0:
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(0.5)

    async def _recovery_sweeper_loop(self) -> None:
        """周期性补发滞留的分片、summary.json 与未投递至 Broker 的 DLQ 消息。"""
        while not self._stopping:
            try:
                await asyncio.sleep(2.0)
                loop = asyncio.get_running_loop()
                # 只处理已注册或标脏的作业
                jobs = await loop.run_in_executor(self.executor, self.hub_store.list_recoverable_jobs)
                for job in jobs:
                    jid = job["job_id"]
                    if job["status"] == "completed" and job.get("_summary_dirty"):
                        await self._flush_dirty_job_artifacts(jid)
                for jid in list(self._job_stores.keys()):
                    if jid not in self._active_set:
                        js = self._job_stores[jid]
                        pending_dlq = await loop.run_in_executor(self.executor, js.list_unpublished_dlq, 50)
                        if pending_dlq:
                            await self.publish_pending_dlq(jid, max_batches=1, fail_fast=True)
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    async def _worker_loop(self, _idx: int) -> None:
        while not self._stopping:
            try:
                _rank, _seq, job_id = await self._job_queue.get()
            except asyncio.CancelledError:
                break
            self._queued_set.discard(job_id)
            self._active_set.add(job_id)
            try:
                await self._run_job(job_id)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                loop = asyncio.get_running_loop()
                ver = await loop.run_in_executor(
                    self.executor,
                    lambda: self.hub_store.update_job_status(job_id, "failed", error_message=str(exc)[:500]),
                )
                await self._invalidate_job_caches(job_id, ver)
            finally:
                self._active_set.discard(job_id)
                self._queued_or_active.discard(job_id)
                self._job_queue.task_done()

    async def flush_pending_shards(self, job_id: str, *, max_attempts_per_shard: int = 8) -> tuple[bool, str]:
        loop = asyncio.get_running_loop()
        js = self.get_job_store(job_id)
        while True:
            exclude = {seq for (jid, seq) in self._shard_inflight if jid == job_id}
            shard = await loop.run_in_executor(self.executor, js.fetch_one_pending_shard, exclude)
            if shard is None:
                if exclude:
                    await asyncio.sleep(0.05)
                    continue
                return True, ""
            seq = int(shard["shard_seq"])
            key_pair = (job_id, seq)
            self._shard_inflight.add(key_pair)
            try:
                blob = bytes(shard["payload_blob"] or b"")
                obj_key = str(shard["object_key"])
                idem = f"sf:{job_id}:shard:{seq}:{str(shard['sha256'])[:16]}"
                self.stage_metrics.inc_inflight("aggregate_sink", 1)
                try:
                    ok, err = await self.objectstore.put_object_verified(
                        self.bucket,
                        obj_key,
                        blob,
                        content_type="application/x-ndjson",
                        idempotency_key=idem,
                        max_attempts=max_attempts_per_shard,
                    )
                finally:
                    self.stage_metrics.inc_inflight("aggregate_sink", -1)
                if not ok:
                    return False, f"failed uploading shard {obj_key}: {err}"
                await loop.run_in_executor(self.executor, js.mark_shard_uploaded, seq)
            finally:
                self._shard_inflight.discard(key_pair)

    async def publish_pending_dlq(
        self,
        job_id: str,
        *,
        max_batches: int = 20,
        fail_fast: bool = False,
    ) -> bool:
        loop = asyncio.get_running_loop()
        js = self.get_job_store(job_id)
        topic = f"dlq:{job_id}"
        all_ok = True
        pub_sem = asyncio.Semaphore(8)

        async def _pub_one(item: dict[str, Any]) -> str | None:
            async with pub_sem:
                status, _info = await self.broker.publish(
                    topic,
                    item,
                    idempotency_key=f"sf:dlq:{item['dlq_id']}",
                    max_attempts=2 if fail_fast else 4,
                    fail_fast_on_429=fail_fast,
                )
                return item["dlq_id"] if status == "ok" else None

        for _ in range(max_batches):
            items = await loop.run_in_executor(self.executor, js.list_unpublished_dlq, 100)
            if not items:
                break
            results = await asyncio.gather(*[_pub_one(it) for it in items])
            published_ids = [did for did in results if did is not None]
            if len(published_ids) < len(items):
                all_ok = False
            if published_ids:
                await loop.run_in_executor(self.executor, js.mark_dlq_broker_published, published_ids)
            if not all_ok:
                break
        return all_ok

    async def _sync_latest_counters(self, job_id: str, **kwargs: Any) -> tuple[int, dict[str, int]]:
        loop = asyncio.get_running_loop()
        js = self.get_job_store(job_id)

        def _do() -> tuple[int, dict[str, int]]:
            # 在 job_lock / 执行器线程读取最新总计，防止多文件并发写回时计数短暂回退
            latest = js.get_counters()
            ver = self.hub_store.sync_job_counters(job_id, latest, **kwargs)
            return ver, latest

        return await loop.run_in_executor(self.executor, _do)

    async def upload_summary(self, job_id: str, status: str) -> tuple[bool, str, dict[str, Any]]:
        async with self._summary_lock(job_id):
            loop = asyncio.get_running_loop()
            js = self.get_job_store(job_id)
            summary_obj = await loop.run_in_executor(self.executor, lambda: js.build_summary(status, degraded_cache=False))
            data = json.dumps(summary_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            obj_key = f"jobs/{job_id}/summary.json"
            ok, err = await self.objectstore.put_object_verified(
                self.bucket,
                obj_key,
                data,
                content_type="application/json",
                max_attempts=8,
            )
            if ok:
                await loop.run_in_executor(self.executor, self.hub_store.mark_summary_clean, job_id)
            return ok, err, summary_obj

    async def _flush_dirty_job_artifacts(self, job_id: str) -> None:
        loop = asyncio.get_running_loop()
        job = await loop.run_in_executor(self.executor, self.hub_store.get_job, job_id)
        if job is None:
            return
        ok_s, _ = await self.flush_pending_shards(job_id, max_attempts_per_shard=4)
        if not ok_s:
            return
        await self.upload_summary(job_id, job["status"])
        await self.publish_pending_dlq(job_id, max_batches=5, fail_fast=True)

    async def _process_single_file(
        self,
        job_id: str,
        job_tenant_id: str,
        job_store: JobStore,
        file_row: dict[str, Any],
    ) -> None:
        loop = asyncio.get_running_loop()
        reader = _FileBatchReader(job_id, job_tenant_id, file_row)
        try:
            while True:
                self.stage_metrics.inc_inflight("ingest", 1)
                self.stage_metrics.inc_inflight("parse", 1)
                self.stage_metrics.inc_inflight("clean_dedup", 1)
                try:
                    done, raw_count, _counters, shard_seq, accepted, _dups, _dlq_added = (
                        await loop.run_in_executor(self.executor, reader.read_and_commit_batch, job_store, BATCH_RECORDS)
                    )
                finally:
                    self.stage_metrics.inc_inflight("ingest", -1)
                    self.stage_metrics.inc_inflight("parse", -1)
                    self.stage_metrics.inc_inflight("clean_dedup", -1)

                if raw_count > 0:
                    self.stage_metrics.add_processed("ingest", raw_count)
                    self.stage_metrics.add_processed("parse", raw_count)
                    self.stage_metrics.add_processed("clean_dedup", raw_count)
                if accepted > 0:
                    self.stage_metrics.add_processed("aggregate_sink", accepted)

                ver, _latest = await self._sync_latest_counters(job_id)
                await self._invalidate_job_caches(job_id, ver, tenant_id=job_tenant_id)

                # 及时将新产生的分片流式落盘至对象存储，防止积压在 SQLite
                if shard_seq is not None:
                    ok_s, err_s = await self.flush_pending_shards(job_id, max_attempts_per_shard=8)
                    if not ok_s:
                        raise RuntimeError(err_s)

                if done:
                    break
        finally:
            reader.close()

    async def _run_job(self, job_id: str) -> None:
        loop = asyncio.get_running_loop()
        job = await loop.run_in_executor(self.executor, self.hub_store.get_job, job_id)
        if job is None:
            return
        if job["status"] == "completed":
            await self._flush_dirty_job_artifacts(job_id)
            return

        job_tenant_id = str(job.get("tenant_id") or "default")
        ver = await loop.run_in_executor(self.executor, lambda: self.hub_store.update_job_status(job_id, "running"))
        await self._invalidate_job_caches(job_id, ver, tenant_id=job_tenant_id)

        js = self.get_job_store(job_id)
        sources = job["sources"]
        expanded = await loop.run_in_executor(self.executor, expand_sources, sources)
        await loop.run_in_executor(self.executor, js.ensure_files, expanded)

        # 先补传上次异常终止前已提交但未落盘的分片
        ok_pre, err_pre = await self.flush_pending_shards(job_id, max_attempts_per_shard=8)
        if not ok_pre:
            raise RuntimeError(err_pre)

        pending_files = await loop.run_in_executor(self.executor, js.list_pending_files)
        file_conc = max(1, min(int(job["max_concurrency"]), len(pending_files) or 1))
        sem = asyncio.Semaphore(file_conc)

        async def _guarded_file(frow: dict[str, Any]) -> None:
            async with sem:
                await self._process_single_file(job_id, job_tenant_id, js, frow)

        if pending_files:
            await asyncio.gather(*[_guarded_file(r) for r in pending_files])

        # 确保全部洁净分片已可靠上传并确认
        ok_post, err_post = await self.flush_pending_shards(job_id, max_attempts_per_shard=8)
        if not ok_post:
            raise RuntimeError(err_post)

        # 尽量完成所有死信上报至官方 Broker（如 Broker 暂时故障/限流则留给后台 sweeper 补发，避免拖垮其他租户）
        await self.publish_pending_dlq(job_id, max_batches=50, fail_fast=True)

        # 同步最终统计并标记 completed 前确保 summary.json 已完整校验落盘
        async with self.job_lock(job_id):
            ok_sum, err_sum, _sum_obj = await self.upload_summary(job_id, "completed")
            if not ok_sum:
                raise RuntimeError(f"failed uploading summary.json: {err_sum}")
            completed_at = utc_now_iso()
            ver_done, _final = await self._sync_latest_counters(
                job_id,
                status="completed",
                completed_at=completed_at,
                summary_dirty=False,
            )
        await self._invalidate_job_caches(job_id, ver_done, tenant_id=job_tenant_id)
