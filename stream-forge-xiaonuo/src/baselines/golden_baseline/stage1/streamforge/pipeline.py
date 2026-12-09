# -*- coding: utf-8 -*-
"""模块二（Stage 1 黄金基线 · xiaonuo-v5.0）：并发分片确定性命名 + 非阻塞清洗 + 强杀增量续传 + 504 内容哈希摘要写入。"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterator

from .clients import DownstreamClients
from .parser import iter_binary_frames, iter_text_records
from .storage import StateStore, now_iso

LEVEL_MAP = {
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

_PART_RE = re.compile(r"part-(\d+)\.ndjson$")
_SHARD_PART_RE = re.compile(r"s(\d+)-p(\d+)\.ndjson$")
_ISO_Z_RE = re.compile(r"^(20\d{2}|2100)-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])T([01]\d|2[0-3]):[0-5]\d:[0-5]\dZ$")
_TS_CACHE: dict[Any, str | None] = {}
_TS_CACHE_MAX = 512


def _parse_timestamp_utc(raw_ts: Any) -> str | None:
    if raw_ts is None or isinstance(raw_ts, bool):
        return None
    if isinstance(raw_ts, str):
        cached = _TS_CACHE.get(raw_ts)
        if cached is not None or raw_ts in _TS_CACHE:
            return cached
        s = raw_ts.strip()
        if not s:
            return None
        if len(s) == 20 and s[19] == "Z" and _ISO_Z_RE.match(s):
            if len(_TS_CACHE) >= _TS_CACHE_MAX:
                _TS_CACHE.clear()
            _TS_CACHE[raw_ts] = s
            return s
    dt: datetime.datetime | None = None
    if isinstance(raw_ts, (int, float)):
        sec = float(raw_ts)
        if sec > 1e11:
            sec /= 1000.0
        try:
            dt = datetime.datetime.fromtimestamp(sec, tz=datetime.timezone.utc)
        except Exception:
            return None
    elif isinstance(raw_ts, str):
        s = raw_ts.strip()
        try:
            num = float(s)
            if num > 1e11:
                num /= 1000.0
            dt = datetime.datetime.fromtimestamp(num, tz=datetime.timezone.utc)
        except ValueError:
            pass
        if dt is None:
            try:
                iso = s.replace("Z", "+00:00")
                d = datetime.datetime.fromisoformat(iso)
                dt = d.replace(tzinfo=datetime.timezone.utc) if d.tzinfo is None else d.astimezone(datetime.timezone.utc)
            except ValueError:
                pass
        if dt is None:
            try:
                d = datetime.datetime.strptime(s, "%Y/%m/%d %H:%M:%S")
                dt = d.replace(tzinfo=datetime.timezone.utc)
            except ValueError:
                if len(_TS_CACHE) >= _TS_CACHE_MAX:
                    _TS_CACHE.clear()
                _TS_CACHE[raw_ts] = None
                return None
    if dt is None or not (2000 <= dt.year <= 2100):
        return None
    out = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(raw_ts, str):
        if len(_TS_CACHE) >= _TS_CACHE_MAX:
            _TS_CACHE.clear()
        _TS_CACHE[raw_ts] = out
    return out


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_JSON", "record is not a JSON object"

    eid = raw_record.get("event_id")
    if eid is None:
        eid = raw_record.get("id")
    if not isinstance(eid, str) or not eid.strip():
        return None, "ERR_MISSING_EVENT_ID", "missing or empty event_id"
    eid = eid.strip()

    dev = raw_record.get("device_id") or raw_record.get("device") or raw_record.get("dev_id")
    if not isinstance(dev, str) or not dev.strip():
        return None, "ERR_MISSING_DEVICE", "missing or empty device_id"
    dev = dev.strip().upper()

    raw_ts = raw_record.get("ts")
    if raw_ts is None:
        raw_ts = raw_record.get("timestamp")
        if raw_ts is None:
            raw_ts = raw_record.get("time")
    ts_iso = _parse_timestamp_utc(raw_ts)
    if ts_iso is None:
        return None, "ERR_INVALID_TS", f"invalid timestamp: {raw_ts!r}"

    metric = raw_record.get("metric") or raw_record.get("name")
    if not isinstance(metric, str) or not metric.strip():
        return None, "ERR_MISSING_METRIC", "missing or empty metric"
    metric = metric.strip().lower()

    raw_val = raw_record.get("value") if "value" in raw_record else raw_record.get("val")
    if isinstance(raw_val, bool) or raw_val is None:
        return None, "ERR_INVALID_VALUE", "missing or boolean value"
    try:
        v = float(raw_val.strip().replace(",", "")) if isinstance(raw_val, str) else float(raw_val)
    except Exception:
        return None, "ERR_INVALID_VALUE", f"non-numeric value: {raw_val!r}"
    if v != v or abs(v) == float("inf") or abs(v) > 1e9:
        return None, "ERR_INVALID_VALUE", f"out-of-range value: {v}"

    unit_raw = str(raw_record.get("unit") or "").strip()
    ul = unit_raw.lower()
    if metric == "temp":
        if ul in ("f", "fahrenheit"):
            v = (v - 32.0) * 5.0 / 9.0
            unit = "C"
        elif ul in ("c", "celsius"):
            unit = "C"
        else:
            unit = unit_raw
        if v < -100.0 or v > 300.0:
            return None, "ERR_INVALID_VALUE", f"temperature out of range [-100, 300] C: {v}"
    elif metric == "latency_ms":
        if ul in ("s", "sec"):
            v = v * 1000.0
            unit = "ms"
        elif ul == "ms":
            unit = "ms"
        else:
            unit = unit_raw
    elif metric == "voltage":
        if ul == "mv":
            v = v / 1000.0
            unit = "V"
        elif ul == "v":
            unit = "V"
        else:
            unit = unit_raw
    else:
        unit = unit_raw
    v = round(v, 4)

    lvl_raw = raw_record.get("level") or raw_record.get("severity") or raw_record.get("lvl")
    if lvl_raw is None or (isinstance(lvl_raw, str) and not lvl_raw.strip()):
        level = "INFO"
    else:
        level = LEVEL_MAP.get(str(lvl_raw).strip().upper())
        if not level:
            return None, "ERR_INVALID_LEVEL", f"invalid level: {lvl_raw!r}"

    region_raw = raw_record.get("region") or raw_record.get("zone")
    region = str(region_raw).strip() if region_raw is not None and str(region_raw).strip() else "UNKNOWN"

    return (
        {
            "event_id": eid,
            "device_id": dev,
            "ts": ts_iso,
            "metric": metric,
            "value": v,
            "unit": unit,
            "level": level,
            "region": region,
        },
        None,
        None,
    )


def make_dlq_id(job_id: str, source_file: str, source_offset: int, error_code: str) -> str:
    raw = f"{job_id}|{source_file}|{source_offset}|{error_code}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _consume_shard_batch(
    gen: Iterator[dict[str, Any]],
    *,
    job_id: str,
    shard_name: str,
    shard_kind: str,
    batch_size: int,
    last_offset: int,
    last_lineno: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int, int, int, bool]:
    candidates: list[dict[str, Any]] = []
    dlqs: list[dict[str, Any]] = []
    seen_local: set[str] = set()
    b_total = 0
    b_dups = 0
    b_bytes = 0
    exhausted = False
    ts = now_iso()

    while len(candidates) + len(dlqs) < batch_size and b_bytes < 180_000:
        try:
            parsed = next(gen)
        except StopIteration:
            exhausted = True
            break

        last_offset = int(parsed.get("next_offset", last_offset))
        if shard_kind == "text":
            last_lineno = int(parsed.get("source_offset", last_lineno))
        b_total += 1

        if parsed.get("parse_error"):
            err_code = str(parsed["parse_error"])
            dlq_id = make_dlq_id(job_id, shard_name, int(parsed["source_offset"]), err_code)
            dlqs.append(
                {
                    "dlq_id": dlq_id,
                    "job_id": job_id,
                    "stage": "parse",
                    "error_code": err_code,
                    "error_message": f"parse failed: {err_code}",
                    "source_file": shard_name,
                    "source_offset": int(parsed["source_offset"]),
                    "raw_payload": str(parsed.get("raw_payload") or "")[:1024],
                    "raw_record": None,
                    "created_at": ts,
                    "replayed": False,
                    "replay_attempts": 0,
                }
            )
        else:
            norm, err_code, err_msg = clean_record(parsed.get("raw_record") or {})
            if err_code is not None or norm is None:
                code = err_code or "ERR_CLEAN_FAILED"
                dlq_id = make_dlq_id(job_id, shard_name, int(parsed["source_offset"]), code)
                dlqs.append(
                    {
                        "dlq_id": dlq_id,
                        "job_id": job_id,
                        "stage": "clean",
                        "error_code": code,
                        "error_message": err_msg or code,
                        "source_file": shard_name,
                        "source_offset": int(parsed["source_offset"]),
                        "raw_payload": str(parsed.get("raw_payload") or "")[:1024],
                        "raw_record": parsed.get("raw_record"),
                        "created_at": ts,
                        "replayed": False,
                        "replay_attempts": 0,
                    }
                )
            else:
                eid = norm["event_id"]
                if eid in seen_local:
                    b_dups += 1
                else:
                    seen_local.add(eid)
                    candidates.append(norm)
                    b_bytes += (len(eid) * 3) if len(eid) > 48 else 65

    return candidates, dlqs, b_total, b_dups, last_offset, last_lineno, exhausted


class PipelineEngine:
    """多阶段非阻塞异步流水线引擎（Stage 1 黄金基线 · xiaonuo-v5.0）。"""

    def __init__(
        self,
        store: StateStore,
        clients: DownstreamClients,
        *,
        max_concurrency: int = 4,
        queue_capacity: int = 16,
        batch_size: int = 2400,
    ) -> None:
        self.store = store
        self.clients = clients
        self.max_concurrency = max(1, int(max_concurrency))
        self.queue_capacity = max(1, int(queue_capacity))
        self.batch_size = max(100, int(batch_size))

        self.job_queue: asyncio.Queue[str] = asyncio.Queue(maxsize=self.queue_capacity)
        self.queued_jobs: set[str] = set()
        self.active_jobs: set[str] = set()
        self._workers: list[asyncio.Task] = []
        self._replay_locks: dict[str, asyncio.Lock] = {}
        self._stopping = False
        self.stage_stats = {
            "ingest": {"processed": 0, "inflight": 0},
            "parse": {"processed": 0, "inflight": 0},
            "clean_dedup": {"processed": 0, "inflight": 0},
            "aggregate_sink": {"processed": 0, "inflight": 0},
        }

    async def start(self) -> None:
        self._stopping = False
        for i in range(self.max_concurrency):
            self._workers.append(asyncio.create_task(self._worker_loop(i)))
        incomplete = await asyncio.to_thread(self.store.list_incomplete_jobs)
        for job in incomplete:
            await self.enqueue_existing(job["job_id"])

    async def stop(self) -> None:
        self._stopping = True
        for t in self._workers:
            t.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    def try_enqueue(self, job_id: str) -> bool:
        if job_id in self.active_jobs or job_id in self.queued_jobs:
            return True
        if self.job_queue.full():
            return False
        self.queued_jobs.add(job_id)
        self.job_queue.put_nowait(job_id)
        return True

    async def enqueue_existing(self, job_id: str) -> bool:
        if job_id in self.active_jobs or job_id in self.queued_jobs:
            return True
        if self.job_queue.full():
            return False
        self.queued_jobs.add(job_id)
        await self.job_queue.put(job_id)
        return True

    async def _worker_loop(self, worker_id: int) -> None:
        while not self._stopping:
            try:
                job_id = await self.job_queue.get()
            except asyncio.CancelledError:
                break
            try:
                self.queued_jobs.discard(job_id)
                if job_id in self.active_jobs:
                    continue
                self.active_jobs.add(job_id)
                await self._run_job(job_id)
            except asyncio.CancelledError:
                break
            except Exception as e:
                await asyncio.to_thread(self.store.set_job_status, job_id, "failed", str(e))
            finally:
                self.active_jobs.discard(job_id)
                self.job_queue.task_done()

    async def _cleanup_uncommitted_parts(self, job_id: str, shards: list[dict[str, Any]], legacy_next_part_seq: int) -> None:
        prefix = f"jobs/{job_id}/clean/"
        objs = await self.clients.list_objects(prefix)
        shard_seqs = {int(s["shard_idx"]): int(s.get("committed_part_seq", 1)) for s in shards}
        for obj in objs:
            key = str(obj.get("key") or "")
            ms = _SHARD_PART_RE.search(key)
            if ms:
                s_idx, p_seq = int(ms.group(1)), int(ms.group(2))
                if p_seq >= shard_seqs.get(s_idx, 1):
                    await self.clients.delete_object(key)
                continue
            m = _PART_RE.search(key)
            if m and int(m.group(1)) >= legacy_next_part_seq:
                await self.clients.delete_object(key)

    async def _publish_dlq_batch(self, job_id: str, dlqs: list[dict[str, Any]]) -> None:
        if not dlqs:
            return
        sem = asyncio.Semaphore(8)

        async def _pub(d: dict[str, Any]) -> None:
            async with sem:
                await self.clients.publish_broker(
                    f"dlq:{job_id}",
                    d,
                    idempotency_key=f"{job_id}:dlq:{d['dlq_id']}",
                )

        await asyncio.gather(*(_pub(d) for d in dlqs))

    async def _put_summary_object(self, job_id: str, summary: dict[str, Any]) -> None:
        payload = json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        await self.clients.put_object(
            f"jobs/{job_id}/summary.json",
            payload,
            idempotency_key=f"{job_id}:summary:{digest[:16]}",
            content_type="application/json",
            expected_etag=digest,
        )

    async def _run_job(self, job_id: str) -> None:
        job = await asyncio.to_thread(self.store.get_job, job_id)
        if not job or job["status"] == "completed":
            return

        await asyncio.to_thread(self.store.set_job_status, job_id, "running")
        legacy_next_seq = await asyncio.to_thread(self.store.get_committed_part_seq, job_id)
        shards = await asyncio.to_thread(self.store.get_shards, job_id)
        await self._cleanup_uncommitted_parts(job_id, shards, legacy_next_seq)

        pending = [s for s in shards if not s["done"]]
        job_conc = max(1, min(int(job.get("max_concurrency", 1)), self.max_concurrency, len(pending) or 1))
        if job_conc <= 1:
            for shard in pending:
                await self._process_shard(
                    job_id=job_id,
                    shard_idx=int(shard["shard_idx"]),
                    shard_path=Path(shard["shard_path"]),
                    shard_kind=shard["shard_kind"],
                    start_offset=int(shard["committed_offset"]),
                    start_lineno=int(shard.get("committed_lineno", 0)),
                    next_part_seq=int(shard.get("committed_part_seq", 1)),
                    dedup_lock=None,
                    inflight_eids=None,
                )
        else:
            dedup_lock = asyncio.Lock()
            inflight_eids: set[str] = set()
            sem = asyncio.Semaphore(job_conc)

            async def _run_one(sh: dict[str, Any]) -> None:
                async with sem:
                    await self._process_shard(
                        job_id=job_id,
                        shard_idx=int(sh["shard_idx"]),
                        shard_path=Path(sh["shard_path"]),
                        shard_kind=sh["shard_kind"],
                        start_offset=int(sh["committed_offset"]),
                        start_lineno=int(sh.get("committed_lineno", 0)),
                        next_part_seq=int(sh.get("committed_part_seq", 1)),
                        dedup_lock=dedup_lock,
                        inflight_eids=inflight_eids,
                    )

            await asyncio.gather(*(_run_one(s) for s in pending))

        await asyncio.to_thread(self.store.set_job_status, job_id, "completed")
        summary = await asyncio.to_thread(self.store.get_summary, job_id)
        if summary:
            await self._put_summary_object(job_id, summary)

    async def _process_shard(
        self,
        *,
        job_id: str,
        shard_idx: int,
        shard_path: Path,
        shard_kind: str,
        start_offset: int,
        start_lineno: int = 0,
        next_part_seq: int = 1,
        dedup_lock: asyncio.Lock | None = None,
        inflight_eids: set[str] | None = None,
    ) -> int:
        self.stage_stats["ingest"]["inflight"] += 1
        p_stats: dict[str, int] = {}
        prev_stats = {"total_frames": 0, "control_frames": 0, "corrupt_frames": 0, "encoding_fallbacks": 0}
        last_offset = start_offset
        last_lineno = start_lineno

        gen = (
            iter_binary_frames(shard_path, stats=p_stats, start_offset=start_offset)
            if shard_kind == "binary"
            else iter_text_records(shard_path, stats=p_stats, start_offset=start_offset, start_lineno=start_lineno)
        )
        try:
            while True:
                candidates, dlqs, b_total, b_dups, last_offset, last_lineno, exhausted = await asyncio.to_thread(
                    _consume_shard_batch,
                    gen,
                    job_id=job_id,
                    shard_name=shard_path.name,
                    shard_kind=shard_kind,
                    batch_size=self.batch_size,
                    last_offset=last_offset,
                    last_lineno=last_lineno,
                )
                self.stage_stats["parse"]["processed"] += b_total
                self.stage_stats["clean_dedup"]["processed"] += b_total

                delta_frames = {k: int(p_stats.get(k, 0)) - prev_stats[k] for k in prev_stats}
                for k in prev_stats:
                    prev_stats[k] = int(p_stats.get(k, 0))

                has_frame_delta = any(v > 0 for v in delta_frames.values())
                if candidates or dlqs or b_total > 0 or has_frame_delta or exhausted:
                    batch_valid: list[dict[str, Any]] = []
                    reserved_eids: list[str] = []
                    if candidates:
                        if dedup_lock is not None and inflight_eids is not None:
                            async with dedup_lock:
                                existing = await asyncio.to_thread(
                                    self.store.find_existing_event_ids,
                                    job_id,
                                    [r["event_id"] for r in candidates],
                                )
                                for r in candidates:
                                    eid = r["event_id"]
                                    if eid in existing or eid in inflight_eids:
                                        b_dups += 1
                                    else:
                                        inflight_eids.add(eid)
                                        reserved_eids.append(eid)
                                        batch_valid.append(r)
                        else:
                            existing = await asyncio.to_thread(
                                self.store.find_existing_event_ids,
                                job_id,
                                [r["event_id"] for r in candidates],
                            )
                            for r in candidates:
                                if r["event_id"] in existing:
                                    b_dups += 1
                                else:
                                    batch_valid.append(r)

                    self.stage_stats["aggregate_sink"]["inflight"] += 1
                    try:
                        part_to_commit = next_part_seq
                        if batch_valid:
                            ndjson = "".join(
                                json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in batch_valid
                            ).encode("utf-8")
                            part_key = f"jobs/{job_id}/clean/s{shard_idx:03d}-p{part_to_commit:05d}.ndjson"
                            await self.clients.put_object(
                                part_key,
                                ndjson,
                                idempotency_key=f"{job_id}:s{shard_idx:03d}-p{part_to_commit:05d}",
                            )
                            next_part_seq = part_to_commit + 1

                        await self._publish_dlq_batch(job_id, dlqs)
                        await asyncio.to_thread(
                            self.store.commit_batch_checkpoint,
                            job_id=job_id,
                            shard_path=str(shard_path),
                            committed_offset=last_offset,
                            committed_lineno=last_lineno,
                            shard_done=exhausted,
                            new_shard_part_seq=next_part_seq,
                            valid_records=batch_valid,
                            dlq_records=dlqs,
                            delta_total_records=b_total,
                            delta_duplicates=b_dups,
                            delta_frames=delta_frames,
                        )
                        self.stage_stats["aggregate_sink"]["processed"] += len(batch_valid)
                    finally:
                        if reserved_eids and inflight_eids is not None:
                            for eid in reserved_eids:
                                inflight_eids.discard(eid)
                        self.stage_stats["aggregate_sink"]["inflight"] -= 1

                if exhausted:
                    break
            self.stage_stats["ingest"]["processed"] += 1
            return next_part_seq
        finally:
            try:
                gen.close()
            except Exception:
                pass
            self.stage_stats["ingest"]["inflight"] -= 1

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
        lock = self._replay_locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            total, items = await asyncio.to_thread(
                self.store.query_dlq,
                job_id,
                error_code=error_code,
                stage=stage,
                dlq_ids=dlq_ids,
                limit=100000,
                offset=0,
            )
            skipped_already = 0
            resolved_pairs: list[tuple[str, dict[str, Any]]] = []
            dup_ids: list[str] = []
            failed_ids: list[str] = []
            batch_seen: set[str] = set()

            for item in items:
                if item["replayed"]:
                    skipped_already += 1
                    continue
                raw_rec = item.get("raw_record")
                if raw_rec is None and isinstance(item.get("raw_payload"), str):
                    try:
                        raw_rec = json.loads(item["raw_payload"])
                    except Exception:
                        raw_rec = None
                if not isinstance(raw_rec, dict):
                    failed_ids.append(item["dlq_id"])
                    continue
                merged = dict(raw_rec)
                if override_fixes:
                    merged.update(override_fixes)
                norm, err_code, _ = clean_record(merged)
                if err_code is not None or norm is None:
                    failed_ids.append(item["dlq_id"])
                    continue
                eid = norm["event_id"]
                if eid in batch_seen or await asyncio.to_thread(self.store.has_event_id, job_id, eid):
                    dup_ids.append(item["dlq_id"])
                else:
                    batch_seen.add(eid)
                    resolved_pairs.append((item["dlq_id"], norm))

            if not dry_run and (resolved_pairs or dup_ids or failed_ids):
                rep_seq = await asyncio.to_thread(self.store.alloc_replay_seq, job_id)
                if resolved_pairs:
                    ndjson = "".join(
                        json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for _, r in resolved_pairs
                    ).encode("utf-8")
                    await self.clients.put_object(
                        f"jobs/{job_id}/clean/replay-{rep_seq:05d}.ndjson",
                        ndjson,
                        idempotency_key=f"{job_id}:replay-{rep_seq:05d}",
                    )
                    rep_seq += 1
                await asyncio.to_thread(
                    self.store.commit_replay_results,
                    job_id=job_id,
                    resolved_pairs=resolved_pairs,
                    duplicate_dlq_ids=dup_ids,
                    failed_dlq_ids=failed_ids,
                    new_replay_seq=rep_seq,
                )
                summary = await asyncio.to_thread(self.store.get_summary, job_id)
                if summary:
                    await self._put_summary_object(job_id, summary)

            return {
                "job_id": job_id,
                "matched": total,
                "replayed": len(items) - skipped_already,
                "resolved": len(resolved_pairs),
                "still_failed": len(failed_ids),
                "skipped_already_replayed": skipped_already,
                "dry_run": bool(dry_run),
            }
