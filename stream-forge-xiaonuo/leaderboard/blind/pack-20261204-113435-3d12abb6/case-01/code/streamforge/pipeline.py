# -*- coding: utf-8 -*-
"""模块二：大规模数据清洗、幂等去重与异步任务流水线。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
from typing import Any

from streamforge.clients import BrokerClient, CacheClient, ObjectStoreClient
from streamforge.parser import (
    TENANT_RE,
    _is_binary_source,
    _is_text_source,
    expand_sources,
    iter_binary_frames,
    iter_text_records,
)
from streamforge.storage import StateStore, make_dlq_id, utc_now_iso

_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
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


def _first_present(rec: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in rec and rec[k] is not None:
            return rec[k]
    return None


def _parse_timestamp(raw_ts: Any) -> str | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    dt: datetime | None = None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if not math.isfinite(val):
            return None
        if abs(val) > 1e11:
            val /= 1000.0
        try:
            dt = datetime.fromtimestamp(val, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        if _NUMERIC_RE.match(s):
            try:
                val = float(s)
                if not math.isfinite(val):
                    return None
                if abs(val) > 1e11:
                    val /= 1000.0
                dt = datetime.fromtimestamp(val, tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                return None
        else:
            for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M:%S.%f"):
                try:
                    dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    pass
            if dt is None:
                try:
                    dt = datetime.fromisoformat(s)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    else:
                        dt = dt.astimezone(timezone.utc)
                except ValueError:
                    return None
    else:
        return None

    if dt is None or not (2000 <= dt.year <= 2100):
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """按 CONTRACT.md 第 2.1 节执行字段映射、标准化、单位换算与范围校验。
    返回 (normalized_record, error_code, error_message)。
    """
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_RECORD", "record must be a JSON object or KV mapping"

    # 1. event_id
    raw_event_id = _first_present(raw_record, ("event_id", "id"))
    if not isinstance(raw_event_id, str) or not raw_event_id.strip():
        return None, "ERR_MISSING_EVENT_ID", "missing or empty event_id"
    event_id = raw_event_id.strip()

    # 2. device_id
    raw_device = _first_present(raw_record, ("device_id", "device", "dev_id"))
    if not isinstance(raw_device, str) or not raw_device.strip():
        return None, "ERR_MISSING_DEVICE", "missing or empty device_id"
    device_id = raw_device.strip().upper()

    # 3. ts
    raw_ts = _first_present(raw_record, ("ts", "timestamp", "time"))
    ts_str = _parse_timestamp(raw_ts)
    if ts_str is None:
        return None, "ERR_INVALID_TS", f"invalid timestamp: {raw_ts!r}"

    # 4. metric
    raw_metric = _first_present(raw_record, ("metric", "name"))
    if not isinstance(raw_metric, str) or not raw_metric.strip():
        return None, "ERR_MISSING_METRIC", "missing or empty metric"
    metric = raw_metric.strip().lower()

    # 5. value & unit
    raw_val = _first_present(raw_record, ("value", "val"))
    if raw_val is None or isinstance(raw_val, bool):
        return None, "ERR_INVALID_VALUE", f"invalid numeric value: {raw_val!r}"
    if isinstance(raw_val, (int, float)):
        val = float(raw_val)
    elif isinstance(raw_val, str):
        s_val = raw_val.strip().replace(",", "")
        if not s_val or "_" in s_val:
            return None, "ERR_INVALID_VALUE", f"invalid numeric string: {raw_val!r}"
        try:
            val = float(s_val)
        except ValueError:
            return None, "ERR_INVALID_VALUE", f"invalid numeric string: {raw_val!r}"
    else:
        return None, "ERR_INVALID_VALUE", f"unsupported value type: {type(raw_val).__name__}"

    if not math.isfinite(val) or abs(val) > 1e9:
        return None, "ERR_INVALID_VALUE", f"value out of bounds: {val}"

    raw_unit = raw_record.get("unit")
    unit = "" if raw_unit is None else str(raw_unit).strip()
    u_low = unit.lower()

    if metric == "temp":
        if u_low in ("f", "fahrenheit"):
            val = (val - 32.0) * 5.0 / 9.0
            unit = "C"
        elif u_low in ("c", "celsius"):
            unit = "C"
        val = round(val, 4)
        if not (-100.0 <= val <= 300.0):
            return None, "ERR_INVALID_VALUE", f"temp out of [-100, 300] C: {val}"
    elif metric == "latency_ms":
        if u_low in ("s", "sec"):
            val = val * 1000.0
            unit = "ms"
        elif u_low == "ms":
            unit = "ms"
        val = round(val, 4)
    elif metric == "voltage":
        if u_low == "mv":
            val = val / 1000.0
            unit = "V"
        elif u_low == "v":
            unit = "V"
        val = round(val, 4)
    else:
        val = round(val, 4)

    if not math.isfinite(val) or abs(val) > 1e9:
        return None, "ERR_INVALID_VALUE", f"converted value out of bounds: {val}"

    # 6. level
    raw_level = _first_present(raw_record, ("level", "severity", "lvl"))
    if raw_level is None or (isinstance(raw_level, str) and not raw_level.strip()):
        level = "INFO"
    elif isinstance(raw_level, str):
        mapped = _LEVEL_MAP.get(raw_level.strip().upper())
        if mapped is None:
            return None, "ERR_INVALID_LEVEL", f"unknown log level: {raw_level!r}"
        level = mapped
    else:
        return None, "ERR_INVALID_LEVEL", f"invalid level type: {type(raw_level).__name__}"

    # 7. region
    raw_region = _first_present(raw_record, ("region", "zone"))
    if raw_region is None:
        region = "UNKNOWN"
    else:
        r_str = str(raw_region).strip()
        region = r_str if r_str else "UNKNOWN"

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


class PipelineMetrics:
    """记录四阶段流水线处理与在途计数。"""

    def __init__(self) -> None:
        self.stages: dict[str, dict[str, int]] = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    def inc_inflight(self, stage: str, delta: int = 1) -> None:
        self.stages[stage]["inflight"] = max(0, self.stages[stage]["inflight"] + delta)

    def dec_inflight_add_processed(self, stage: str, count: int = 1) -> None:
        self.stages[stage]["inflight"] = max(0, self.stages[stage]["inflight"] - count)
        self.stages[stage]["processed"] += count

    def snapshot(self) -> dict[str, dict[str, int]]:
        return {k: dict(v) for k, v in self.stages.items()}


class JobExecutor:
    """多阶段异步作业执行器（支持断点续传、高基数有界去重与下游并发容错）。"""

    BATCH_SIZE = 500

    def __init__(
        self,
        *,
        store: StateStore,
        bucket: str,
        objectstore: ObjectStoreClient,
        broker: BrokerClient,
        cache: CacheClient,
        metrics: PipelineMetrics,
    ) -> None:
        self.store = store
        self.bucket = bucket
        self.objectstore = objectstore
        self.broker = broker
        self.cache = cache
        self.metrics = metrics

    async def _flush_sink_item(
        self,
        job_id: str,
        pending_part: tuple[int, str, bytes] | None,
        dlq_items: list[dict[str, Any]],
        sem: asyncio.Semaphore,
    ) -> None:
        async with sem:
            self.metrics.inc_inflight("aggregate_sink", 1)
            processed_cnt = 0
            try:
                if pending_part is not None:
                    part_seq, object_key, payload_bytes = pending_part
                    idem_key = f"sf-put-{job_id}-p{part_seq}"
                    await self.objectstore.put_object(
                        self.bucket, object_key, payload_bytes, idempotency_key=idem_key
                    )
                    await asyncio.to_thread(self.store.mark_part_uploaded, job_id, part_seq)
                    processed_cnt += 1

                if dlq_items:
                    topic = f"dlq:{job_id}"
                    published_ids: list[str] = []
                    for item in dlq_items:
                        await self.broker.publish(
                            topic, item, idempotency_key=f"sf-dlq-{item['dlq_id']}"
                        )
                        published_ids.append(item["dlq_id"])
                    await asyncio.to_thread(self.store.mark_dlq_published, published_ids)
                    processed_cnt += len(published_ids)
            finally:
                self.metrics.dec_inflight_add_processed("aggregate_sink", 1)

    async def _recover_pending_outputs(self, job_id: str, sem: asyncio.Semaphore) -> None:
        pending_parts = await asyncio.to_thread(self.store.get_pending_parts, job_id)
        unpub_dlq = await asyncio.to_thread(self.store.get_unpublished_dlq, job_id)
        if not pending_parts and not unpub_dlq:
            return

        tasks = []
        for part in pending_parts:
            tasks.append(self._flush_sink_item(job_id, part, [], sem))
        if unpub_dlq:
            for i in range(0, len(unpub_dlq), 50):
                tasks.append(self._flush_sink_item(job_id, None, unpub_dlq[i : i + 50], sem))
        if tasks:
            await asyncio.gather(*tasks)

    def _process_file_sync(
        self,
        *,
        job_id: str,
        job_tenant_id: str,
        path: Path,
        source_file: str,
        loop: asyncio.AbstractEventLoop,
        sink_queue: asyncio.Queue[tuple[tuple[int, str, bytes] | None, list[dict[str, Any]]] | None],
    ) -> None:
        last_offset, completed = self.store.get_file_checkpoint(job_id, source_file)
        if completed:
            return

        is_bin = _is_binary_source(path)
        is_txt = _is_text_source(path)
        if not is_bin and not is_txt:
            return

        stats: dict[str, int] = {}
        committed_stats = {
            "total_frames": 0,
            "control_frames": 0,
            "corrupt_frames": 0,
            "encoding_fallbacks": 0,
        }

        def calc_delta_stats() -> dict[str, int]:
            delta: dict[str, int] = {}
            for k in committed_stats:
                cur_val = stats.get(k, 0)
                delta[k] = cur_val - committed_stats[k]
                committed_stats[k] = cur_val
            return delta

        clean_buf: list[dict[str, Any]] = []
        dlq_buf: list[dict[str, Any]] = []
        batch_last_offset = last_offset

        def flush_batch() -> None:
            nonlocal clean_buf, dlq_buf
            if not clean_buf and not dlq_buf:
                return
            self.metrics.inc_inflight("clean_dedup", 1)
            batch_count = len(clean_buf) + len(dlq_buf)
            try:
                pending_part, inserted_dlq = self.store.commit_batch(
                    job_id=job_id,
                    clean_records=clean_buf,
                    dlq_items=dlq_buf,
                    source_file=source_file,
                    source_path=str(path),
                    last_offset=batch_last_offset,
                    delta_stats=calc_delta_stats(),
                )
            finally:
                self.metrics.dec_inflight_add_processed("clean_dedup", 1)

            if pending_part is not None or inserted_dlq:
                fut = asyncio.run_coroutine_threadsafe(
                    sink_queue.put((pending_part, inserted_dlq)), loop
                )
                fut.result()

            clean_buf = []
            dlq_buf = []
            _ = batch_count

        self.metrics.inc_inflight("ingest", 1)
        try:
            with path.open("rb") as fh:
                if is_bin:
                    if last_offset > 0:
                        fh.seek(last_offset)
                    record_iter = iter_binary_frames(fh, stats=stats)
                else:
                    if last_offset > 0:
                        for _ in range(last_offset):
                            if not fh.readline():
                                break
                    record_iter = iter_text_records(fh, stats=stats)

                self.metrics.inc_inflight("parse", 1)
                try:
                    for rec in record_iter:
                        if is_bin:
                            abs_offset = last_offset + int(rec["source_offset"])
                            next_ckpt_offset = last_offset + int(stats.get("_last_end_offset", 0))
                        else:
                            abs_offset = last_offset + int(rec["source_offset"])
                            next_ckpt_offset = abs_offset

                        batch_last_offset = max(batch_last_offset, next_ckpt_offset)
                        parse_err = rec.get("parse_error")
                        if parse_err is not None:
                            dlq_id = make_dlq_id(job_id, source_file, abs_offset, parse_err)
                            dlq_buf.append(
                                {
                                    "dlq_id": dlq_id,
                                    "job_id": job_id,
                                    "stage": "parse",
                                    "error_code": parse_err,
                                    "error_message": f"parse error: {parse_err}",
                                    "source_file": source_file,
                                    "source_offset": abs_offset,
                                    "raw_payload": rec.get("raw_payload", "")[:1024],
                                    "raw_record": rec.get("raw_record"),
                                    "created_at": utc_now_iso(),
                                    "replayed": False,
                                    "replay_attempts": 0,
                                }
                            )
                        else:
                            raw_rec = rec.get("raw_record") or {}
                            norm, err_code, err_msg = clean_record(raw_rec)
                            if err_code is not None or norm is None:
                                ec = err_code or "ERR_INVALID_RECORD"
                                dlq_id = make_dlq_id(job_id, source_file, abs_offset, ec)
                                dlq_buf.append(
                                    {
                                        "dlq_id": dlq_id,
                                        "job_id": job_id,
                                        "stage": "clean",
                                        "error_code": ec,
                                        "error_message": err_msg or ec,
                                        "source_file": source_file,
                                        "source_offset": abs_offset,
                                        "raw_payload": rec.get("raw_payload", "")[:1024],
                                        "raw_record": raw_rec,
                                        "created_at": utc_now_iso(),
                                        "replayed": False,
                                        "replay_attempts": 0,
                                    }
                                )
                            else:
                                if rec.get("protocol_version") == 2 and rec.get("tenant_id"):
                                    rec_tenant = str(rec["tenant_id"])
                                else:
                                    raw_t = raw_rec.get("tenant_id")
                                    if isinstance(raw_t, str) and TENANT_RE.match(raw_t.strip()):
                                        rec_tenant = raw_t.strip()
                                    else:
                                        rec_tenant = job_tenant_id
                                norm["tenant_id"] = rec_tenant
                                clean_buf.append(norm)

                        if (len(clean_buf) + len(dlq_buf)) >= self.BATCH_SIZE:
                            flush_batch()
                finally:
                    self.metrics.dec_inflight_add_processed("parse", 1)

            flush_batch()
            self.store.mark_file_completed(
                job_id=job_id,
                source_file=source_file,
                source_path=str(path),
                last_offset=batch_last_offset,
                delta_stats=calc_delta_stats(),
            )
        finally:
            self.metrics.dec_inflight_add_processed("ingest", 1)

    async def run_job(self, job_id: str) -> None:
        job = await asyncio.to_thread(self.store.set_job_status, job_id, "running")
        if job is None:
            return
        tenant_id = str(job.get("tenant_id") or "default")
        await self.cache.delete(f"t:{tenant_id}:job:{job_id}:status")
        await self.cache.delete(f"t:{tenant_id}:job:{job_id}:summary")

        max_conc = max(1, int(job["max_concurrency"]))
        sem = asyncio.Semaphore(max_conc)

        try:
            # 1. 恢复断点遗留的未上传分片与未发布 DLQ
            await self._recover_pending_outputs(job_id, sem)

            # 2. 展开数据源并启动 Sink 消费者协程
            sources = [Path(s) for s in job["sources"]]
            expanded = await asyncio.to_thread(expand_sources, sources)

            sink_queue: asyncio.Queue[
                tuple[tuple[int, str, bytes] | None, list[dict[str, Any]]] | None
            ] = asyncio.Queue(maxsize=max(4, max_conc * 2))

            async def sink_worker() -> None:
                while True:
                    item = await sink_queue.get()
                    try:
                        if item is None:
                            return
                        pending_part, dlq_items = item
                        await self._flush_sink_item(job_id, pending_part, dlq_items, sem)
                    finally:
                        sink_queue.task_done()

            workers = [asyncio.create_task(sink_worker()) for _ in range(max_conc)]
            loop = asyncio.get_running_loop()

            worker_exc: BaseException | None = None
            try:
                for path, source_file in expanded:
                    await asyncio.to_thread(
                        self._process_file_sync,
                        job_id=job_id,
                        job_tenant_id=tenant_id,
                        path=path,
                        source_file=source_file,
                        loop=loop,
                        sink_queue=sink_queue,
                    )
            except BaseException as exc:
                worker_exc = exc
            finally:
                for _ in workers:
                    await sink_queue.put(None)
                results = await asyncio.gather(*workers, return_exceptions=True)
                if worker_exc is None:
                    for res in results:
                        if isinstance(res, BaseException):
                            worker_exc = res
                            break

            if worker_exc is not None:
                raise worker_exc

            # 3. 二次兜底确认无遗留分片/DLQ
            await self._recover_pending_outputs(job_id, sem)

            # 4. 标记完成并写入 summary.json
            await asyncio.to_thread(self.store.set_job_status, job_id, "completed")
            summary = await asyncio.to_thread(self.store.get_job_summary, job_id)
            if summary is not None:
                sum_bytes = json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8")
                await self.objectstore.put_object(
                    self.bucket,
                    f"jobs/{job_id}/summary.json",
                    sum_bytes,
                    idempotency_key=f"sf-sum-{job_id}-v{summary['conservation']['valid_records']}-d{summary['conservation']['dlq_records']}",
                )
            await self.cache.delete(f"t:{tenant_id}:job:{job_id}:status")
            await self.cache.delete(f"t:{tenant_id}:job:{job_id}:summary")
        except Exception as exc:
            await asyncio.to_thread(self.store.set_job_status, job_id, "failed", str(exc))
            await self.cache.delete(f"t:{tenant_id}:job:{job_id}:status")
            await self.cache.delete(f"t:{tenant_id}:job:{job_id}:summary")
            raise
