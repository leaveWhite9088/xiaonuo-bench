# -*- coding: utf-8 -*-
"""模块三：基于 aiohttp 的 StreamForge Hub 服务（作业引擎 + HTTP 接口）。

设计要点：
- 作业引擎：摄取 → 解析 → 清洗去重 → 聚合落盘 四阶段，阶段间由有界异步队列施加背压；
- 检查点：``state_dir/jobs/<job_id>/session.json`` 原子落盘，配合 SQLite 去重索引与
  确定性对象键（内容哈希 + 幂等键）实现强杀重启后的零丢失、零重复增量续跑；
- 缓存：版本化键（``revision`` 参与键名）杜绝旧值回填；短超时 + 熔断冷却 + 自动自愈；
- 下游：ObjectStore 写超时未知回执通过内容哈希（ETag/SHA-256）探测判定是否已落盘。
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import os
import re
from pathlib import Path
import sys
import time
from collections import deque
from typing import Any, Iterable

import aiohttp
from aiohttp import web

from . import pipeline
from .clients import BrokerClient, CacheClient, HttpClient, ObjectStoreClient, RetryResult
from .parser import StatChannel, iter_source_records
from .store import DedupStore, atomic_write_json, new_session

COUNTER_KEYS = (
    "total_records",
    "valid_records",
    "duplicate_records",
    "dlq_records",
    "total_frames",
    "control_frames",
    "corrupt_frames",
    "encoding_fallbacks",
)
TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DEFAULT_TENANT = "default"
FRAME_STAT_KEYS = ("total_frames", "control_frames", "corrupt_frames", "encoding_fallbacks")
PRIORITIES = {"low", "normal", "high"}
PRIORITY_ORDER = {"high": 0, "normal": 1, "low": 2}
DEFAULT_BUCKET = "streamforge"
SINK_BATCH = 2000
INGEST_BATCH = 256
QUEUE_ITEM_MAX = 256


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def dlq_id_for(job_id: str, source_file: str, source_offset: Any, error_code: str) -> str:
    raw = f"{job_id}|{source_file}|{source_offset}|{error_code}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def error_body(code: str, message: str, status: int) -> web.Response:
    return web.json_response({"error": {"code": code, "message": message}}, status=status)


class Job:
    """单个作业的运行时状态 + 持久化会话。"""

    def __init__(self, manager: "JobManager", session: dict[str, Any], state_dir: Path) -> None:
        self.manager = manager
        self.session = session
        self.job_id: str = session["job_id"]
        self.tenant: str = str(session.get("tenant_id") or DEFAULT_TENANT)
        self.state_dir = state_dir
        self.dir = state_dir / "jobs" / self.job_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.dlq_dir = self.dir / "dlq"
        self.dlq_dir.mkdir(parents=True, exist_ok=True)
        self.store = DedupStore(self.dir / "dedup.sqlite3")
        self.lock = asyncio.Lock()
        self.counters: dict[str, int] = {k: int(session.get("counters", {}).get(k, 0) or 0) for k in COUNTER_KEYS}
        self.aggregates: dict[str, dict[str, Any]] = dict(session.get("aggregates") or {})
        self.part_seq: int = int(session.get("part_seq", 0) or 0)
        self.sink_objects: list[dict[str, Any]] = list(session.get("sink_objects") or [])
        self.dlq_published: list[str] = list(session.get("dlq_published") or [])
        self.dlq_index: list[str] = list(session.get("dlq_index") or [])
        self.skip_before: dict[str, int] = dict(self.store.progress(self.job_id))
        self.dlq_replayed: dict[str, int] = {}
        self.dlq_resolved: set[str] = set()
        self.dlq_errors: dict[str, list[str]] = {}
        self.frame_stats: dict[str, int] = {k: self.counters[k] for k in FRAME_STAT_KEYS}
        self.needs_db_check = bool(self.skip_before)
        self.stats_channel = StatChannel()
        self.consumed_cursor = 0
        self.seen_run: set[str] = set()      # 本轮已计数的 event_id（防重跑重复计数）
        self.seen_run_cap = 300_000
        # 最近窗口（覆盖尚未落盘的缓冲区），高基数超限后配合 SQLite 索引保持去重正确性
        self.recent_ids: set[str] = set()
        self.recent_order: deque[str] = deque(maxlen=8192)
        self.queue: asyncio.Queue | None = None
        self._task: asyncio.Task | None = None
        self._dirty = False

    # ---------- 持久化状态（与去重标记同事务，保证检查点原子性） ----------
    def load_state(self) -> None:
        raw = self.store.get_state(self.job_id)
        if not raw:
            return
        self.counters.update({k: int(raw.get("counters", {}).get(k, 0) or 0) for k in COUNTER_KEYS})
        self.aggregates = dict(raw.get("aggregates") or {})
        self.part_seq = int(raw.get("part_seq", 0) or 0)
        self.sink_objects = list(raw.get("sink_objects") or [])
        self.dlq_published = list(raw.get("dlq_published") or [])
        self.dlq_index = list(raw.get("dlq_index") or [])
        self.frame_stats = {k: self.counters[k] for k in FRAME_STAT_KEYS}
        self.seen_run = set(raw.get("seen_run") or [])
        self.needs_db_check = bool(raw.get("needs_db_check")) or self.needs_db_check
        self.dlq_replayed = {str(k): int(v) for k, v in (raw.get("dlq_replayed") or {}).items()}
        self.dlq_resolved = set(raw.get("dlq_resolved") or [])
        self.dlq_errors = {str(k): list(v) for k, v in (raw.get("dlq_errors") or {}).items()}
        # 死信文件重新索引（崩溃可能发生在状态快照与文件写入之间，以目录为准去重）
        for p in sorted(self.dlq_dir.glob("*.json")):
            if p.stem not in self.dlq_index:
                self.dlq_index.append(p.stem)

    def sync_frame_stats(self) -> None:
        for k in FRAME_STAT_KEYS:
            self.counters[k] = int(self.frame_stats.get(k, 0) or 0)

    def sync_dlq_count(self) -> None:
        """``dlq_records`` 由持久化死信行索引派生（已解决的不计），重启后天然自洽。"""
        self.counters["dlq_records"] = sum(1 for d in self.dlq_index if d not in self.dlq_resolved)

    def persist_state(self) -> None:
        self.sync_frame_stats()
        self.sync_dlq_count()
        self.store.put_state(
            self.job_id,
            {
                "counters": dict(self.counters),
                "aggregates": self.aggregates,
                "part_seq": self.part_seq,
                "sink_objects": self.sink_objects,
                "dlq_published": self.dlq_published,
                "dlq_index": self.dlq_index,
                "dlq_replayed": dict(self.dlq_replayed),
                "dlq_resolved": sorted(self.dlq_resolved),
                "dlq_errors": dict(self.dlq_errors),
                "seen_run": list(self.seen_run) if len(self.seen_run) <= self.seen_run_cap else [],
                "needs_db_check": bool(self.needs_db_check),
            },
            tenant=self.tenant,
        )


    # ---------- 会话持久化 ----------
    @property
    def status(self) -> str:
        return str(self.session.get("status", "queued"))

    @status.setter
    def status(self, value: str) -> None:
        self.session["status"] = value

    @property
    def revision(self) -> int:
        return int(self.session.get("revision", 0) or 0)

    def touch(self) -> None:
        self.session["revision"] = self.revision + 1
        self.session["updated_at"] = utc_now()

    def snapshot(self) -> dict[str, Any]:
        self.sync_frame_stats()
        self.session["counters"] = dict(self.counters)
        self.session["aggregates"] = self.aggregates
        self.session["part_seq"] = self.part_seq
        self.session["sink_objects"] = self.sink_objects
        self.session["dlq_published"] = self.dlq_published
        self.session["dlq_index"] = self.dlq_index
        return self.session

    def save(self, *, durable: bool = True) -> None:
        self.touch()
        atomic_write_json(self.dir / "session.json", self.snapshot(), durable=durable)

    # ---------- 视图 ----------
    def view(self) -> dict[str, Any]:
        s = self.session
        return {
            "job_id": self.job_id,
            "tenant_id": self.tenant,
            "status": s.get("status", "queued"),
            "sources": list(s.get("sources") or []),
            "priority": s.get("priority", "normal"),
            "max_concurrency": int(s.get("max_concurrency", 4) or 4),
            "total_frames": self.counters["total_frames"],
            "control_frames": self.counters["control_frames"],
            "corrupt_frames": self.counters["corrupt_frames"],
            "encoding_fallbacks": self.counters["encoding_fallbacks"],
            "total_records": self.counters["total_records"],
            "valid_records": self.counters["valid_records"],
            "duplicate_records": self.counters["duplicate_records"],
            "dlq_records": self.counters["dlq_records"],
            "degraded_cache": False,
            "revision": self.revision,
            "created_at": s.get("created_at"),
            "updated_at": s.get("updated_at"),
            "completed_at": s.get("completed_at"),
        }

    def summary(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "tenant_id": self.tenant,
            "status": self.status,
            "conservation": pipeline.conservation(
                self.counters["total_records"],
                self.counters["valid_records"],
                self.counters["duplicate_records"],
                self.counters["dlq_records"],
            ),
            "aggregates": {k: dict(v) for k, v in sorted(self.aggregates.items())},
            "degraded_cache": False,
            "revision": self.revision,
        }

    def dlq_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for dlq_id in self.dlq_index:
            p = self.dlq_dir / f"{dlq_id}.json"
            if not p.is_file():
                continue
            try:
                row = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            dlq_id = str(row.get("dlq_id") or p.stem)
            attempts = int(self.dlq_replayed.get(dlq_id, 0))
            if attempts:
                row["replay_attempts"] = attempts
            if dlq_id in self.dlq_replayed and row.get("replayed") is not True:
                row["replayed"] = True
            if dlq_id in self.dlq_errors and not row.get("replayed"):
                code, msg = self.dlq_errors[dlq_id]
                row["error_code"], row["error_message"] = code, msg
            rows.append(row)
        return rows

    def write_dlq(self, row: dict[str, Any]) -> None:
        atomic_write_json(self.dlq_dir / f"{row['dlq_id']}.json", row)
        if row["dlq_id"] not in self.dlq_index:
            self.dlq_index.append(row["dlq_id"])
            self._dirty = True


class JobManager:
    def __init__(
        self,
        *,
        state_dir: Path,
        bucket: str,
        max_concurrency: int,
        queue_capacity: int,
        cache: CacheClient,
        broker: BrokerClient,
        objectstore: ObjectStoreClient,
    ) -> None:
        self.state_dir = state_dir
        self.bucket = bucket
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_capacity = max(1, int(queue_capacity))
        self.cache = cache
        self.broker = broker
        self.objectstore = objectstore
        self.jobs: dict[str, Job] = {}
        self.idem: dict[str, tuple[str, tuple[str, ...]]] = {}
        self.queued: list[Job] = []
        self.running: set[str] = set()
        self.completed = 0
        self.failed = 0
        self.started_at = time.monotonic()
        self.stages = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }
        self._dispatcher: asyncio.Task | None = None
        self._wake = asyncio.Event()

    # ---------- 生命周期 ----------
    async def start(self) -> None:
        self._dispatcher = asyncio.create_task(self._dispatch_loop())
        await self.recover()

    async def stop(self) -> None:
        if self._dispatcher is not None:
            self._dispatcher.cancel()
            try:
                await self._dispatcher
            except (asyncio.CancelledError, Exception):
                pass
        for job in list(self.jobs.values()):
            try:
                job.save()
            except Exception:
                pass
            job.store.close()

    def load_job(self, session: dict[str, Any]) -> Job:
        job = Job(self, session, self.state_dir)
        self.jobs[job.job_id] = job
        return job

    async def recover(self) -> None:
        """扫描 state_dir：全部历史作业原地升级并挂载（含 Stage 1 老库），
        ``queued`` / ``running`` 的在途作业自动重新排队续跑。"""
        root = self.state_dir / "jobs"
        if not root.is_dir():
            return
        pending: list[Job] = []
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            sp = child / "session.json"
            if not sp.is_file():
                continue
            try:
                session = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                continue
            # Stage 1 → Stage 2 老库在线无损升级：就地补齐租户与 schema 版本，不删任何历史数据
            session.setdefault("tenant_id", DEFAULT_TENANT)
            session["schema_version"] = max(int(session.get("schema_version", 1) or 1), 2)
            was_unfinished = session.get("status") in ("queued", "running")
            job = self.load_job(session)
            job.load_state()
            if not was_unfinished:
                job.save()
                continue
            session["status"] = "queued"
            ok = await self._verify_checkpoint(job)
            if not ok:
                job.store.clear_job(job.job_id)
                job.counters = {k: 0 for k in COUNTER_KEYS}
                job.aggregates = {}
                job.sink_objects = []
                job.skip_before = {}
                job.persist_state()
            job.save()
            pending.append(job)
        for job in pending:
            self.enqueue(job)

    async def _verify_checkpoint(self, job: Job) -> bool:
        """重启自检：确认检查点引用的洁净对象真实存在且内容哈希一致，否则从零重跑。"""
        for obj in job.sink_objects:
            status, etag, _size = await self.objectstore.head(obj["key"])
            if status != 200:
                return False
            if etag and etag != obj.get("sha256"):
                return False
        return True

    # ---------- 提交与调度 ----------
    def queue_depth(self) -> int:
        return len(self.queued)

    def enqueue(self, job: Job) -> None:
        self.queued.append(job)
        self.queued.sort(key=lambda j: PRIORITY_ORDER.get(str(j.session.get("priority", "normal")), 1))
        self._wake.set()

    async def _dispatch_loop(self) -> None:
        """调度器：仅在并发槽位空闲时才出队，未出队的作业真实滞留在本地队列中（背压可观测）。"""
        while True:
            try:
                await self._wake.wait()
                self._wake.clear()
                while self.queued and len(self.running) < self.max_concurrency:
                    job = self.queued.pop(0)
                    if job.status in ("completed", "failed"):
                        continue
                    self.running.add(job.job_id)
                    job._task = asyncio.create_task(self._run_job_guarded(job))
                if self.queued and len(self.running) >= self.max_concurrency:
                    await asyncio.sleep(0.02)
                    self._wake.set()
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(0.05)

    async def _run_job_guarded(self, job: Job) -> None:
        try:
            await self.run_job(job)
        except Exception as exc:  # pragma: no cover - 防御
            job.status = "failed"
            job.session["error"] = f"{type(exc).__name__}: {exc}"
            job.session["completed_at"] = utc_now()
            try:
                job.save()
            except Exception:
                pass
            self.failed += 1
        finally:
            self.running.discard(job.job_id)
            self._wake.set()

    # ---------- 作业执行 ----------
    async def run_job(self, job: Job) -> None:
        job.status = "running"
        job.session["started_at"] = job.session.get("started_at") or utc_now()
        job.save()
        await self._ingest_loop(job)
        if job.status == "failed":
            return
        job.status = "completed"
        job.session["completed_at"] = utc_now()
        self.completed += 1
        job.stats_channel.apply_upto(job.consumed_cursor, job.frame_stats)
        job.sync_frame_stats()
        try:
            job.store.begin()
            for source_file, off in job.skip_before.items():
                job.store.set_progress(job.job_id, source_file, int(off))
            job.persist_state()
            job.store.commit()
        except Exception:
            job.store.rollback()
        job.save()
        await self._publish_summary(job)
        await self.cache.put(self.cache_key(job, "job"), job.view(), ttl=60)

    async def _ingest_loop(self, job: Job) -> None:
        queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_ITEM_MAX)
        job.queue = queue
        consumer = asyncio.create_task(self._consume(job, queue))
        resume_map = dict(job.skip_before) if job.skip_before else None
        loop = asyncio.get_running_loop()
        frames = 0
        try:
            iterator = iter_source_records(job.session["sources"], stats=job.stats_channel, resume_map=resume_map)
            while True:
                # 批量跨线程拉取，避免逐条调度开销（事件循环仍保持非阻塞）
                batch = await loop.run_in_executor(None, _next_batch, iterator, INGEST_BATCH, job.stats_channel)
                if not batch:
                    break
                for rec in batch:
                    await queue.put(rec)
                self.stages["ingest"]["processed"] += len(batch)
                frames += len(batch)
                await asyncio.sleep(0)
        finally:
            await queue.put(None)
        try:
            await consumer
        finally:
            job.queue = None

    async def _consume(self, job: Job, queue: asyncio.Queue) -> None:
        buffer: list[dict[str, Any]] = []
        pending_dlq: list[dict[str, Any]] = []
        processed = 0
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                self.stages["parse"]["processed"] += 1
                self.stages["parse"]["inflight"] = queue.qsize()
                await self._handle_record(job, item, buffer, pending_dlq)
                processed += 1
                self.stages["clean_dedup"]["processed"] += 1
                self.stages["clean_dedup"]["inflight"] = queue.qsize()
                if len(job.seen_run) > job.seen_run_cap and not job.needs_db_check:
                    # 高基数降级：先落盘（缓冲区清空且全部进索引），再转为 SQLite 精确去重
                    if buffer:
                        await self._flush_sink(job, buffer)
                    job.seen_run.clear()
                    job.needs_db_check = True
                if len(buffer) >= SINK_BATCH:
                    await self._flush_sink(job, buffer)
                if len(pending_dlq) >= SINK_BATCH:
                    await self._publish_dlq_batch(job, pending_dlq)
                if processed % 64 == 0:
                    await asyncio.sleep(0)
        except Exception as exc:
            job.status = "failed"
            job.session["error"] = f"{type(exc).__name__}: {exc}"
            raise
        if buffer:
            await self._flush_sink(job, buffer)
        if pending_dlq:
            await self._publish_dlq_batch(job, pending_dlq)
        self.stages["aggregate_sink"]["processed"] += processed

    async def _handle_record(
        self,
        job: Job,
        item: dict[str, Any],
        buffer: list[dict[str, Any]],
        pending_dlq: list[dict[str, Any]],
    ) -> None:
        source_file = str(item.get("source_file") or "")
        offset = item.get("source_offset")
        job.counters["total_records"] += 1
        cursor = item.pop("_sf_stat_cursor", None)
        if isinstance(cursor, int) and cursor > job.consumed_cursor:
            job.consumed_cursor = cursor
        if isinstance(offset, int) and source_file:
            job.skip_before[source_file] = max(int(job.skip_before.get(source_file, -1)), int(offset))
        if item.get("parse_error"):
            await self._record_dlq(
                job,
                stage="parse",
                error_code=str(item["parse_error"]),
                error_message="frame/line payload could not be decoded into a record",
                source_file=source_file,
                source_offset=offset,
                raw_payload=str(item.get("raw_payload") or ""),
                raw_record=item.get("raw_record"),
                pending_dlq=pending_dlq,
            )
            return
        raw_record = item.get("raw_record") or {}
        record, err_code, err_msg = pipeline.clean_record(raw_record)
        if record is None:
            await self._record_dlq(
                job,
                stage="clean",
                error_code=str(err_code),
                error_message=str(err_msg),
                source_file=source_file,
                source_offset=offset,
                raw_payload=str(item.get("raw_payload") or ""),
                raw_record=item.get("raw_record"),
                pending_dlq=pending_dlq,
            )
            return
        record["tenant_id"] = _record_tenant(job, item, raw_record)
        event_id = record["event_id"]
        # 全新作业的已见集合覆盖全部已落盘 event_id，无需逐条回查数据库；
        # 断点续跑的作业需回查持久化去重索引（覆盖检查点之前的记录）。
        if (
            event_id in job.seen_run
            or event_id in job.recent_ids
            or (job.needs_db_check and job.store.has_event(job.job_id, event_id))
        ):
            job.counters["duplicate_records"] += 1
            return
        job.seen_run.add(event_id)
        job.recent_order.append(event_id)
        job.recent_ids.add(event_id)
        if len(job.recent_ids) > job.recent_order.maxlen * 2:
            job.recent_ids = set(job.recent_order)
        job.counters["valid_records"] += 1
        pipeline.aggregate_update(job.aggregates, record)
        buffer.append(record)

    async def _record_dlq(
        self,
        job: Job,
        *,
        stage: str,
        error_code: str,
        error_message: str,
        source_file: str,
        source_offset: Any,
        raw_payload: str,
        raw_record: Any,
        pending_dlq: list[dict[str, Any]],
    ) -> None:
        dlq_id = dlq_id_for(job.job_id, source_file, source_offset, error_code)
        if dlq_id in job.dlq_index:
            return
        row = {
            "dlq_id": dlq_id,
            "job_id": job.job_id,
            "stage": stage,
            "error_code": error_code,
            "error_message": error_message,
            "source_file": source_file,
            "source_offset": source_offset,
            "raw_payload": str(raw_payload)[:1024],
            "raw_record": raw_record if isinstance(raw_record, dict) else {},
            "created_at": utc_now(),
            "replayed": False,
            "replay_attempts": 0,
        }
        job.write_dlq(row)
        job.sync_dlq_count()
        pending_dlq.append(row)

    async def _flush_sink(self, job: Job, buffer: list[dict[str, Any]]) -> None:
        """洁净批次落盘 + 检查点原子推进。

        顺序：先写对象存储（确定性分片键 + 内容哈希幂等键，写超时未知回执由内容哈希探测裁定），
        再在一个 SQLite 事务内同时提交「去重标记 + 源偏移进度 + 作业状态快照」。
        因此任何时刻强杀，重启后的「已确认数据」与「去重/进度」始终一致，
        检查点之后的尾部重读会被去重索引挡住，实现零丢失、零重复。
        """
        if not buffer:
            return
        payload = "".join(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n" for rec in buffer).encode("utf-8")
        next_seq = job.part_seq + 1
        key = f"jobs/{job.job_id}/clean/part-{next_seq:05d}.ndjson"
        sha = hashlib.sha256(payload).hexdigest()
        async with job.lock:
            res = await self.objectstore.put_object(key, payload, idem_key=f"{job.job_id}:{key}:{sha}")
            if not res.ok:
                raise RuntimeError(f"objectstore write failed for {key}: {res.error}")
            job.stats_channel.apply_upto(job.consumed_cursor, job.frame_stats)
            try:
                job.store.begin()
                for rec in buffer:
                    job.store.mark_event(job.job_id, rec["event_id"])
                for source_file, off in job.skip_before.items():
                    job.store.set_progress(job.job_id, source_file, int(off))
                job.part_seq = next_seq
                job.sink_objects.append({"key": key, "etag": sha, "sha256": sha, "records": len(buffer)})
                job.persist_state()
                job.store.commit()
            except Exception:
                job.store.rollback()
                job.part_seq = next_seq - 1
                raise
            job.save(durable=False)
        buffer.clear()

    async def _publish_dlq_batch(self, job: Job, rows: list[dict[str, Any]]) -> None:
        topic = f"dlq:{job.job_id}"
        for row in rows:
            if row["dlq_id"] in job.dlq_published:
                continue
            res = await self.broker.publish(topic, row, idem_key=f"{job.job_id}:dlq:{row['dlq_id']}")
            if res.ok:
                job.dlq_published.append(row["dlq_id"])
        rows.clear()
        job.save()

    async def _publish_summary(self, job: Job) -> None:
        summary = job.summary()
        payload = json.dumps(summary, ensure_ascii=False, sort_keys=True).encode("utf-8")
        key = f"jobs/{job.job_id}/summary.json"
        await self.objectstore.put_object(
            key,
            payload,
            idem_key=f"{job.job_id}:summary:{job.revision}:{hashlib.sha256(payload).hexdigest()}",
            content_type="application/json",
        )

    # ---------- 死信重放（作业锁内串行，杜绝并发竞态窗口） ----------
    async def replay(self, job: Job, body: dict[str, Any]) -> dict[str, Any]:
        error_code = body.get("error_code")
        stage = body.get("stage")
        dlq_ids = body.get("dlq_ids")
        dry_run = bool(body.get("dry_run", False))
        overrides = body.get("override_fixes") or {}
        if not isinstance(overrides, dict):
            overrides = {}

        async with job.lock:
            rows = job.dlq_rows()
            selected = []
            for row in rows:
                if error_code and row.get("error_code") != error_code:
                    continue
                if stage and row.get("stage") != stage:
                    continue
                if dlq_ids and row.get("dlq_id") not in dlq_ids:
                    continue
                selected.append(row)
            matched = len(selected)
            skipped = sum(1 for r in selected if r.get("replayed"))
            to_replay = [r for r in selected if not r.get("replayed")]
            if dry_run:
                return {
                    "job_id": job.job_id,
                    "matched": matched,
                    "replayed": len(to_replay),
                    "resolved": 0,
                    "still_failed": 0,
                    "skipped_already_replayed": skipped,
                    "dry_run": True,
                }
            if not to_replay:
                return {
                    "job_id": job.job_id,
                    "matched": matched,
                    "replayed": 0,
                    "resolved": 0,
                    "still_failed": 0,
                    "skipped_already_replayed": skipped,
                    "dry_run": False,
                }

            resolved = 0
            still_failed = 0
            buffer: list[dict[str, Any]] = []
            dup_delta = 0
            outcomes: list[tuple[str, bool, str | None, str | None]] = []
            for row in to_replay:
                dlq_id = str(row["dlq_id"])
                raw = dict(row.get("raw_record") or {})
                if overrides:
                    raw.update(overrides)
                record, err_code, err_msg = pipeline.clean_record(raw)
                if record is None:
                    outcomes.append((dlq_id, False, str(err_code), str(err_msg)))
                    still_failed += 1
                    continue
                if job.seen_run is not None and record["event_id"] in job.seen_run:
                    dup_delta += 1
                elif job.store.has_event(job.job_id, record["event_id"]):
                    dup_delta += 1
                else:
                    job.seen_run.add(record["event_id"])
                    buffer.append(record)
                outcomes.append((dlq_id, True, None, None))
                resolved += 1

            payload = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + chr(10) for r in buffer).encode("utf-8")
            key = ""
            sha = ""
            if buffer:
                next_seq = job.part_seq + 1
                key = f"jobs/{job.job_id}/clean/part-{next_seq:05d}.ndjson"
                sha = hashlib.sha256(payload).hexdigest()
                res = await self.objectstore.put_object(
                    key, payload, idem_key=f"{job.job_id}:{key}:{sha}"
                )
                if not res.ok:
                    raise RuntimeError(f"objectstore replay write failed for {key}: {res.error}")
            else:
                next_seq = job.part_seq

            job.stats_channel.apply_upto(job.consumed_cursor, job.frame_stats)
            try:
                job.store.begin()
                for rec in buffer:
                    job.store.mark_event(job.job_id, rec["event_id"])
                for dlq_id, ok, code, msg in outcomes:
                    attempts = int(job.dlq_replayed.get(dlq_id, 0)) + 1
                    job.dlq_replayed[dlq_id] = attempts
                    if ok:
                        job.dlq_resolved.add(dlq_id)
                    else:
                        job.dlq_errors[dlq_id] = [str(code), str(msg)]
                job.counters["duplicate_records"] += dup_delta
                job.counters["valid_records"] += len(buffer)
                for rec in buffer:
                    pipeline.aggregate_update(job.aggregates, rec)
                if buffer:
                    job.part_seq = next_seq
                    job.sink_objects.append({"key": key, "etag": sha, "sha256": sha, "records": len(buffer)})
                job.persist_state()
                job.store.commit()
            except Exception:
                job.store.rollback()
                raise

            # 死信文件同步（状态快照已提交，文件仅为可读视图）
            for dlq_id, ok, code, msg in outcomes:
                path = job.dlq_dir / f"{dlq_id}.json"
                if not path.is_file():
                    continue
                try:
                    row = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                row["replay_attempts"] = int(job.dlq_replayed.get(dlq_id, 1))
                if ok:
                    row["replayed"] = True
                    row["resolved_at"] = utc_now()
                else:
                    row["error_code"] = code
                    row["error_message"] = msg
                atomic_write_json(path, row)

            result = {
                "job_id": job.job_id,
                "matched": matched,
                "replayed": resolved + still_failed,
                "resolved": resolved,
                "still_failed": still_failed,
                "skipped_already_replayed": skipped,
                "dry_run": False,
            }
            job.session["replay_result"] = result
            job.save()

        await self._publish_summary(job)
        await self.cache.delete(self.cache_key(job, "job"))
        await self.cache.delete(self.cache_key(job, "summary"))
        await self.cache.put(self.cache_key(job, "job"), job.view(), ttl=60)
        return result

    # ---------- 缓存键（版本化，杜绝旧值回填） ----------
    def cache_key(self, job: Job, kind: str) -> str:
        return f"sf:{job.tenant}:{kind}:{job.job_id}:v{job.revision}"


def _record_tenant(job: "Job", item: dict[str, Any], raw_record: dict[str, Any]) -> str:
    """洁净记录租户归属：SFB2 帧头优先，其次原始记录字段，最后回落到作业租户。"""
    if item.get("protocol_version") == 2:
        frame_tenant = str(item.get("tenant_id") or "")
        if TENANT_RE.match(frame_tenant):
            return frame_tenant
    raw_tenant = raw_record.get("tenant_id")
    if isinstance(raw_tenant, str) and TENANT_RE.match(raw_tenant.strip()):
        return raw_tenant.strip()
    return job.tenant


def _next_or_none(iterator: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    try:
        return next(iterator)  # type: ignore[arg-type]
    except StopIteration:
        return None


def _next_batch(
    iterator: Iterable[dict[str, Any]], size: int, channel: StatChannel
) -> list[dict[str, Any]]:
    """在工作线程中批量拉取解析结果（一次跨线程调度代替 N 次）。

    每条记录打上「消费到此记录时的帧统计游标」，供检查点精确对齐帧统计。
    """
    out: list[dict[str, Any]] = []
    try:
        for _ in range(size):
            rec = next(iterator)  # type: ignore[arg-type]
            rec["_sf_stat_cursor"] = channel.cursor
            out.append(rec)
    except StopIteration:
        pass
    return out


# --------------------------------------------------------------------------------------
# HTTP 层
# --------------------------------------------------------------------------------------
def resolve_tenant(req: web.Request, body: dict[str, Any] | None) -> tuple[str, web.Response | None]:
    """解析并校验租户标识：请求头 X-Tenant-ID 与请求体 tenant_id 必须一致且格式合法。"""
    header_tenant = (req.headers.get("X-Tenant-ID") or "").strip()
    body_tenant = ""
    if isinstance(body, dict) and body.get("tenant_id") is not None:
        if not isinstance(body.get("tenant_id"), str):
            return "", error_body("ERR_INVALID_TENANT", "tenant_id must be a string", 422)
        body_tenant = body["tenant_id"].strip()
    if header_tenant and body_tenant and header_tenant != body_tenant:
        return "", error_body("ERR_TENANT_MISMATCH", "X-Tenant-ID conflicts with body tenant_id", 422)
    tenant = header_tenant or body_tenant or DEFAULT_TENANT
    if not TENANT_RE.match(tenant):
        return "", error_body("ERR_INVALID_TENANT", "tenant_id must match ^[A-Za-z0-9._-]{1,64}$", 422)
    return tenant, None


class Hub:
    def __init__(self, manager: JobManager, cache: CacheClient, broker: BrokerClient, os_client: ObjectStoreClient, bucket: str) -> None:
        self.m = manager
        self.cache = cache
        self.broker = broker
        self.os = os_client
        self.bucket = bucket
        self.started = time.monotonic()
        self._health_task: asyncio.Task | None = None

    async def start(self) -> None:
        self._health_task = asyncio.create_task(self._health_loop())

    async def stop(self) -> None:
        if self._health_task:
            self._health_task.cancel()
            try:
                await self._health_task
            except (asyncio.CancelledError, Exception):
                pass

    async def _health_loop(self) -> None:
        while True:
            try:
                await asyncio.gather(self.broker.health(), self.cache.health(), self.os.health(), return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(1.0)

    async def health(self, _req: web.Request) -> web.Response:
        broker_ok, cache_ok, os_ok = await asyncio.gather(
            self.broker.health(), self.cache.health(), self.os.health(), return_exceptions=True
        )
        components = {
            "broker": "ok" if broker_ok is True else "down",
            "cache": "ok" if cache_ok is True else "down",
            "objectstore": "ok" if os_ok is True else "down",
        }
        status = "ok" if all(v == "ok" for v in components.values()) else "degraded"
        return web.json_response(
            {"status": status, "components": components, "uptime_sec": round(time.monotonic() - self.started, 3)}
        )

    async def metrics(self, _req: web.Request) -> web.Response:
        return web.json_response(
            {
                "queue_depth": self.m.queue_depth(),
                "queue_capacity": self.m.queue_capacity,
                "active_jobs": len(self.m.running),
                "completed_jobs": self.m.completed,
                "failed_jobs": self.m.failed,
                "stages": {k: dict(v) for k, v in self.m.stages.items()},
                "components": {
                    "broker": {"status": "ok" if self.broker.errors == 0 else "degraded", "errors": self.broker.errors},
                    "cache": {"status": "ok" if not self.cache.degraded else "down", "errors": self.cache.errors},
                    "objectstore": {"status": "ok" if self.os.errors == 0 else "degraded", "errors": self.os.errors},
                },
                "degraded_mode": self.cache.degraded or self.os.errors > 0 or self.broker.errors > 0,
            }
        )

    async def submit(self, req: web.Request) -> web.Response:
        try:
            body = await req.json()
        except Exception:
            return error_body("ERR_INVALID_JSON", "request body must be valid JSON", 400)
        if not isinstance(body, dict):
            return error_body("ERR_INVALID_BODY", "request body must be a JSON object", 422)
        tenant, tenant_err = resolve_tenant(req, body)
        if tenant_err is not None:
            return tenant_err
        sources = body.get("sources")
        if not isinstance(sources, list) or not sources or not all(isinstance(s, str) and s.strip() for s in sources):
            return error_body("ERR_INVALID_SOURCES", "sources must be a non-empty list of paths", 422)
        for src in sources:
            if not Path(src).exists():
                return error_body("ERR_SOURCE_NOT_FOUND", f"source path does not exist: {src}", 422)
        mc = body.get("max_concurrency", 4)
        if isinstance(mc, bool) or not isinstance(mc, int) or not (1 <= mc <= 64):
            return error_body("ERR_INVALID_CONCURRENCY", "max_concurrency must be an integer in [1, 64]", 422)
        priority = body.get("priority", "normal")
        if priority not in PRIORITIES:
            return error_body("ERR_INVALID_PRIORITY", "priority must be one of low/normal/high", 422)

        job_id = body.get("job_id")
        if job_id is not None and (not isinstance(job_id, str) or not job_id.strip()):
            return error_body("ERR_INVALID_JOB_ID", "job_id must be a non-empty string", 422)
        job_id = job_id.strip() if job_id else f"job-{int(time.time() * 1000):x}-{os.urandom(3).hex()}"
        idem_key = (req.headers.get("Idempotency-Key") or "").strip()
        sources_key = tuple(sorted(sources))

        existing = self.m.jobs.get(job_id)
        if existing is not None:
            if existing.tenant != tenant:
                # 严禁泄露他人租户作业：既不返回内容，也不透露其来源
                return error_body("ERR_TENANT_FORBIDDEN", "job_id belongs to another tenant", 403)
            if tuple(sorted(existing.session.get("sources") or [])) != sources_key:
                return error_body("ERR_JOB_CONFLICT", "job_id already exists with different sources", 409)
            return web.json_response(existing.view(), status=200)
        if idem_key:
            prior = self.m.idem.get((tenant, idem_key))
            if prior is not None:
                prior_job_id, prior_sources = prior
                if prior_sources != sources_key:
                    return error_body("ERR_IDEMPOTENCY_CONFLICT", "Idempotency-Key reused with different sources", 409)
                prior_job = self.m.jobs.get(prior_job_id)
                if prior_job is not None:
                    return web.json_response(prior_job.view(), status=200)

        if self.m.queue_depth() >= self.m.queue_capacity:
            resp = error_body("ERR_QUEUE_FULL", "local job queue is full, retry later", 429)
            resp.headers["Retry-After"] = "1"
            return resp
        # 下游背压传导：真实向 Broker 发布受理消息，429 限流 / 5xx 不可用均拒绝新提交
        admitted, broker_status = await self.broker.admission(job_id)
        if not admitted:
            status = 429 if broker_status == 429 else 503
            resp = error_body("ERR_BROKER_BACKPRESSURE", "downstream broker congested or unavailable", status)
            resp.headers["Retry-After"] = "1"
            return resp

        session = new_session(job_id, list(sources), tenant)
        session["priority"] = priority
        session["max_concurrency"] = int(mc)
        session["created_at"] = utc_now()
        session["updated_at"] = session["created_at"]
        job = self.m.load_job(session)
        job.save()
        if idem_key:
            self.m.idem[(tenant, idem_key)] = (job_id, sources_key)
        self.m.enqueue(job)
        return web.json_response(
            {
                "job_id": job_id,
                "tenant_id": tenant,
                "status": "queued",
                "sources": list(sources),
                "created_at": session["created_at"],
            },
            status=202,
        )

    def _job_or_404(self, req: web.Request) -> Job | web.Response:
        """按调用方租户做越权隔离：他人租户作业一律 403，不存在一律 404。"""
        job_id = req.match_info["job_id"]
        tenant, tenant_err = resolve_tenant(req, None)
        if tenant_err is not None:
            return tenant_err
        job = self.m.jobs.get(job_id)
        if job is None:
            return error_body("ERR_JOB_NOT_FOUND", f"job not found: {job_id}", 404)
        if job.tenant != tenant:
            return error_body("ERR_TENANT_FORBIDDEN", "job belongs to another tenant", 403)
        return job

    async def get_job(self, req: web.Request) -> web.Response:
        job = self._job_or_404(req)
        if isinstance(job, web.Response):
            return job
        key = self.m.cache_key(job, "job")
        hit, value, degraded = await self.cache.get(key)
        if hit and isinstance(value, dict):
            view = dict(value)
            view["degraded_cache"] = bool(degraded)
            return web.json_response(view)
        view = job.view()
        view["degraded_cache"] = bool(degraded)
        asyncio.create_task(self.cache.put(key, job.view(), ttl=60))
        return web.json_response(view)

    async def get_summary(self, req: web.Request) -> web.Response:
        job = self._job_or_404(req)
        if isinstance(job, web.Response):
            return job
        key = self.m.cache_key(job, "summary")
        hit, value, degraded = await self.cache.get(key)
        if hit and isinstance(value, dict):
            value = dict(value)
            value["degraded_cache"] = bool(degraded)
            return web.json_response(value)
        summary = job.summary()
        summary["degraded_cache"] = bool(degraded)
        asyncio.create_task(self.cache.put(key, job.summary(), ttl=60))
        return web.json_response(summary)

    async def list_jobs(self, req: web.Request) -> web.Response:
        status = req.query.get("status")
        try:
            limit = max(1, min(1000, int(req.query.get("limit", "100"))))
            offset = max(0, int(req.query.get("offset", "0")))
        except ValueError:
            return error_body("ERR_INVALID_PAGINATION", "limit/offset must be integers", 400)
        tenant, tenant_err = resolve_tenant(req, None)
        if tenant_err is not None:
            return tenant_err
        jobs = [j for j in self.m.jobs.values() if j.tenant == tenant and (not status or j.status == status)]
        jobs.sort(key=lambda j: str(j.session.get("created_at") or ""), reverse=True)
        page = jobs[offset : offset + limit]
        return web.json_response(
            {
                "tenant_id": tenant,
                "total": len(jobs),
                "offset": offset,
                "limit": limit,
                "items": [j.view() for j in page],
            }
        )

    async def list_dlq(self, req: web.Request) -> web.Response:
        job = self._job_or_404(req)
        if isinstance(job, web.Response):
            return job
        error_code = req.query.get("error_code")
        stage = req.query.get("stage")
        try:
            limit = max(1, min(1000, int(req.query.get("limit", "100"))))
            offset = max(0, int(req.query.get("offset", "0")))
        except ValueError:
            return error_body("ERR_INVALID_PAGINATION", "limit/offset must be integers", 400)
        rows = [
            r
            for r in job.dlq_rows()
            if (not error_code or r.get("error_code") == error_code) and (not stage or r.get("stage") == stage)
        ]
        page = rows[offset : offset + limit]
        return web.json_response({"job_id": job.job_id, "total": len(rows), "offset": offset, "limit": limit, "items": page})

    async def replay(self, req: web.Request) -> web.Response:
        job = self._job_or_404(req)
        if isinstance(job, web.Response):
            return job
        try:
            body = await req.json() if req.can_read_body else {}
        except Exception:
            return error_body("ERR_INVALID_JSON", "request body must be valid JSON", 400)
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return error_body("ERR_INVALID_BODY", "request body must be a JSON object", 422)
        if "override_fixes" in body and not isinstance(body["override_fixes"], dict):
            return error_body("ERR_INVALID_OVERRIDE", "override_fixes must be an object", 422)
        result = await self.m.replay(job, body)
        return web.json_response(result, status=200)

    async def resume(self, req: web.Request) -> web.Response:
        job = self._job_or_404(req)
        if isinstance(job, web.Response):
            return job
        if job.status in ("completed", "failed"):
            return web.json_response({"job_id": job.job_id, "status": job.status, "resumed": False})
        if job.job_id in self.m.running:
            return web.json_response({"job_id": job.job_id, "status": "running", "resumed": True})
        job.status = "queued"
        job.save()
        self.m.enqueue(job)
        return web.json_response({"job_id": job.job_id, "status": "queued", "resumed": True}, status=202)


def build_app(hub: Hub) -> web.Application:
    app = web.Application(client_max_size=32 * 1024 * 1024)
    app.router.add_get("/health", hub.health)
    app.router.add_get("/api/v1/metrics", hub.metrics)
    app.router.add_post("/api/v1/jobs", hub.submit)
    app.router.add_get("/api/v1/jobs", hub.list_jobs)
    app.router.add_get("/api/v1/jobs/{job_id}", hub.get_job)
    app.router.add_get("/api/v1/jobs/{job_id}/summary", hub.get_summary)
    app.router.add_get("/api/v1/jobs/{job_id}/dlq", hub.list_dlq)
    app.router.add_post("/api/v1/jobs/{job_id}/dlq/replay", hub.replay)
    app.router.add_post("/api/v1/jobs/{job_id}/resume", hub.resume)
    app["hub"] = hub
    return app


async def _serve(args: argparse.Namespace) -> None:
    state_dir = Path(args.state_dir).resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    connector = aiohttp.TCPConnector(limit=256, ttl_dns_cache=60)
    session = aiohttp.ClientSession(connector=connector)
    http = HttpClient(session)
    cache = CacheClient(http, args.cache_url)
    broker = BrokerClient(http, args.broker_url)
    os_client = ObjectStoreClient(http, args.objectstore_url, args.bucket)
    manager = JobManager(
        state_dir=state_dir,
        bucket=args.bucket,
        max_concurrency=args.max_concurrency,
        queue_capacity=args.queue_capacity,
        cache=cache,
        broker=broker,
        objectstore=os_client,
    )
    hub = Hub(manager, cache, broker, os_client, args.bucket)
    app = build_app(hub)
    stop = asyncio.Event()

    async def _shutdown(_app: web.Application) -> None:
        stop.set()

    app.on_shutdown.append(_shutdown)
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(__import__("signal"), sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, args.host, args.port)
    await site.start()
    print(f"STREAMFORGE_HUB_READY http://{args.host}:{args.port}", flush=True)
    try:
        await hub.start()
        await manager.start()
        await stop.wait()
    finally:
        await manager.stop()
        await hub.stop()
        await runner.cleanup()
        await session.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="StreamForge Hub Server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--state-dir", required=True)
    ap.add_argument("--broker-url", required=True)
    ap.add_argument("--cache-url", required=True)
    ap.add_argument("--objectstore-url", required=True)
    ap.add_argument("--bucket", default=DEFAULT_BUCKET)
    ap.add_argument("--max-concurrency", type=int, default=4)
    ap.add_argument("--queue-capacity", type=int, default=16)
    args = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        asyncio.run(_serve(args))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
