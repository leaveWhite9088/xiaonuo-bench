# -*- coding: utf-8 -*-
"""模块二：大规模数据清洗、幂等去重与异步任务流水线。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import math
import re
from typing import Any, Awaitable, Callable

from streamforge.clients import BrokerClient, ObjectStoreClient
from streamforge.parser import (
    is_valid_tenant_id,
    iter_binary_frames_from_offset,
    iter_text_records_from_offset,
)
from streamforge.storage import StateStore, make_dlq_id, utc_now_iso

_NUMERIC_STR_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_SLASH_TS_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})\s+(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?$")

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


def _pick_field(raw: dict[str, Any], aliases: tuple[str, ...]) -> tuple[bool, Any]:
    for key in aliases:
        if key in raw and raw[key] is not None:
            return True, raw[key]
    return False, None


def _parse_timestamp(raw_ts: Any) -> str | None:
    if isinstance(raw_ts, bool) or raw_ts is None:
        return None

    dt: datetime | None = None
    if isinstance(raw_ts, (int, float)):
        if not math.isfinite(float(raw_ts)):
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
        if _NUMERIC_STR_RE.match(s):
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
                    return None
            else:
                try:
                    iso = s
                    if iso.endswith(("Z", "z")):
                        iso = iso[:-1] + "+00:00"
                    parsed = datetime.fromisoformat(iso)
                    if parsed.tzinfo is None:
                        dt = parsed.replace(tzinfo=timezone.utc)
                    else:
                        dt = parsed.astimezone(timezone.utc)
                except ValueError:
                    return None
    else:
        return None

    if dt is None or dt.year < 2000 or dt.year > 2100:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_value(raw_val: Any) -> float | None:
    if isinstance(raw_val, bool) or raw_val is None:
        return None
    if isinstance(raw_val, (int, float)):
        val = float(raw_val)
    elif isinstance(raw_val, str):
        s = raw_val.strip().replace(",", "")
        if not s:
            return None
        if s.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
            return None
        try:
            val = float(s)
        except ValueError:
            return None
    else:
        return None

    if not math.isfinite(val) or abs(val) > 1e9:
        return None
    return val


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """按 CONTRACT.md 第 2.1 节执行字段别名归一、时间标准化、单位换算与范围校验。

    返回 (normalized_record, error_code, error_message)。
    """
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_RECORD", "raw_record must be a JSON object"

    # 1. event_id
    found, raw_eid = _pick_field(raw_record, ("event_id", "id"))
    if not found or not isinstance(raw_eid, str) or not raw_eid.strip():
        return None, "ERR_MISSING_EVENT_ID", "missing or empty event_id"
    event_id = raw_eid.strip()

    # 2. device_id
    found, raw_dev = _pick_field(raw_record, ("device_id", "device", "dev_id"))
    if not found or not isinstance(raw_dev, str) or not raw_dev.strip():
        return None, "ERR_MISSING_DEVICE", "missing or empty device_id"
    device_id = raw_dev.strip().upper()

    # 3. ts
    found, raw_ts = _pick_field(raw_record, ("ts", "timestamp", "time"))
    if not found:
        return None, "ERR_INVALID_TS", "missing timestamp"
    ts_iso = _parse_timestamp(raw_ts)
    if ts_iso is None:
        return None, "ERR_INVALID_TS", f"invalid timestamp: {raw_ts!r}"

    # 4. metric
    found, raw_metric = _pick_field(raw_record, ("metric", "name"))
    if not found or not isinstance(raw_metric, str) or not raw_metric.strip():
        return None, "ERR_MISSING_METRIC", "missing or empty metric"
    metric = raw_metric.strip().lower()

    # 5. value
    found, raw_val = _pick_field(raw_record, ("value", "val"))
    if not found:
        return None, "ERR_INVALID_VALUE", "missing value"
    val = _parse_value(raw_val)
    if val is None:
        return None, "ERR_INVALID_VALUE", f"invalid value: {raw_val!r}"

    # 6. unit & 单位换算
    raw_unit = raw_record.get("unit")
    unit = raw_unit.strip() if isinstance(raw_unit, str) else ("" if raw_unit is None else str(raw_unit).strip())
    unit_lower = unit.lower()

    if metric == "temp":
        if unit_lower in ("f", "fahrenheit"):
            val = (val - 32.0) * 5.0 / 9.0
            unit = "C"
        elif unit_lower in ("c", "celsius"):
            unit = "C"
    elif metric == "latency_ms":
        if unit_lower in ("s", "sec"):
            val = val * 1000.0
            unit = "ms"
        elif unit_lower == "ms":
            unit = "ms"
    elif metric == "voltage":
        if unit_lower == "mv":
            val = val / 1000.0
            unit = "V"
        elif unit_lower == "v":
            unit = "V"

    val = round(val, 4)
    if val == -0.0:
        val = 0.0

    if metric == "temp" and not (-100.0 <= val <= 300.0):
        return None, "ERR_INVALID_VALUE", f"temp value out of range [-100, 300]: {val}"

    # 7. level
    found, raw_level = _pick_field(raw_record, ("level", "severity", "lvl"))
    if not found:
        level = "INFO"
    elif isinstance(raw_level, str):
        lvl_s = raw_level.strip().upper()
        if not lvl_s:
            level = "INFO"
        elif lvl_s in _LEVEL_MAP:
            level = _LEVEL_MAP[lvl_s]
        else:
            return None, "ERR_INVALID_LEVEL", f"invalid level: {raw_level!r}"
    else:
        return None, "ERR_INVALID_LEVEL", f"invalid level type: {type(raw_level).__name__}"

    # 8. region
    found, raw_region = _pick_field(raw_record, ("region", "zone"))
    if not found or not isinstance(raw_region, str) or not raw_region.strip():
        region = "UNKNOWN"
    else:
        region = raw_region.strip()

    normalized = {
        "event_id": event_id,
        "device_id": device_id,
        "ts": ts_iso,
        "metric": metric,
        "value": val,
        "unit": unit,
        "level": level,
        "region": region,
    }
    return normalized, None, None


class StageCounter:
    def __init__(self) -> None:
        self.processed: int = 0
        self.inflight: int = 0

    def to_dict(self) -> dict[str, int]:
        return {"processed": self.processed, "inflight": self.inflight}


class PipelineMetrics:
    def __init__(self) -> None:
        self.ingest = StageCounter()
        self.parse = StageCounter()
        self.clean_dedup = StageCounter()
        self.aggregate_sink = StageCounter()

    def to_dict(self) -> dict[str, dict[str, int]]:
        return {
            "ingest": self.ingest.to_dict(),
            "parse": self.parse.to_dict(),
            "clean_dedup": self.clean_dedup.to_dict(),
            "aggregate_sink": self.aggregate_sink.to_dict(),
        }


class JobPipelineRunner:
    """多阶段异步流水线执行器：支持分批事务检查点、强杀零丢零重恢复、并发文件处理与 DLQ 幂等重放。"""

    def __init__(
        self,
        *,
        store: StateStore,
        broker: BrokerClient,
        objectstore: ObjectStoreClient,
        bucket: str,
        metrics: PipelineMetrics,
        max_concurrency: int = 4,
        batch_size: int = 1000,
        on_job_updated: Callable[[str, int], Awaitable[None]] | None = None,
    ) -> None:
        self.store = store
        self.broker = broker
        self.objectstore = objectstore
        self.bucket = bucket
        self.metrics = metrics
        self.max_concurrency = max(1, int(max_concurrency))
        self.batch_size = max(100, int(batch_size))
        self.on_job_updated = on_job_updated

    async def _notify_updated(self, job_id: str, new_ver: int) -> None:
        if self.on_job_updated is not None:
            try:
                await self.on_job_updated(job_id, new_ver)
            except Exception:
                pass

    async def _upload_pending_shard(self, shard: dict[str, Any]) -> None:
        job_id = shard["job_id"]
        part_seq = int(shard["part_seq"])
        object_key = shard["object_key"]
        sha256_hex = shard["sha256"]
        payload = shard["payload"]
        if payload is None:
            await asyncio.to_thread(self.store.mark_shard_uploaded, job_id, part_seq)
            return

        idem_key = f"shard-{job_id}-{part_seq}-{sha256_hex[:16]}"
        self.metrics.aggregate_sink.inflight += 1
        try:
            await self.objectstore.put_object(
                self.bucket,
                object_key,
                payload,
                idempotency_key=idem_key,
                content_type="application/x-ndjson",
            )
            await asyncio.to_thread(self.store.mark_shard_uploaded, job_id, part_seq)
            self.metrics.aggregate_sink.processed += 1
        finally:
            self.metrics.aggregate_sink.inflight = max(0, self.metrics.aggregate_sink.inflight - 1)

    async def _publish_dlq_items(self, job_id: str, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        topic = f"dlq:{job_id}"
        published_ids: list[str] = []
        for item in items:
            try:
                await self.broker.publish(
                    topic,
                    item,
                    idempotency_key=f"dlq-{item['dlq_id']}",
                    propagate_429=False,
                )
                published_ids.append(item["dlq_id"])
            except Exception:
                # 若 Broker 暂时不可用，保留 broker_published=0 以便后续恢复补发
                break
        if published_ids:
            await asyncio.to_thread(self.store.mark_dlq_published, published_ids)

    async def flush_outbox(self, job_id: str) -> None:
        """恢复/补发未完成落盘的待上传分片与未发布 DLQ。"""
        shards = await asyncio.to_thread(self.store.get_unuploaded_shards, job_id)
        for shard in shards:
            await self._upload_pending_shard(shard)

        while True:
            unpub = await asyncio.to_thread(self.store.get_unpublished_dlq, job_id, 500)
            if not unpub:
                break
            await self._publish_dlq_items(job_id, unpub)
            if len(unpub) < 500:
                break

    async def upload_summary_object(self, job_id: str) -> None:
        res = await asyncio.to_thread(self.store.get_summary_with_version, job_id)
        if res is None:
            return
        summary, ver = res
        payload = json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8")
        key = f"jobs/{job_id}/summary.json"
        await self.objectstore.put_object(
            self.bucket,
            key,
            payload,
            idempotency_key=f"summary-{job_id}-v{ver}",
            content_type="application/json",
        )

    async def _process_single_file(self, job_id: str, job_tenant_id: str, file_row: dict[str, Any]) -> None:
        if int(file_row["done"]) == 1:
            return

        file_idx = int(file_row["file_idx"])
        abs_path = file_row["abs_path"]
        source_file = file_row["source_file"]
        is_binary = bool(file_row["is_binary"])
        byte_offset = int(file_row["byte_offset"])
        next_line_no = int(file_row["next_line_no"])

        self.metrics.ingest.inflight += 1
        try:
            if is_binary:
                await self._process_binary_file(job_id, job_tenant_id, file_idx, abs_path, source_file, byte_offset)
            else:
                await self._process_text_file(
                    job_id, job_tenant_id, file_idx, abs_path, source_file, byte_offset, next_line_no
                )
            self.metrics.ingest.processed += 1
        finally:
            self.metrics.ingest.inflight = max(0, self.metrics.ingest.inflight - 1)

    def _read_next_batch_sync(
        self,
        it: Any,
        stats: dict[str, int],
        prev_stats: dict[str, int],
        batch_size: int,
    ) -> tuple[list[dict[str, Any]], dict[str, int], bool]:
        """在工作线程中读取下一批原始解析记录并计算增量统计，防止阻塞事件循环。"""
        items: list[dict[str, Any]] = []
        eof = False
        for _ in range(batch_size):
            try:
                rec = next(it)
                items.append(rec)
            except StopIteration:
                eof = True
                break

        delta: dict[str, int] = {}
        for k in ("total_frames", "control_frames", "corrupt_frames", "encoding_fallbacks"):
            cur_v = int(stats.get(k, 0))
            prev_v = int(prev_stats.get(k, 0))
            delta[k] = cur_v - prev_v
            prev_stats[k] = cur_v
        return items, delta, eof

    def _resolve_record_tenant(
        self,
        rec: dict[str, Any],
        raw_record: Any,
        job_tenant_id: str,
    ) -> str:
        # SFB2 帧优先取帧头 tenant_id
        if rec.get("protocol_version") == 2 and is_valid_tenant_id(rec.get("tenant_id")):
            return str(rec["tenant_id"])
        # SFB1 或文本记录若原始记录含合法 tenant_id 则沿用，否则取所属作业的 tenant_id
        if isinstance(raw_record, dict):
            raw_tid = raw_record.get("tenant_id")
            if isinstance(raw_tid, str) and is_valid_tenant_id(raw_tid.strip()):
                return raw_tid.strip()
        return job_tenant_id

    def _clean_batch_sync(
        self,
        job_id: str,
        job_tenant_id: str,
        source_file: str,
        raw_items: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        cleaned: list[dict[str, Any]] = []
        dlq_items: list[dict[str, Any]] = []
        now = utc_now_iso()

        for rec in raw_items:
            parse_err = rec.get("parse_error")
            src_offset = int(rec.get("source_offset", 0))
            raw_payload = str(rec.get("raw_payload", ""))[:1024]
            raw_record = rec.get("raw_record")

            if parse_err:
                dlq_items.append(
                    {
                        "dlq_id": make_dlq_id(job_id, source_file, src_offset, parse_err),
                        "job_id": job_id,
                        "stage": "parse",
                        "error_code": parse_err,
                        "error_message": f"parse error: {parse_err}",
                        "source_file": source_file,
                        "source_offset": src_offset,
                        "raw_payload": raw_payload,
                        "raw_record": raw_record,
                        "created_at": now,
                        "replayed": False,
                        "replay_attempts": 0,
                    }
                )
                continue

            norm, err_code, err_msg = clean_record(raw_record)
            if err_code is not None or norm is None:
                code = err_code or "ERR_CLEAN_FAILED"
                dlq_items.append(
                    {
                        "dlq_id": make_dlq_id(job_id, source_file, src_offset, code),
                        "job_id": job_id,
                        "stage": "clean",
                        "error_code": code,
                        "error_message": err_msg or code,
                        "source_file": source_file,
                        "source_offset": src_offset,
                        "raw_payload": raw_payload,
                        "raw_record": raw_record,
                        "created_at": now,
                        "replayed": False,
                        "replay_attempts": 0,
                    }
                )
            else:
                norm["tenant_id"] = self._resolve_record_tenant(rec, raw_record, job_tenant_id)
                cleaned.append(norm)

        return cleaned, dlq_items

    async def _process_binary_file(
        self,
        job_id: str,
        job_tenant_id: str,
        file_idx: int,
        abs_path: str,
        source_file: str,
        start_offset: int,
    ) -> None:
        stats: dict[str, int] = {}
        prev_stats: dict[str, int] = {}
        it = iter_binary_frames_from_offset(abs_path, start_offset=start_offset, stats=stats)
        cur_offset = start_offset

        try:
            while True:
                self.metrics.parse.inflight += 1
                try:
                    raw_items, stats_delta, eof = await asyncio.to_thread(
                        self._read_next_batch_sync, it, stats, prev_stats, self.batch_size
                    )
                    self.metrics.parse.processed += len(raw_items)
                finally:
                    self.metrics.parse.inflight = max(0, self.metrics.parse.inflight - 1)

                if raw_items:
                    cur_offset = int(raw_items[-1].get("_next_offset", cur_offset))

                if not raw_items and not any(stats_delta.values()) and not eof:
                    continue

                self.metrics.clean_dedup.inflight += 1
                try:
                    cleaned, dlq_items = await asyncio.to_thread(
                        self._clean_batch_sync, job_id, job_tenant_id, source_file, raw_items
                    )
                    pending_shard, inserted_dlq, new_ver = await asyncio.to_thread(
                        self.store.commit_batch,
                        job_id=job_id,
                        file_idx=file_idx,
                        new_byte_offset=cur_offset,
                        new_line_no=1,
                        file_done=eof,
                        stats_delta=stats_delta,
                        cleaned_records=cleaned,
                        dlq_items=dlq_items,
                    )
                    self.metrics.clean_dedup.processed += len(raw_items)
                finally:
                    self.metrics.clean_dedup.inflight = max(0, self.metrics.clean_dedup.inflight - 1)

                if pending_shard is not None:
                    await self._upload_pending_shard(pending_shard)
                if inserted_dlq:
                    await self._publish_dlq_items(job_id, inserted_dlq)
                await self._notify_updated(job_id, new_ver)

                if eof:
                    break
        finally:
            it.close()

    async def _process_text_file(
        self,
        job_id: str,
        job_tenant_id: str,
        file_idx: int,
        abs_path: str,
        source_file: str,
        start_byte_offset: int,
        start_line_no: int,
    ) -> None:
        stats: dict[str, int] = {}
        prev_stats: dict[str, int] = {}
        it = iter_text_records_from_offset(
            abs_path,
            start_byte_offset=start_byte_offset,
            start_line_no=start_line_no,
            stats=stats,
        )
        cur_byte_offset = start_byte_offset
        cur_line_no = start_line_no

        try:
            while True:
                self.metrics.parse.inflight += 1
                try:
                    raw_items, stats_delta, eof = await asyncio.to_thread(
                        self._read_next_batch_sync, it, stats, prev_stats, self.batch_size
                    )
                    self.metrics.parse.processed += len(raw_items)
                finally:
                    self.metrics.parse.inflight = max(0, self.metrics.parse.inflight - 1)

                if raw_items:
                    cur_byte_offset = int(raw_items[-1].get("_next_byte_offset", cur_byte_offset))
                    cur_line_no = int(raw_items[-1].get("_next_line_no", cur_line_no))

                if not raw_items and not any(stats_delta.values()) and not eof:
                    continue

                self.metrics.clean_dedup.inflight += 1
                try:
                    cleaned, dlq_items = await asyncio.to_thread(
                        self._clean_batch_sync, job_id, job_tenant_id, source_file, raw_items
                    )
                    pending_shard, inserted_dlq, new_ver = await asyncio.to_thread(
                        self.store.commit_batch,
                        job_id=job_id,
                        file_idx=file_idx,
                        new_byte_offset=cur_byte_offset,
                        new_line_no=cur_line_no,
                        file_done=eof,
                        stats_delta=stats_delta,
                        cleaned_records=cleaned,
                        dlq_items=dlq_items,
                    )
                    self.metrics.clean_dedup.processed += len(raw_items)
                finally:
                    self.metrics.clean_dedup.inflight = max(0, self.metrics.clean_dedup.inflight - 1)

                if pending_shard is not None:
                    await self._upload_pending_shard(pending_shard)
                if inserted_dlq:
                    await self._publish_dlq_items(job_id, inserted_dlq)
                await self._notify_updated(job_id, new_ver)

                if eof:
                    break
        finally:
            it.close()

    async def run_job(self, job_id: str) -> None:
        meta = await asyncio.to_thread(self.store.get_job_meta, job_id)
        if meta is None:
            return
        if meta["status"] == "completed":
            await self.flush_outbox(job_id)
            return

        job_tenant_id = str(meta.get("tenant_id", "default"))
        new_ver = await asyncio.to_thread(self.store.update_job_status, job_id, "running")
        await self._notify_updated(job_id, new_ver)

        try:
            # 1. 先清理崩溃前残留的未上传分片与未发布 DLQ
            await self.flush_outbox(job_id)

            # 2. 按受控并发度处理尚未完成的输入文件
            files = await asyncio.to_thread(self.store.get_job_files, job_id)
            pending_files = [f for f in files if int(f["done"]) == 0]
            concurrency = min(self.max_concurrency, max(1, int(meta["max_concurrency"])))
            sem = asyncio.Semaphore(concurrency)

            async def _worker(f_row: dict[str, Any]) -> None:
                async with sem:
                    await self._process_single_file(job_id, job_tenant_id, f_row)

            if pending_files:
                await asyncio.gather(*(_worker(f) for f in pending_files))

            # 3. 再次确认全部待上传分片和 DLQ 均已落盘
            await self.flush_outbox(job_id)

            # 4. 标记完成并上传 summary.json
            new_ver = await asyncio.to_thread(self.store.update_job_status, job_id, "completed")
            await self.upload_summary_object(job_id)
            await self._notify_updated(job_id, new_ver)
        except Exception as exc:
            new_ver = await asyncio.to_thread(
                self.store.update_job_status, job_id, "failed", error_message=str(exc)
            )
            await self._notify_updated(job_id, new_ver)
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
        meta = await asyncio.to_thread(self.store.get_job_meta, job_id)
        job_tenant_id = str(meta.get("tenant_id", "default")) if meta else "default"

        total, items = await asyncio.to_thread(
            self.store.query_dlq,
            job_id,
            error_code=error_code,
            stage=stage,
            dlq_ids=dlq_ids,
            limit=None,
            offset=0,
        )

        matched = total
        replayed = 0
        resolved = 0
        still_failed = 0
        skipped_already_replayed = 0

        resolved_pairs: list[tuple[str, dict[str, Any]]] = []
        failed_ids: list[str] = []

        for item in items:
            if item["replayed"]:
                skipped_already_replayed += 1
                continue
            replayed += 1
            candidate = dict(item["raw_record"]) if isinstance(item["raw_record"], dict) else {}
            if override_fixes:
                candidate.update(override_fixes)
            norm, err_code, _err_msg = clean_record(candidate)
            if err_code is None and norm is not None:
                raw_tid = candidate.get("tenant_id")
                norm["tenant_id"] = (
                    raw_tid.strip()
                    if isinstance(raw_tid, str) and is_valid_tenant_id(raw_tid.strip())
                    else job_tenant_id
                )
                resolved += 1
                resolved_pairs.append((item["dlq_id"], norm))
            else:
                still_failed += 1
                failed_ids.append(item["dlq_id"])

        if not dry_run and (resolved_pairs or failed_ids):
            pending_shard, new_ver = await asyncio.to_thread(
                self.store.apply_dlq_replay,
                job_id=job_id,
                resolved_pairs=resolved_pairs,
                failed_ids=failed_ids,
            )
            if pending_shard is not None:
                await self._upload_pending_shard(pending_shard)
            await self.upload_summary_object(job_id)
            await self._notify_updated(job_id, new_ver)

        return {
            "job_id": job_id,
            "matched": matched,
            "replayed": replayed,
            "resolved": resolved,
            "still_failed": still_failed,
            "skipped_already_replayed": skipped_already_replayed,
            "dry_run": bool(dry_run),
        }
