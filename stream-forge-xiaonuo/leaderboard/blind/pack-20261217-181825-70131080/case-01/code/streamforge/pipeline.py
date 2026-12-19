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

from .clients import BrokerThrottledError, ComponentClients
from .parser import TENANT_ID_RE, _is_binary_source, iter_binary_frames, iter_text_records
from .storage import StateStore, make_dlq_id, utc_now_iso

PRIORITY_RANK: dict[str, int] = {
    "high": 0,
    "normal": 1,
    "low": 2,
}

LEVEL_MAP: dict[str, str] = {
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

_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_SLASH_TS_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})\s+(\d{2}):(\d{2}):(\d{2})$")


def _first_present(rec: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in rec and rec[k] is not None:
            return rec[k]
    return None


def _parse_timestamp(raw: Any) -> str | None:
    if raw is None or isinstance(raw, bool):
        return None
    dt: datetime | None = None
    if isinstance(raw, (int, float)):
        if math.isnan(raw) or math.isinf(raw):
            return None
        val = float(raw)
        if abs(val) > 1e11:
            val /= 1000.0
        try:
            dt = datetime.fromtimestamp(val, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if _NUM_RE.match(s):
            try:
                val = float(s)
                if math.isnan(val) or math.isinf(val):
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
                iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
                try:
                    dt = datetime.fromisoformat(iso)
                except ValueError:
                    return None
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
    else:
        return None

    if dt is None or not (2000 <= dt.year <= 2100):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_value(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        v = float(raw)
    elif isinstance(raw, str):
        s = raw.strip().replace(",", "")
        if not s:
            return None
        try:
            v = float(s)
        except ValueError:
            return None
    else:
        return None
    if math.isnan(v) or math.isinf(v) or abs(v) > 1e9:
        return None
    return v


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """按 CONTRACT.md 第 2.1 节清洗、标准化并校验单条记录。
    返回 (normalized_record, error_code, error_message)。
    """
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_JSON", "raw_record must be a JSON object"

    raw_eid = _first_present(raw_record, ("event_id", "id"))
    if raw_eid is None or isinstance(raw_eid, bool):
        return None, "ERR_MISSING_EVENT_ID", "missing event_id"
    event_id = str(raw_eid).strip()
    if not event_id:
        return None, "ERR_MISSING_EVENT_ID", "empty event_id"

    raw_dev = _first_present(raw_record, ("device_id", "device", "dev_id"))
    if raw_dev is None or isinstance(raw_dev, bool):
        return None, "ERR_MISSING_DEVICE", "missing device_id"
    device_id = str(raw_dev).strip().upper()
    if not device_id:
        return None, "ERR_MISSING_DEVICE", "empty device_id"

    raw_ts = _first_present(raw_record, ("ts", "timestamp", "time"))
    ts = _parse_timestamp(raw_ts)
    if ts is None:
        return None, "ERR_INVALID_TS", f"invalid timestamp: {raw_ts!r}"

    raw_metric = _first_present(raw_record, ("metric", "name"))
    if raw_metric is None or isinstance(raw_metric, bool):
        return None, "ERR_MISSING_METRIC", "missing metric"
    metric = str(raw_metric).strip().lower()
    if not metric:
        return None, "ERR_MISSING_METRIC", "empty metric"

    raw_val = _first_present(raw_record, ("value", "val"))
    val = _parse_value(raw_val)
    if val is None:
        return None, "ERR_INVALID_VALUE", f"invalid numeric value: {raw_val!r}"

    raw_unit = raw_record.get("unit")
    unit = "" if raw_unit is None else str(raw_unit).strip()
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
    if metric == "temp" and not (-100.0 <= val <= 300.0):
        return None, "ERR_INVALID_VALUE", f"temp out of range [-100, 300]: {val}"

    raw_level = _first_present(raw_record, ("level", "severity", "lvl"))
    if raw_level is None or str(raw_level).strip() == "":
        level = "INFO"
    else:
        lvl_key = str(raw_level).strip().upper()
        mapped = LEVEL_MAP.get(lvl_key)
        if mapped is None:
            return None, "ERR_INVALID_LEVEL", f"unknown level: {raw_level!r}"
        level = mapped

    raw_region = _first_present(raw_record, ("region", "zone"))
    region = str(raw_region).strip() if raw_region is not None else ""
    if not region:
        region = "UNKNOWN"

    return (
        {
            "event_id": event_id,
            "device_id": device_id,
            "ts": ts,
            "metric": metric,
            "value": val,
            "unit": unit,
            "level": level,
            "region": region,
        },
        None,
        None,
    )


class JobPipelineEngine:
    """多阶段异步作业调度与执行引擎。"""

    BATCH_SIZE = 500

    def __init__(
        self,
        *,
        store: StateStore,
        clients: ComponentClients,
        max_concurrency: int = 4,
        queue_capacity: int = 16,
    ) -> None:
        self.store = store
        self.clients = clients
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_capacity = max(1, int(queue_capacity))

        self._queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue(maxsize=self.queue_capacity)
        self._enqueue_seq = 0
        self._workers: list[asyncio.Task[None]] = []
        self._active_jobs: set[str] = set()
        self._enqueued_jobs: set[str] = set()
        self._stopping = False

        self.stages: dict[str, dict[str, int]] = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    async def start(self) -> None:
        self._stopping = False
        for i in range(self.max_concurrency):
            self._workers.append(asyncio.create_task(self._worker_loop(i), name=f"sf-worker-{i}"))
        await self.resume_incomplete_jobs()

    async def stop(self) -> None:
        self._stopping = True
        for w in self._workers:
            w.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    @property
    def active_job_count(self) -> int:
        return len(self._active_jobs)

    def try_enqueue(self, job_id: str, priority: str = "normal") -> bool:
        if job_id in self._active_jobs or job_id in self._enqueued_jobs:
            return True
        if self._queue.full():
            return False
        self._enqueue_seq += 1
        rank = PRIORITY_RANK.get(priority, 1)
        self._enqueued_jobs.add(job_id)
        self._queue.put_nowait((rank, self._enqueue_seq, job_id))
        return True

    async def resume_incomplete_jobs(self) -> list[str]:
        resumed: list[str] = []
        for job in self.store.list_incomplete_jobs():
            jid = job["job_id"]
            if jid not in self._active_jobs and jid not in self._enqueued_jobs:
                self._enqueue_seq += 1
                rank = PRIORITY_RANK.get(job.get("priority", "normal"), 1)
                self._enqueued_jobs.add(jid)
                await self._queue.put((rank, self._enqueue_seq, jid))
                resumed.append(jid)
        return resumed

    async def _worker_loop(self, worker_idx: int) -> None:
        while not self._stopping:
            _rank, _seq, job_id = await self._queue.get()
            self._enqueued_jobs.discard(job_id)
            if job_id in self._active_jobs:
                self._queue.task_done()
                continue
            self._active_jobs.add(job_id)
            try:
                await self._run_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                job = self.store.get_job(job_id)
                tid = job["tenant_id"] if job else "default"
                self.store.set_job_status(job_id, "failed", str(exc)[:500])
                await self._invalidate_job_cache(tid, job_id)
            finally:
                self._active_jobs.discard(job_id)
                self._queue.task_done()

    async def _invalidate_job_cache(self, tenant_id: str, job_id: str) -> None:
        await asyncio.gather(
            self.clients.cache_delete(f"job:{tenant_id}:{job_id}"),
            self.clients.cache_delete(f"summary:{tenant_id}:{job_id}"),
            return_exceptions=True,
        )

    async def _run_job(self, job_id: str) -> None:
        job = self.store.get_job(job_id)
        if job is None or job["status"] == "completed":
            return
        tenant_id = str(job.get("tenant_id", "default"))

        self.store.set_job_status(job_id, "running")
        await self._invalidate_job_cache(tenant_id, job_id)

        files = self.store.get_job_files(job_id)
        file_conc = max(1, min(int(job.get("max_concurrency", 2)), self.max_concurrency))
        sem = asyncio.Semaphore(file_conc)

        async def _guarded_file(frow: dict[str, Any]) -> None:
            async with sem:
                await self._process_file(job_id, tenant_id, frow)

        await asyncio.gather(*(_guarded_file(f) for f in files))

        self.store.set_job_status(job_id, "completed")
        summary = self.store.get_summary(job_id)
        if summary is not None:
            out_summary = {k: v for k, v in summary.items() if k != "state_version"}
            out_summary["degraded_cache"] = False
            await self.clients.put_object(
                f"jobs/{job_id}/summary.json",
                json.dumps(out_summary, ensure_ascii=False, indent=2).encode("utf-8"),
                content_type="application/json",
            )
        await self._invalidate_job_cache(tenant_id, job_id)

    async def _process_file(self, job_id: str, tenant_id: str, frow: dict[str, Any]) -> None:
        if int(frow["done"]) == 1:
            return
        file_index = int(frow["file_index"])
        file_path = Path(frow["file_path"])
        source_file = str(frow["source_file"])
        last_committed_offset = int(frow["last_offset"])
        next_batch_seq = int(frow["next_batch_seq"])

        self.stages["ingest"]["inflight"] += 1
        try:
            is_bin = _is_binary_source(file_path)
            stats: dict[str, int] = {}
            prev_stats = {"total_frames": 0, "control_frames": 0, "corrupt_frames": 0, "encoding_fallbacks": 0}

            def _stats_delta() -> dict[str, int]:
                delta: dict[str, int] = {}
                for k in prev_stats:
                    cur_v = int(stats.get(k, 0))
                    delta[k] = cur_v - prev_stats[k]
                    prev_stats[k] = cur_v
                return delta

            gen = iter_binary_frames(file_path, stats=stats) if is_bin else iter_text_records(file_path, stats=stats)
            batch: list[dict[str, Any]] = []
            max_offset = last_committed_offset

            for rec in gen:
                offset = int(rec["source_offset"])
                if offset <= last_committed_offset:
                    # 断点续传跳过已提交偏移，同时同步统计基线防止重复累加帧统计
                    for k in prev_stats:
                        prev_stats[k] = int(stats.get(k, 0))
                    continue

                self.stages["parse"]["processed"] += 1
                batch.append(rec)
                if offset > max_offset:
                    max_offset = offset

                if len(batch) >= self.BATCH_SIZE:
                    await self._flush_batch(
                        job_id=job_id,
                        job_tenant_id=tenant_id,
                        file_index=file_index,
                        source_file=source_file,
                        batch=batch,
                        last_offset=max_offset,
                        batch_seq=next_batch_seq,
                        file_done=False,
                        frame_stats_delta=_stats_delta(),
                    )
                    next_batch_seq += 1
                    batch = []
                    # 让出事件循环保持 HTTP 响应低延迟
                    await asyncio.sleep(0)

            # 文件结束，提交尾批并标记 done=True
            await self._flush_batch(
                job_id=job_id,
                job_tenant_id=tenant_id,
                file_index=file_index,
                source_file=source_file,
                batch=batch,
                last_offset=max_offset,
                batch_seq=next_batch_seq,
                file_done=True,
                frame_stats_delta=_stats_delta(),
            )
            self.stages["ingest"]["processed"] += 1
        finally:
            self.stages["ingest"]["inflight"] = max(0, self.stages["ingest"]["inflight"] - 1)

    @staticmethod
    def _resolve_record_tenant(rec: dict[str, Any], raw_record: Any, job_tenant_id: str) -> str:
        if rec.get("protocol_version") == 2 and isinstance(rec.get("tenant_id"), str) and TENANT_ID_RE.match(rec["tenant_id"]):
            return rec["tenant_id"]
        if isinstance(raw_record, dict):
            raw_tid = raw_record.get("tenant_id")
            if isinstance(raw_tid, str) and TENANT_ID_RE.match(raw_tid.strip()):
                return raw_tid.strip()
        return job_tenant_id

    async def _flush_batch(
        self,
        *,
        job_id: str,
        job_tenant_id: str,
        file_index: int,
        source_file: str,
        batch: list[dict[str, Any]],
        last_offset: int,
        batch_seq: int,
        file_done: bool,
        frame_stats_delta: dict[str, int],
    ) -> None:
        self.stages["clean_dedup"]["inflight"] += 1
        try:
            valid_candidates: list[dict[str, Any]] = []
            batch_seen: set[str] = set()
            dup_count = 0
            dlq_items: list[dict[str, Any]] = []
            now = utc_now_iso()

            for rec in batch:
                offset = int(rec["source_offset"])
                raw_payload = str(rec.get("raw_payload") or "")[:1024]
                if rec.get("parse_error"):
                    err_code = str(rec["parse_error"])
                    dlq_items.append(
                        {
                            "dlq_id": make_dlq_id(job_id, source_file, offset, err_code),
                            "job_id": job_id,
                            "stage": "parse",
                            "error_code": err_code,
                            "error_message": f"parse error: {err_code}",
                            "source_file": source_file,
                            "source_offset": offset,
                            "raw_payload": raw_payload,
                            "raw_record": None,
                            "created_at": now,
                            "replayed": False,
                            "replay_attempts": 0,
                        }
                    )
                    continue

                cleaned, err_code, err_msg = clean_record(rec.get("raw_record"))
                if cleaned is None:
                    code = err_code or "ERR_INVALID_RECORD"
                    dlq_items.append(
                        {
                            "dlq_id": make_dlq_id(job_id, source_file, offset, code),
                            "job_id": job_id,
                            "stage": "clean",
                            "error_code": code,
                            "error_message": err_msg or code,
                            "source_file": source_file,
                            "source_offset": offset,
                            "raw_payload": raw_payload,
                            "raw_record": rec.get("raw_record"),
                            "created_at": now,
                            "replayed": False,
                            "replay_attempts": 0,
                        }
                    )
                    continue

                eid = cleaned["event_id"]
                if eid in batch_seen:
                    dup_count += 1
                    continue
                batch_seen.add(eid)
                cleaned["tenant_id"] = self._resolve_record_tenant(rec, rec.get("raw_record"), job_tenant_id)
                valid_candidates.append(cleaned)

            # 预检数据库已存在 event_id，减少无效落盘
            existing_ids = self.store.filter_unseen_events(job_id, [r["event_id"] for r in valid_candidates])
            to_write: list[dict[str, Any]] = []
            for r in valid_candidates:
                if r["event_id"] in existing_ids:
                    dup_count += 1
                else:
                    to_write.append(r)

            self.stages["clean_dedup"]["processed"] += len(batch)
        finally:
            self.stages["clean_dedup"]["inflight"] = max(0, self.stages["clean_dedup"]["inflight"] - 1)

        self.stages["aggregate_sink"]["inflight"] += 1
        try:
            # 1) 死信幂等发布至 Broker
            for item in dlq_items:
                await self.clients.broker_publish(
                    f"dlq:{job_id}",
                    item,
                    idempotency_key=item["dlq_id"],
                )

            # 2) 洁净数据按确定性分片键写入 ObjectStore
            part_key = f"jobs/{job_id}/clean/part-f{file_index:04d}-b{batch_seq:06d}.ndjson"
            if to_write:
                ndjson_bytes = ("\n".join(json.dumps(r, ensure_ascii=False) for r in to_write) + "\n").encode("utf-8")
                await self.clients.put_object(part_key, ndjson_bytes)

            # 3) 原子提交 SQLite（含跨文件并发碰撞仲裁）
            actually_inserted, _ver = self.store.commit_batch(
                job_id=job_id,
                file_index=file_index,
                last_offset=last_offset,
                next_batch_seq=batch_seq + 1,
                file_done=file_done,
                valid_records=to_write,
                duplicate_count=dup_count,
                dlq_items=dlq_items,
                frame_stats_delta=frame_stats_delta,
            )

            # 若跨文件并发碰撞导致实际写入少于预写，覆盖或删除该确定性分片确保零重复
            if len(actually_inserted) != len(to_write):
                if actually_inserted:
                    fixed_bytes = (
                        "\n".join(json.dumps(r, ensure_ascii=False) for r in actually_inserted) + "\n"
                    ).encode("utf-8")
                    await self.clients.put_object(part_key, fixed_bytes)
                else:
                    await self.clients.delete_object(part_key)

            self.stages["aggregate_sink"]["processed"] += len(actually_inserted)
        finally:
            self.stages["aggregate_sink"]["inflight"] = max(0, self.stages["aggregate_sink"]["inflight"] - 1)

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
        _total, items = self.store.query_dlq(
            job_id,
            error_code=error_code,
            stage=stage,
            dlq_ids=dlq_ids,
            limit=100000,
            offset=0,
        )
        matched = len(items)
        skipped_already_replayed = 0
        resolved_candidates: list[tuple[str, dict[str, Any]]] = []
        still_failed_ids: list[str] = []

        job = self.store.get_job(job_id)
        job_tenant_id = str(job.get("tenant_id", "default")) if job else "default"

        for item in items:
            if item["replayed"]:
                skipped_already_replayed += 1
                continue
            raw_rec = item.get("raw_record")
            if isinstance(raw_rec, dict):
                merged = dict(raw_rec)
                if override_fixes:
                    merged.update(override_fixes)
                cleaned, _ec, _em = clean_record(merged)
                if cleaned is not None:
                    cleaned["tenant_id"] = self._resolve_record_tenant({}, merged, job_tenant_id)
                    resolved_candidates.append((item["dlq_id"], cleaned))
                else:
                    still_failed_ids.append(item["dlq_id"])
            else:
                still_failed_ids.append(item["dlq_id"])

        replayed_count = len(resolved_candidates) + len(still_failed_ids)
        if dry_run:
            return {
                "job_id": job_id,
                "matched": matched,
                "replayed": replayed_count,
                "resolved": len(resolved_candidates),
                "still_failed": len(still_failed_ids),
                "skipped_already_replayed": skipped_already_replayed,
                "dry_run": True,
            }

        newly_inserted, _dups, _ver = self.store.apply_dlq_replay(
            job_id=job_id,
            resolved_items=resolved_candidates,
            still_failed_ids=still_failed_ids,
        )

        if newly_inserted:
            replay_seq = self.store.allocate_replay_seq(job_id)
            part_key = f"jobs/{job_id}/clean/part-replay-{replay_seq:06d}.ndjson"
            ndjson_bytes = ("\n".join(json.dumps(r, ensure_ascii=False) for r in newly_inserted) + "\n").encode("utf-8")
            await self.clients.put_object(part_key, ndjson_bytes)

        # 同步更新 summary.json 与缓存
        summary = self.store.get_summary(job_id)
        if summary is not None and summary.get("status") == "completed":
            out_summary = {k: v for k, v in summary.items() if k != "state_version"}
            out_summary["degraded_cache"] = False
            await self.clients.put_object(
                f"jobs/{job_id}/summary.json",
                json.dumps(out_summary, ensure_ascii=False, indent=2).encode("utf-8"),
                content_type="application/json",
            )
        await self._invalidate_job_cache(job_tenant_id, job_id)

        return {
            "job_id": job_id,
            "matched": matched,
            "replayed": replayed_count,
            "resolved": len(resolved_candidates),
            "still_failed": len(still_failed_ids),
            "skipped_already_replayed": skipped_already_replayed,
            "dry_run": False,
        }
