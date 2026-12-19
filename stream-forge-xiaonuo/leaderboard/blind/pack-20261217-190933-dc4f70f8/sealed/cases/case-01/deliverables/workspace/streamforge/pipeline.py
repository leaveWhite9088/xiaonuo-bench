# -*- coding: utf-8 -*-
"""模块二：大规模数据清洗、幂等去重、多阶段异步流水线与可靠故障恢复。"""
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

from .clients import BrokerClient, ObjectStoreClient
from .parser import (
    DEFAULT_TENANT,
    expand_sources,
    is_valid_tenant_id,
    iter_binary_frames_with_state,
    iter_text_records_with_state,
)
from .storage import HubStore, JobStore

BATCH_SIZE = 600

_PURE_NUM_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_SLASH_TS_RE = re.compile(
    r"^(\d{4})/(\d{2})/(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?$"
)
_VALUE_STR_RE = re.compile(
    r"^[+-]?(?:\d{1,3}(?:,\d{3})+(?:\.\d*)?|\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$"
)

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


def _first_present(rec: dict[str, Any], aliases: tuple[str, ...]) -> tuple[bool, Any]:
    for key in aliases:
        if key in rec and rec[key] is not None:
            return True, rec[key]
    return False, None


def _parse_timestamp(raw_ts: Any) -> str | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None

    dt: datetime | None = None
    if isinstance(raw_ts, (int, float)):
        num = float(raw_ts)
        if not math.isfinite(num):
            return None
        if abs(num) > 1e11:
            num = num / 1000.0
        try:
            dt = datetime.fromtimestamp(num, tz=timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        if not s:
            return None
        if _PURE_NUM_RE.match(s):
            try:
                num = float(s)
                if not math.isfinite(num):
                    return None
                if abs(num) > 1e11:
                    num = num / 1000.0
                dt = datetime.fromtimestamp(num, tz=timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None
        else:
            m = _SLASH_TS_RE.match(s)
            if m is not None:
                try:
                    year, month, day, hour, minute, sec = (int(m.group(i)) for i in range(1, 7))
                    dt = datetime(year, month, day, hour, minute, sec, tzinfo=timezone.utc)
                except ValueError:
                    return None
            else:
                if "-" not in s:
                    return None
                try:
                    parsed = datetime.fromisoformat(s)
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
    """按 CONTRACT.md 第 2.1 节执行字段归一、时间标准化、单位换算与范围校验。

    返回 (normalized_record, error_code, error_message)。
    """
    if not isinstance(raw_record, dict):
        return None, "ERR_BAD_PAYLOAD", "raw_record must be a JSON object"

    # 1) event_id
    found, raw_eid = _first_present(raw_record, ("event_id", "id"))
    if not found or not isinstance(raw_eid, str):
        return None, "ERR_MISSING_EVENT_ID", "missing or non-string event_id"
    event_id = raw_eid.strip()
    if not event_id:
        return None, "ERR_MISSING_EVENT_ID", "empty event_id"

    # 2) device_id
    found, raw_dev = _first_present(raw_record, ("device_id", "device", "dev_id"))
    if not found or not isinstance(raw_dev, str):
        return None, "ERR_MISSING_DEVICE", "missing or non-string device_id"
    device_id = raw_dev.strip().upper()
    if not device_id:
        return None, "ERR_MISSING_DEVICE", "empty device_id"

    # 3) ts
    found, raw_ts = _first_present(raw_record, ("ts", "timestamp", "time"))
    if not found:
        return None, "ERR_INVALID_TS", "missing timestamp"
    ts_iso = _parse_timestamp(raw_ts)
    if ts_iso is None:
        return None, "ERR_INVALID_TS", f"invalid timestamp: {raw_ts!r}"

    # 4) metric
    found, raw_metric = _first_present(raw_record, ("metric", "name"))
    if not found or not isinstance(raw_metric, str):
        return None, "ERR_MISSING_METRIC", "missing or non-string metric"
    metric = raw_metric.strip().lower()
    if not metric:
        return None, "ERR_MISSING_METRIC", "empty metric"

    # 5) value + unit
    found, raw_val = _first_present(raw_record, ("value", "val"))
    if not found or isinstance(raw_val, bool):
        return None, "ERR_INVALID_VALUE", f"missing or invalid value: {raw_val!r}"

    if isinstance(raw_val, (int, float)):
        num = float(raw_val)
    elif isinstance(raw_val, str):
        vs = raw_val.strip()
        if not vs or not _VALUE_STR_RE.match(vs):
            return None, "ERR_INVALID_VALUE", f"invalid numeric string: {raw_val!r}"
        try:
            num = float(vs.replace(",", ""))
        except ValueError:
            return None, "ERR_INVALID_VALUE", f"unparseable numeric value: {raw_val!r}"
    else:
        return None, "ERR_INVALID_VALUE", f"unsupported value type: {type(raw_val).__name__}"

    if not math.isfinite(num) or abs(num) > 1e9:
        return None, "ERR_INVALID_VALUE", f"value out of bounds or non-finite: {num!r}"

    found_u, raw_unit = _first_present(raw_record, ("unit",))
    unit_raw = str(raw_unit).strip() if (found_u and raw_unit is not None) else ""
    unit_low = unit_raw.lower()
    unit_norm = unit_raw

    if metric == "temp":
        if unit_low in ("f", "fahrenheit"):
            num = (num - 32.0) * 5.0 / 9.0
            unit_norm = "C"
        elif unit_low in ("c", "celsius"):
            unit_norm = "C"
    elif metric == "latency_ms":
        if unit_low in ("s", "sec"):
            num = num * 1000.0
            unit_norm = "ms"
        elif unit_low == "ms":
            unit_norm = "ms"
    elif metric == "voltage":
        if unit_low == "mv":
            num = num / 1000.0
            unit_norm = "V"
        elif unit_low == "v":
            unit_norm = "V"

    num = round(num, 4)
    if num == 0.0:
        num = 0.0

    if not math.isfinite(num) or abs(num) > 1e9:
        return None, "ERR_INVALID_VALUE", f"converted value out of bounds: {num!r}"
    if metric == "temp" and not (-100.0 <= num <= 300.0):
        return None, "ERR_INVALID_VALUE", f"temperature out of range [-100, 300]: {num}"

    # 6) level
    found_lvl, raw_lvl = _first_present(raw_record, ("level", "severity", "lvl"))
    if not found_lvl:
        level = "INFO"
    elif not isinstance(raw_lvl, str):
        return None, "ERR_INVALID_LEVEL", f"non-string level: {raw_lvl!r}"
    else:
        lvl_key = raw_lvl.strip().upper()
        if not lvl_key:
            level = "INFO"
        elif lvl_key in _LEVEL_MAP:
            level = _LEVEL_MAP[lvl_key]
        else:
            return None, "ERR_INVALID_LEVEL", f"unknown log level: {raw_lvl!r}"

    # 7) region
    found_reg, raw_reg = _first_present(raw_record, ("region", "zone"))
    if not found_reg:
        region = "UNKNOWN"
    else:
        reg_s = str(raw_reg).strip()
        region = reg_s if reg_s else "UNKNOWN"

    return (
        {
            "event_id": event_id,
            "device_id": device_id,
            "ts": ts_iso,
            "metric": metric,
            "value": num,
            "unit": unit_norm,
            "level": level,
            "region": region,
        },
        None,
        None,
    )


class _FileBatchReader:
    """单文件断点流式分批读取器（在工作线程中顺序拉取批次，确保流式内存有界与精准游标）。"""

    def __init__(self, cp: dict[str, Any]) -> None:
        self.file_index = int(cp["file_index"])
        self.source_path = Path(cp["source_path"])
        self.source_file = str(cp["source_file"])
        self.kind = str(cp["kind"])
        self.cur_byte_offset = int(cp["byte_offset"])
        self.cur_line_no = int(cp["line_no"])
        self.stats: dict[str, int] = {}
        self.cursor: dict[str, int] = {}
        self._last_stats = {
            "total_frames": 0,
            "control_frames": 0,
            "corrupt_frames": 0,
            "encoding_fallbacks": 0,
        }
        self._eof = False
        if self.kind == "binary":
            self._gen = iter_binary_frames_with_state(
                self.source_path,
                chunk_size=65536,
                stats=self.stats,
                start_offset=self.cur_byte_offset,
                cursor_state=self.cursor,
            )
        else:
            self._gen = iter_text_records_with_state(
                self.source_path,
                stats=self.stats,
                start_byte_offset=self.cur_byte_offset,
                start_line_no=self.cur_line_no,
                cursor_state=self.cursor,
            )

    def close(self) -> None:
        try:
            self._gen.close()
        except Exception:
            pass

    def read_next_batch(self, batch_size: int = BATCH_SIZE) -> dict[str, Any] | None:
        if self._eof:
            return None

        start_offset = self.cur_byte_offset
        records: list[dict[str, Any]] = []
        hit_eof = False

        for _ in range(batch_size):
            try:
                rec = next(self._gen)
                rec["source_file"] = self.source_file
                records.append(rec)
            except StopIteration:
                hit_eof = True
                self._eof = True
                break

        if self.kind == "binary":
            next_byte_offset = int(self.cursor.get("next_offset", self.cur_byte_offset))
            next_line_no = 0
        else:
            next_byte_offset = int(self.cursor.get("next_byte_offset", self.cur_byte_offset))
            next_line_no = int(self.cursor.get("next_line_no", self.cur_line_no))

        cur_tf = int(self.stats.get("total_frames", 0))
        cur_cf = int(self.stats.get("control_frames", 0))
        cur_corrupt = int(self.stats.get("corrupt_frames", 0))
        cur_enc = int(self.stats.get("encoding_fallbacks", 0))

        delta_tf = cur_tf - self._last_stats["total_frames"]
        delta_cf = cur_cf - self._last_stats["control_frames"]
        delta_corrupt = cur_corrupt - self._last_stats["corrupt_frames"]
        delta_enc = cur_enc - self._last_stats["encoding_fallbacks"]

        self._last_stats["total_frames"] = cur_tf
        self._last_stats["control_frames"] = cur_cf
        self._last_stats["corrupt_frames"] = cur_corrupt
        self._last_stats["encoding_fallbacks"] = cur_enc

        self.cur_byte_offset = next_byte_offset
        self.cur_line_no = next_line_no

        return {
            "file_index": self.file_index,
            "expected_byte_offset": start_offset,
            "next_byte_offset": next_byte_offset,
            "next_line_no": next_line_no,
            "is_eof": hit_eof,
            "records": records,
            "delta_total_frames": delta_tf,
            "delta_control_frames": delta_cf,
            "delta_corrupt_frames": delta_corrupt,
            "delta_encoding_fallbacks": delta_enc,
        }


class StageMetrics:
    """流水线四阶段处理量与在途量实时计数器。"""

    def __init__(self) -> None:
        self.stages: dict[str, dict[str, int]] = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    def snapshot(self) -> dict[str, dict[str, int]]:
        return {k: {"processed": v["processed"], "inflight": v["inflight"]} for k, v in self.stages.items()}


class PipelineEngine:
    """多阶段异步流水线引擎：摄取 -> 解析 -> 清洗去重外箱提交 -> 聚合与下游落盘。"""

    def __init__(
        self,
        *,
        hub_store: HubStore,
        broker_client: BrokerClient,
        objectstore_client: ObjectStoreClient,
        bucket: str,
        server_max_concurrency: int,
        executor: ThreadPoolExecutor,
        metrics: StageMetrics,
    ) -> None:
        self.hub_store = hub_store
        self.broker = broker_client
        self.objectstore = objectstore_client
        self.bucket = bucket
        self.server_max_concurrency = max(1, server_max_concurrency)
        self.executor = executor
        self.metrics = metrics
        self._replay_locks: dict[str, asyncio.Lock] = {}

    def _get_replay_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._replay_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._replay_locks[job_id] = lock
        return lock

    async def _run_sync(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        if kwargs:
            return await loop.run_in_executor(self.executor, lambda: fn(*args, **kwargs))
        return await loop.run_in_executor(self.executor, fn, *args)

    async def _upload_part(self, job_id: str, job_store: JobStore, part: dict[str, Any]) -> None:
        part_key = part["part_key"]
        sha_hex = part["content_sha256"]
        payload = part["payload_bytes"]
        idem = f"sf:{job_id}:{part_key}:{sha_hex[:16]}"
        await self.objectstore.put_object(
            self.bucket,
            part_key,
            payload,
            content_sha256=sha_hex,
            idempotency_key=idem,
            content_type="application/x-ndjson",
        )
        await self._run_sync(job_store.delete_pending_part, part_key)

    async def _publish_dlq_batch(
        self, job_id: str, job_store: JobStore, dlq_items: list[dict[str, Any]], sem: asyncio.Semaphore
    ) -> None:
        if not dlq_items:
            return
        topic = f"dlq:{job_id}"
        published_ids: list[str] = []

        async def _pub_one(item: dict[str, Any]) -> None:
            async with sem:
                idem = f"sf:dlq:{job_id}:{item['dlq_id']}"
                await self.broker.publish(topic, item, idempotency_key=idem, propagate_429=False)
                published_ids.append(item["dlq_id"])

        await asyncio.gather(*(_pub_one(item) for item in dlq_items))
        await self._run_sync(job_store.mark_dlq_published, published_ids)

    async def _upload_summary(self, job_id: str, status_override: str | None = None) -> dict[str, Any]:
        summary, _ver, _cacheable = await self._run_sync(self.hub_store.build_summary, job_id)
        if summary is None:
            raise RuntimeError(f"job {job_id} missing while uploading summary")
        if status_override is not None:
            summary["status"] = status_override
        summary_bytes = json.dumps(summary, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        sha_hex = hashlib.sha256(summary_bytes).hexdigest()
        key = f"jobs/{job_id}/summary.json"
        await self.objectstore.put_object(
            self.bucket,
            key,
            summary_bytes,
            content_sha256=sha_hex,
            idempotency_key=f"sf:{job_id}:summary:{sha_hex[:20]}",
            content_type="application/json",
        )
        return summary

    @staticmethod
    def _resolve_record_tenant(rec: dict[str, Any], job_tenant_id: str) -> str:
        """按 CONTRACT_STAGE2 规则解析记录归属租户：SFB2 帧优先帧头；SFB1/文本优先原始合法 tenant_id，否则回落作业租户。"""
        if rec.get("protocol_version") == 2:
            frame_tid = rec.get("tenant_id")
            if isinstance(frame_tid, str) and is_valid_tenant_id(frame_tid):
                return frame_tid
        raw_rec = rec.get("raw_record")
        if isinstance(raw_rec, dict):
            raw_tid = raw_rec.get("tenant_id")
            if isinstance(raw_tid, str) and is_valid_tenant_id(raw_tid):
                return raw_tid
        return job_tenant_id

    def _clean_and_commit_sync(
        self, job_id: str, job_tenant_id: str, job_store: JobStore, batch: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any]]:
        valid_candidates: list[dict[str, Any]] = []
        dlq_candidates: list[dict[str, Any]] = []

        for rec in batch["records"]:
            rec_tenant = self._resolve_record_tenant(rec, job_tenant_id)
            parse_err = rec.get("parse_error")
            if parse_err is not None or rec.get("raw_record") is None:
                dlq_candidates.append(
                    {
                        "stage": "parse",
                        "error_code": parse_err or "ERR_BAD_PAYLOAD",
                        "error_message": f"parse stage error: {parse_err or 'ERR_BAD_PAYLOAD'}",
                        "source_file": rec["source_file"],
                        "source_offset": int(rec["source_offset"]),
                        "raw_payload": str(rec.get("raw_payload") or "")[:1024],
                        "raw_record": None,
                        "tenant_id": rec_tenant,
                    }
                )
                continue

            cleaned, err_code, err_msg = clean_record(rec["raw_record"])
            if cleaned is None or err_code is not None:
                dlq_candidates.append(
                    {
                        "stage": "clean",
                        "error_code": err_code or "ERR_CLEAN_FAILED",
                        "error_message": err_msg or "validation failed",
                        "source_file": rec["source_file"],
                        "source_offset": int(rec["source_offset"]),
                        "raw_payload": str(rec.get("raw_payload") or "")[:1024],
                        "raw_record": rec["raw_record"],
                        "tenant_id": rec_tenant,
                    }
                )
            else:
                cleaned["tenant_id"] = rec_tenant
                valid_candidates.append(cleaned)

        part_info, dlq_to_publish, updated_meta = job_store.commit_batch(
            file_index=int(batch["file_index"]),
            expected_byte_offset=int(batch["expected_byte_offset"]),
            next_byte_offset=int(batch["next_byte_offset"]),
            next_line_no=int(batch["next_line_no"]),
            is_eof=bool(batch["is_eof"]),
            valid_candidates=valid_candidates,
            dlq_candidates=dlq_candidates,
            delta_total_frames=int(batch["delta_total_frames"]),
            delta_control_frames=int(batch["delta_control_frames"]),
            delta_corrupt_frames=int(batch["delta_corrupt_frames"]),
            delta_encoding_fallbacks=int(batch["delta_encoding_fallbacks"]),
        )
        self.hub_store.sync_job_stats(job_id, updated_meta)
        return part_info, dlq_to_publish, updated_meta

    async def run_job(
        self,
        job_id: str,
        sources: list[str],
        job_max_concurrency: int,
        job_tenant_id: str = DEFAULT_TENANT,
    ) -> None:
        """执行单个作业的四阶段流水线（支持崩溃后外箱补传与断点精准续传）。"""
        effective_conc = max(1, min(self.server_max_concurrency, job_max_concurrency))
        dlq_pub_sem = asyncio.Semaphore(min(8, max(2, effective_conc * 2)))
        job_store = await self._run_sync(self.hub_store.acquire_job_store, job_id)
        try:
            await self._run_sync(self.hub_store.update_job_status, job_id, "running")
            expanded = await self._run_sync(expand_sources, sources)
            checkpoints = await self._run_sync(job_store.ensure_files, expanded)

            # 1) 故障恢复外箱补传：优先清空崩溃前已提交事务但尚未确认落盘的分片与未发布死信
            pending_parts = await self._run_sync(job_store.get_pending_parts)
            if pending_parts:
                part_sem = asyncio.Semaphore(effective_conc)

                async def _drain_part(p: dict[str, Any]) -> None:
                    async with part_sem:
                        self.metrics.stages["aggregate_sink"]["inflight"] += 1
                        try:
                            await self._upload_part(job_id, job_store, p)
                            self.metrics.stages["aggregate_sink"]["processed"] += int(p["record_count"])
                        finally:
                            self.metrics.stages["aggregate_sink"]["inflight"] -= 1

                await asyncio.gather(*(_drain_part(p) for p in pending_parts))

            unpub_dlq = await self._run_sync(job_store.get_unpublished_dlq)
            if unpub_dlq:
                await self._publish_dlq_batch(job_id, job_store, unpub_dlq, dlq_pub_sem)

            meta_after_drain = await self._run_sync(job_store.get_meta)
            if meta_after_drain:
                await self._run_sync(self.hub_store.sync_job_stats, job_id, meta_after_drain)

            # 2) 处理所有未完成文件（四阶段有界队列流水线）
            todo_files = [cp for cp in checkpoints if int(cp["done"]) == 0]
            if todo_files:
                q_cap = max(4, effective_conc * 2)
                parsed_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=q_cap)
                sink_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=q_cap)
                file_sem = asyncio.Semaphore(effective_conc)
                fatal_err: list[BaseException] = []

                async def _ingest_parse_file(cp: dict[str, Any]) -> None:
                    async with file_sem:
                        reader = await self._run_sync(_FileBatchReader, cp)
                        try:
                            while True:
                                self.metrics.stages["ingest"]["inflight"] += 1
                                self.metrics.stages["parse"]["inflight"] += 1
                                try:
                                    batch = await self._run_sync(reader.read_next_batch, BATCH_SIZE)
                                finally:
                                    self.metrics.stages["ingest"]["inflight"] -= 1
                                    self.metrics.stages["parse"]["inflight"] -= 1
                                if batch is None:
                                    break
                                rec_cnt = len(batch["records"])
                                self.metrics.stages["ingest"]["processed"] += 1
                                self.metrics.stages["parse"]["processed"] += rec_cnt
                                await parsed_q.put(batch)
                                if batch["is_eof"]:
                                    break
                        finally:
                            await self._run_sync(reader.close)

                async def _producer_coordinator() -> None:
                    try:
                        await asyncio.gather(*(_ingest_parse_file(cp) for cp in todo_files))
                    except BaseException as exc:
                        fatal_err.append(exc)
                        raise
                    await parsed_q.put(None)

                async def _clean_dedup_worker() -> None:
                    try:
                        while True:
                            batch = await parsed_q.get()
                            if batch is None:
                                break
                            rec_cnt = len(batch["records"])
                            self.metrics.stages["clean_dedup"]["inflight"] += max(1, rec_cnt)
                            try:
                                part_info, dlq_items, _meta = await self._run_sync(
                                    self._clean_and_commit_sync, job_id, job_tenant_id, job_store, batch
                                )
                            finally:
                                self.metrics.stages["clean_dedup"]["inflight"] -= max(1, rec_cnt)
                            self.metrics.stages["clean_dedup"]["processed"] += rec_cnt
                            if part_info is not None or dlq_items:
                                await sink_q.put({"part": part_info, "dlq": dlq_items})
                    except BaseException as exc:
                        fatal_err.append(exc)
                        raise
                    for _ in range(effective_conc):
                        await sink_q.put(None)

                async def _sink_worker() -> None:
                    try:
                        while True:
                            item = await sink_q.get()
                            if item is None:
                                break
                            part = item["part"]
                            dlq_items = item["dlq"]
                            self.metrics.stages["aggregate_sink"]["inflight"] += 1
                            try:
                                tasks: list[asyncio.Future[Any] | Any] = []
                                if part is not None:
                                    tasks.append(self._upload_part(job_id, job_store, part))
                                if dlq_items:
                                    tasks.append(
                                        self._publish_dlq_batch(job_id, job_store, dlq_items, dlq_pub_sem)
                                    )
                                if tasks:
                                    await asyncio.gather(*tasks)
                                done_cnt = (int(part["record_count"]) if part is not None else 0) + len(dlq_items)
                                self.metrics.stages["aggregate_sink"]["processed"] += done_cnt
                            finally:
                                self.metrics.stages["aggregate_sink"]["inflight"] -= 1
                    except BaseException as exc:
                        fatal_err.append(exc)
                        raise

                prod_task = asyncio.create_task(_producer_coordinator())
                clean_task = asyncio.create_task(_clean_dedup_worker())
                sink_tasks = [asyncio.create_task(_sink_worker()) for _ in range(effective_conc)]
                all_tasks = [prod_task, clean_task, *sink_tasks]

                done, pending = await asyncio.wait(all_tasks, return_when=asyncio.FIRST_EXCEPTION)
                first_exc: BaseException | None = None
                for t in done:
                    if not t.cancelled() and t.exception() is not None:
                        first_exc = t.exception()
                        break
                if first_exc is not None:
                    for t in pending:
                        t.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    raise first_exc
                if pending:
                    await asyncio.gather(*pending)
                if fatal_err:
                    raise fatal_err[0]

            # 3) 写入最终 summary.json 并更新终态
            await self._upload_summary(job_id, status_override="completed")
            await self._run_sync(self.hub_store.update_job_status, job_id, "completed", completed=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._run_sync(
                self.hub_store.update_job_status, job_id, "failed", error_message=str(exc)
            )
            raise
        finally:
            await self._run_sync(self.hub_store.release_job_store, job_id)

    async def replay_dlq(
        self,
        job_id: str,
        *,
        job_tenant_id: str = DEFAULT_TENANT,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        dry_run: bool = False,
        override_fixes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """按作业粒度串行加锁执行死信幂等重放，杜绝并发重放重复写盘与计数竞态。"""
        lock = self._get_replay_lock(job_id)
        async with lock:
            job_store = await self._run_sync(self.hub_store.acquire_job_store, job_id)
            try:
                result, part_info, updated_meta = await self._run_sync(
                    job_store.apply_dlq_replay,
                    clean_fn=clean_record,
                    job_tenant_id=job_tenant_id,
                    error_code=error_code,
                    stage=stage,
                    dlq_ids=dlq_ids,
                    dry_run=dry_run,
                    override_fixes=override_fixes,
                )
                if not dry_run:
                    if result["resolved"] > 0:
                        await self._run_sync(self.hub_store.sync_job_stats, job_id, updated_meta)
                    # 清空本次重放及任何历史中断残留的 pending_parts 外箱分片
                    pending = await self._run_sync(job_store.get_pending_parts)
                    if pending:
                        for p in pending:
                            await self._upload_part(job_id, job_store, p)
                    elif part_info is not None:
                        await self._upload_part(job_id, job_store, part_info)
                    if result["resolved"] > 0 or pending:
                        # 重放后若作业已完成，刷新对象存储中的 summary.json（带内容哈希幂等键与 504 校验）
                        job_rec, _ver = await self._run_sync(self.hub_store.get_job_with_version, job_id)
                        if job_rec is not None and job_rec["status"] == "completed":
                            await self._upload_summary(job_id, status_override="completed")
                return result
            finally:
                await self._run_sync(self.hub_store.release_job_store, job_id)
