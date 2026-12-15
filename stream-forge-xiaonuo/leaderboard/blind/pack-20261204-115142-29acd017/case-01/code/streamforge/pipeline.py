# -*- coding: utf-8 -*-
"""模块二：大规模数据清洗、幂等去重与多阶段异步任务流水线（streamforge.pipeline）。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Iterator

from streamforge.clients import BrokerClient, ObjectStoreClient
from streamforge.parser import _iter_binary_frames_core, _iter_text_records_core, is_valid_tenant_id
from streamforge.storage import StateStore, make_dlq_id, utc_now_iso

_NUMERIC_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_THOUSANDS_RE = re.compile(r"^[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?(?:[eE][+-]?\d+)?$")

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

BATCH_SIZE = 1000


def _pick_alias(raw: dict[str, Any], aliases: tuple[str, ...]) -> tuple[bool, Any]:
    for key in aliases:
        if key in raw and raw[key] is not None:
            return True, raw[key]
    return False, None


def _parse_timestamp(raw_ts: Any) -> str | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None

    dt: datetime | None = None
    if isinstance(raw_ts, (int, float)):
        if not math.isfinite(raw_ts):
            return None
        val = float(raw_ts)
        if abs(val) > 1e11:
            val /= 1000.0
        try:
            dt = datetime.fromtimestamp(val, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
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
            except (OverflowError, OSError, ValueError):
                return None
        else:
            # 支持 YYYY/MM/DD HH:MM:SS（默认 UTC）
            if "/" in s:
                for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M:%S.%f", "%Y/%m/%dT%H:%M:%S"):
                    try:
                        dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
                        break
                    except ValueError:
                        continue
            if dt is None:
                try:
                    dt = datetime.fromisoformat(s)
                except ValueError:
                    return None
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
    else:
        return None

    if dt is None:
        return None
    dt_utc = dt.astimezone(timezone.utc)
    if not (2000 <= dt_utc.year <= 2100):
        return None
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")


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

    if not math.isfinite(v) or abs(v) > 1e9:
        return None
    return v


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """按 CONTRACT.md 第 2.1 节清洗并标准化单条记录。

    返回 (normalized_record, error_code, error_message)。
    """
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_RECORD", "record must be a JSON object or key-value map"

    # 1. event_id
    found, raw_eid = _pick_alias(raw_record, ("event_id", "id"))
    if not found or not isinstance(raw_eid, str) or not raw_eid.strip():
        return None, "ERR_MISSING_EVENT_ID", "missing or empty event_id"
    event_id = raw_eid.strip()

    # 2. device_id
    found, raw_dev = _pick_alias(raw_record, ("device_id", "device", "dev_id"))
    if not found or not isinstance(raw_dev, str) or not raw_dev.strip():
        return None, "ERR_MISSING_DEVICE", "missing or empty device_id"
    device_id = raw_dev.strip().upper()

    # 3. ts
    found, raw_ts = _pick_alias(raw_record, ("ts", "timestamp", "time"))
    if not found:
        return None, "ERR_INVALID_TS", "missing timestamp"
    ts_utc = _parse_timestamp(raw_ts)
    if ts_utc is None:
        return None, "ERR_INVALID_TS", f"invalid timestamp: {raw_ts!r}"

    # 4. metric
    found, raw_metric = _pick_alias(raw_record, ("metric", "name"))
    if not found or not isinstance(raw_metric, str) or not raw_metric.strip():
        return None, "ERR_MISSING_METRIC", "missing or empty metric"
    metric = raw_metric.strip().lower()

    # 5. value & unit
    found, raw_val = _pick_alias(raw_record, ("value", "val"))
    if not found:
        return None, "ERR_INVALID_VALUE", "missing value"
    val = _parse_numeric_value(raw_val)
    if val is None:
        return None, "ERR_INVALID_VALUE", f"invalid numeric value: {raw_val!r}"

    raw_unit = raw_record.get("unit")
    if raw_unit is None:
        unit = ""
    elif isinstance(raw_unit, str):
        unit = raw_unit.strip()
    else:
        unit = str(raw_unit).strip()

    unit_lower = unit.lower()
    if metric == "temp":
        if unit_lower in ("f", "fahrenheit"):
            val = round((val - 32.0) * 5.0 / 9.0, 4)
            unit = "C"
        elif unit_lower in ("c", "celsius"):
            val = round(val, 4)
            unit = "C"
        else:
            val = round(val, 4)
        if not (-100.0 <= val <= 300.0):
            return None, "ERR_INVALID_VALUE", f"temp out of range [-100, 300]: {val}"
    elif metric == "latency_ms":
        if unit_lower in ("s", "sec"):
            val = round(val * 1000.0, 4)
            unit = "ms"
        elif unit_lower == "ms":
            val = round(val, 4)
            unit = "ms"
        else:
            val = round(val, 4)
    elif metric == "voltage":
        if unit_lower == "mv":
            val = round(val / 1000.0, 4)
            unit = "V"
        elif unit_lower == "v":
            val = round(val, 4)
            unit = "V"
        else:
            val = round(val, 4)
    else:
        val = round(val, 4)

    if val == 0.0:
        val = 0.0

    # 6. level
    found, raw_lvl = _pick_alias(raw_record, ("level", "severity", "lvl"))
    if not found or (isinstance(raw_lvl, str) and not raw_lvl.strip()):
        level = "INFO"
    elif not isinstance(raw_lvl, str):
        return None, "ERR_INVALID_LEVEL", f"invalid level type: {type(raw_lvl).__name__}"
    else:
        mapped = _LEVEL_MAP.get(raw_lvl.strip().upper())
        if mapped is None:
            return None, "ERR_INVALID_LEVEL", f"unknown level: {raw_lvl!r}"
        level = mapped

    # 7. region
    found, raw_region = _pick_alias(raw_record, ("region", "zone"))
    if not found or (isinstance(raw_region, str) and not raw_region.strip()):
        region = "UNKNOWN"
    elif isinstance(raw_region, str):
        region = raw_region.strip()
    else:
        region = str(raw_region).strip() or "UNKNOWN"

    return (
        {
            "event_id": event_id,
            "device_id": device_id,
            "ts": ts_utc,
            "metric": metric,
            "value": val,
            "unit": unit,
            "level": level,
            "region": region,
        },
        None,
        None,
    )


class StageMetrics:
    """四阶段流水线处理计数与在途计数。"""

    def __init__(self) -> None:
        self._stages: dict[str, dict[str, int]] = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    def inc_inflight(self, stage: str, delta: int = 1) -> None:
        self._stages[stage]["inflight"] = max(0, self._stages[stage]["inflight"] + delta)

    def inc_processed(self, stage: str, delta: int = 1) -> None:
        self._stages[stage]["processed"] += delta

    def snapshot(self) -> dict[str, dict[str, int]]:
        return {k: dict(v) for k, v in self._stages.items()}


class _FileBatchReader:
    """带状态的文件流式分批读取器（在工作线程中增量推进，避免一次加载大文件）。"""

    def __init__(
        self,
        *,
        job_id: str,
        job_tenant_id: str,
        file_index: int,
        file_path: str,
        source_file: str,
        file_type: str,
        start_offset: int,
        batch_size: int = BATCH_SIZE,
    ) -> None:
        self.job_id = job_id
        self.job_tenant_id = job_tenant_id
        self.file_index = file_index
        self.file_path = Path(file_path)
        self.source_file = source_file
        self.file_type = file_type
        self.current_offset = start_offset
        self.batch_size = batch_size
        self._iter: Iterator[dict[str, Any]] | None = None
        self.eof = False

    def _ensure_iter(self) -> Iterator[dict[str, Any]]:
        if self._iter is None:
            if self.file_type == "binary":
                self._iter = _iter_binary_frames_core(
                    self.file_path,
                    start_offset=self.current_offset,
                    include_meta=True,
                )
            else:
                self._iter = _iter_text_records_core(
                    self.file_path,
                    start_line=self.current_offset,
                    include_meta=True,
                )
        return self._iter

    def read_next_batch(self) -> dict[str, Any] | None:
        """读取并清洗下一批最多 batch_size 条记录，返回待提交的批次结构。"""
        if self.eof:
            return None

        it = self._ensure_iter()
        expected_offset = self.current_offset
        new_offset = expected_offset
        cleaned: list[dict[str, Any]] = []
        dlq_items: list[dict[str, Any]] = []
        d_total_frames = 0
        d_control_frames = 0
        d_corrupt_frames = 0
        d_enc_fallbacks = 0
        records_seen = 0
        now = utc_now_iso()

        while records_seen < self.batch_size:
            try:
                item = next(it)
            except StopIteration:
                self.eof = True
                break

            new_offset = int(item.get("_end_offset", new_offset))
            d_total_frames += int(item.get("_delta_total_frames", 0))
            d_control_frames += int(item.get("_delta_control_frames", 0))
            d_corrupt_frames += int(item.get("_delta_corrupt_frames", 0))
            d_enc_fallbacks += int(item.get("_delta_encoding_fallbacks", 0))

            if item.get("_meta_only"):
                continue

            records_seen += 1
            parse_error = item.get("parse_error")
            source_offset = int(item.get("source_offset", 0))
            raw_payload = str(item.get("raw_payload", ""))[:1024]
            raw_record = item.get("raw_record")

            if parse_error:
                dlq_items.append(
                    {
                        "dlq_id": make_dlq_id(self.job_id, "parse", self.source_file, source_offset, parse_error),
                        "job_id": self.job_id,
                        "stage": "parse",
                        "error_code": parse_error,
                        "error_message": f"failed to parse payload: {parse_error}",
                        "source_file": self.source_file,
                        "source_offset": source_offset,
                        "raw_payload": raw_payload,
                        "raw_record": raw_record,
                        "created_at": now,
                        "replayed": False,
                        "replay_attempts": 0,
                    }
                )
            else:
                norm, err_code, err_msg = clean_record(raw_record)
                if err_code is not None or norm is None:
                    code = err_code or "ERR_CLEAN_FAILED"
                    dlq_items.append(
                        {
                            "dlq_id": make_dlq_id(self.job_id, "clean", self.source_file, source_offset, code),
                            "job_id": self.job_id,
                            "stage": "clean",
                            "error_code": code,
                            "error_message": err_msg or code,
                            "source_file": self.source_file,
                            "source_offset": source_offset,
                            "raw_payload": raw_payload,
                            "raw_record": raw_record,
                            "created_at": now,
                            "replayed": False,
                            "replay_attempts": 0,
                        }
                    )
                else:
                    # Stage 2 洁净记录附加 tenant_id：SFB2 优先帧头 tenant_id；SFB1/文本若含合法 tenant_id 则沿用，否则取作业 tenant_id
                    if item.get("protocol_version") == 2 and is_valid_tenant_id(item.get("tenant_id")):
                        rec_tenant = str(item["tenant_id"])
                    elif isinstance(raw_record, dict) and is_valid_tenant_id(raw_record.get("tenant_id")):
                        rec_tenant = str(raw_record["tenant_id"])
                    else:
                        rec_tenant = self.job_tenant_id
                    norm["tenant_id"] = rec_tenant
                    cleaned.append(norm)

        self.current_offset = new_offset
        return {
            "file_index": self.file_index,
            "expected_offset": expected_offset,
            "new_offset": new_offset,
            "file_completed": self.eof,
            "records_seen": records_seen,
            "cleaned_candidates": cleaned,
            "dlq_items": dlq_items,
            "delta_total_frames": d_total_frames,
            "delta_control_frames": d_control_frames,
            "delta_corrupt_frames": d_corrupt_frames,
            "delta_encoding_fallbacks": d_enc_fallbacks,
        }

    def close(self) -> None:
        if self._iter is not None:
            close_fn = getattr(self._iter, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
            self._iter = None


class JobPipelineExecutor:
    """多阶段异步作业执行引擎（含断点 Outbox 恢复、有界背压流水线、并发死信重放）。"""

    def __init__(
        self,
        *,
        store: StateStore,
        broker: BrokerClient,
        objectstore: ObjectStoreClient,
        bucket: str,
        server_max_concurrency: int,
        stage_metrics: StageMetrics,
    ) -> None:
        self.store = store
        self.broker = broker
        self.objectstore = objectstore
        self.bucket = bucket
        self.server_max_concurrency = max(1, int(server_max_concurrency))
        self.stage_metrics = stage_metrics
        self._replay_locks: dict[str, asyncio.Lock] = {}

    def _get_replay_lock(self, job_id: str) -> asyncio.Lock:
        lock = self._replay_locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._replay_locks[job_id] = lock
        return lock

    async def _flush_single_sink(self, sink: dict[str, Any]) -> None:
        self.stage_metrics.inc_inflight("aggregate_sink", 1)
        try:
            await self.objectstore.put_object(
                self.bucket,
                sink["object_key"],
                sink["payload_bytes"],
                expected_sha256=sink["payload_sha256"],
            )
            await self.store.delete_pending_sink(sink["sink_id"])
            self.stage_metrics.inc_processed("aggregate_sink", 1)
        finally:
            self.stage_metrics.inc_inflight("aggregate_sink", -1)

    async def _publish_dlq_batch(self, job_id: str, dlq_items: list[dict[str, Any]]) -> None:
        if not dlq_items:
            return
        topic = f"dlq:{job_id}"
        sem = asyncio.Semaphore(8)

        async def _pub_one(item: dict[str, Any]) -> str:
            async with sem:
                await self.broker.publish(
                    topic,
                    item,
                    idempotency_key=item["dlq_id"],
                    propagate_429=False,
                )
                return str(item["dlq_id"])

        # 分块并发发布，避免超大 DLQ 批次瞬间创建过多协程
        chunk_size = 32
        for i in range(0, len(dlq_items), chunk_size):
            chunk = dlq_items[i : i + chunk_size]
            published_ids = await asyncio.gather(*(_pub_one(it) for it in chunk))
            await self.store.mark_dlq_published(job_id, list(published_ids))

    async def flush_outbox(self, job_id: str) -> None:
        """恢复并刷清本作业所有尚未落盘的 pending_sinks 与未发布至 Broker 的 DLQ 记录。"""
        pending_sinks = await self.store.list_pending_sinks(job_id)
        for sink in pending_sinks:
            await self._flush_single_sink(sink)

        while True:
            unpublished = await self.store.list_unpublished_dlq(job_id, limit=256)
            if not unpublished:
                break
            await self._publish_dlq_batch(job_id, unpublished)

    async def write_summary_object(self, job_id: str, *, force_status: str | None = None) -> None:
        summary, _, _ = await self.store.get_summary(job_id)
        if summary is None:
            return
        if force_status is not None:
            summary["status"] = force_status
        summary["degraded_cache"] = False
        body = json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8")
        sha256 = hashlib.sha256(body).hexdigest()
        await self.objectstore.put_object(
            self.bucket,
            f"jobs/{job_id}/summary.json",
            body,
            expected_sha256=sha256,
        )

    async def run_job(self, job_id: str) -> None:
        meta = await self.store.get_job_meta(job_id)
        if meta is None or meta["status"] == "completed":
            return

        job_tenant_id = str(meta.get("tenant_id") or "default")
        await self.store.set_job_status(job_id, "running")
        eff_conc = max(1, min(int(meta["max_concurrency"]), self.server_max_concurrency))

        try:
            # 1) 强杀恢复第一优先级：先刷清 Outbox（pending_sinks + unpublished DLQ）
            await self.flush_outbox(job_id)

            # 2) 拉取未完成文件，按有界流水线并行推进
            pending_files = await self.store.get_pending_files(job_id)
            if pending_files:
                commit_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=max(4, eff_conc * 2))
                sink_q: asyncio.Queue[tuple[dict[str, Any] | None, list[dict[str, Any]]] | None] = asyncio.Queue(
                    maxsize=max(4, eff_conc * 2)
                )
                cancel_ev = asyncio.Event()
                file_sem = asyncio.Semaphore(eff_conc)

                async def _file_producer(finfo: dict[str, Any]) -> None:
                    async with file_sem:
                        if cancel_ev.is_set():
                            return
                        reader = _FileBatchReader(
                            job_id=job_id,
                            job_tenant_id=job_tenant_id,
                            file_index=int(finfo["file_index"]),
                            file_path=str(finfo["file_path"]),
                            source_file=str(finfo["source_file"]),
                            file_type=str(finfo["file_type"]),
                            start_offset=int(finfo["current_offset"]),
                        )
                        try:
                            while not cancel_ev.is_set():
                                self.stage_metrics.inc_inflight("ingest", 1)
                                self.stage_metrics.inc_inflight("parse", 1)
                                try:
                                    batch = await asyncio.to_thread(reader.read_next_batch)
                                finally:
                                    self.stage_metrics.inc_inflight("ingest", -1)
                                    self.stage_metrics.inc_inflight("parse", -1)
                                if batch is None:
                                    break
                                rec_cnt = int(batch["records_seen"])
                                if rec_cnt > 0:
                                    self.stage_metrics.inc_processed("ingest", rec_cnt)
                                    self.stage_metrics.inc_processed("parse", rec_cnt)
                                await commit_q.put(batch)
                                if batch["file_completed"]:
                                    break
                        finally:
                            await asyncio.to_thread(reader.close)

                async def _commit_stage() -> None:
                    while True:
                        batch = await commit_q.get()
                        if batch is None:
                            commit_q.task_done()
                            break
                        self.stage_metrics.inc_inflight("clean_dedup", 1)
                        try:
                            res = await self.store.commit_batch(
                                job_id=job_id,
                                file_index=batch["file_index"],
                                expected_offset=batch["expected_offset"],
                                new_offset=batch["new_offset"],
                                file_completed=batch["file_completed"],
                                cleaned_candidates=batch["cleaned_candidates"],
                                dlq_items=batch["dlq_items"],
                                delta_total_frames=batch["delta_total_frames"],
                                delta_control_frames=batch["delta_control_frames"],
                                delta_corrupt_frames=batch["delta_corrupt_frames"],
                                delta_encoding_fallbacks=batch["delta_encoding_fallbacks"],
                            )
                            processed_cnt = int(res["valid_added"]) + int(res["dup_added"]) + int(res["dlq_added"])
                            if processed_cnt > 0:
                                self.stage_metrics.inc_processed("clean_dedup", processed_cnt)
                            if not res["skipped"] and (res["sink"] is not None or res["dlq_to_publish"]):
                                await sink_q.put((res["sink"], res["dlq_to_publish"]))
                        finally:
                            self.stage_metrics.inc_inflight("clean_dedup", -1)
                            commit_q.task_done()

                async def _sink_worker() -> None:
                    while True:
                        item = await sink_q.get()
                        if item is None:
                            sink_q.task_done()
                            break
                        sink_info, dlq_to_pub = item
                        try:
                            if sink_info is not None:
                                await self._flush_single_sink(sink_info)
                            if dlq_to_pub:
                                await self._publish_dlq_batch(job_id, dlq_to_pub)
                        finally:
                            sink_q.task_done()

                commit_task = asyncio.create_task(_commit_stage())
                sink_tasks = [asyncio.create_task(_sink_worker()) for _ in range(eff_conc)]
                producer_tasks = [asyncio.create_task(_file_producer(fi)) for fi in pending_files]
                all_tasks = [*producer_tasks, commit_task, *sink_tasks]
                first_exc: list[BaseException] = []

                def _on_stage_done(t: asyncio.Task[Any]) -> None:
                    if t.cancelled():
                        return
                    exc = t.exception()
                    if exc is not None:
                        if not first_exc:
                            first_exc.append(exc)
                        cancel_ev.set()
                        for other in all_tasks:
                            if not other.done():
                                other.cancel()

                for t in all_tasks:
                    t.add_done_callback(_on_stage_done)

                try:
                    await asyncio.gather(*producer_tasks)
                    if not first_exc:
                        await commit_q.put(None)
                        await commit_task
                    if not first_exc:
                        for _ in sink_tasks:
                            await sink_q.put(None)
                        await asyncio.gather(*sink_tasks)
                except BaseException:
                    cancel_ev.set()
                    for t in all_tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*all_tasks, return_exceptions=True)
                    if first_exc:
                        raise first_exc[0]
                    raise

                if first_exc:
                    raise first_exc[0]

            # 3) 最终 Outbox 兜底检查，确保全部洁净分片与 DLQ 均已成功送达
            await self.flush_outbox(job_id)

            # 4) 先落盘最终 summary.json，再原子标记作业 completed（避免调用方见到 completed 时 summary 尚未就绪）
            await self.write_summary_object(job_id, force_status="completed")
            await self.store.set_job_status(job_id, "completed")
        except asyncio.CancelledError:
            # 停机取消不标记 failed，留待重启后断点续跑
            raise
        except Exception as exc:
            await self.store.set_job_status(job_id, "failed", error_message=str(exc)[:500])
            raise

    async def replay_dlq(
        self,
        job_id: str,
        *,
        error_code: str | None = None,
        stage: str | None = None,
        dlq_ids: list[str] | None = None,
        dry_run: bool = False,
        override_fixes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """受每作业异步互斥锁 + SQLite 原子条件更新双重保护的幂等死信重放。"""
        lock = self._get_replay_lock(job_id)
        async with lock:
            meta = await self.store.get_job_meta(job_id)
            job_tenant_id = str(meta.get("tenant_id") or "default") if meta else "default"
            _, rows = await self.store.query_dlq(
                job_id,
                error_code=error_code,
                stage=stage,
                dlq_ids=dlq_ids,
                limit=None,
                offset=0,
            )

            matched = len(rows)
            skipped_already = sum(1 for r in rows if r["replayed"])
            candidates = [r for r in rows if not r["replayed"]]

            resolved_pairs: list[tuple[str, dict[str, Any]]] = []
            failed_ids: list[str] = []

            for r in candidates:
                base_rec = r.get("raw_record")
                merged: dict[str, Any] | None
                if isinstance(base_rec, dict):
                    merged = dict(base_rec)
                    if override_fixes:
                        merged.update(override_fixes)
                elif override_fixes:
                    merged = dict(override_fixes)
                else:
                    merged = None

                if merged is None:
                    failed_ids.append(str(r["dlq_id"]))
                    continue

                norm, err_code, _err_msg = clean_record(merged)
                if err_code is not None or norm is None:
                    failed_ids.append(str(r["dlq_id"]))
                else:
                    rec_tenant = str(merged["tenant_id"]) if is_valid_tenant_id(merged.get("tenant_id")) else job_tenant_id
                    norm["tenant_id"] = rec_tenant
                    resolved_pairs.append((str(r["dlq_id"]), norm))

            if dry_run:
                return {
                    "job_id": job_id,
                    "matched": matched,
                    "replayed": len(candidates),
                    "resolved": len(resolved_pairs),
                    "still_failed": len(failed_ids),
                    "skipped_already_replayed": skipped_already,
                    "dry_run": True,
                }

            commit_res = await self.store.commit_dlq_replay(
                job_id=job_id,
                resolved_pairs=resolved_pairs,
                failed_dlq_ids=failed_ids,
            )

            sink_info = commit_res["sink"]
            if sink_info is not None:
                await self._flush_single_sink(sink_info)

            # 若作业已完成且本次有记录被修复，覆盖更新对象存储中的 summary.json
            if commit_res["resolved_count"] > 0 and commit_res["job_status"] == "completed":
                await self.write_summary_object(job_id, force_status="completed")

            actual_skipped = skipped_already + int(commit_res["skipped_race"])
            actual_resolved = int(commit_res["resolved_count"])
            actual_failed = len(failed_ids)
            return {
                "job_id": job_id,
                "matched": matched,
                "replayed": actual_resolved + actual_failed,
                "resolved": actual_resolved,
                "still_failed": actual_failed,
                "skipped_already_replayed": actual_skipped,
                "dry_run": False,
            }
