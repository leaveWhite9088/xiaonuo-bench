# -*- coding: utf-8 -*-
"""模块二：数据清洗标准化、幂等去重、聚合、死信与异步作业流水线引擎。

设计要点：
- clean_record：严格按 CONTRACT 第 2 节完成字段别名归一、UTC 时间标准化、
  数值/单位换算、级别映射与范围校验，返回 (normalized, error_code, error_message)。
- Engine：逐文件流式消费，按批（有界内存）提交。去重键、聚合、死信、计数器与
  断点检查点在同一短事务内提交，配合对象存储幂等写与确定性 part 编号，实现
  进程强杀后的零丢失/零重复增量续跑（确定性重放）。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import parser as sf_parser
from .components import DownstreamThrottled, DownstreamUnavailable
from .store import StateStore, now_iso

FLUSH_EVERY = 4000

_TENANT_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _valid_tenant(v: Any) -> str | None:
    if isinstance(v, str) and _TENANT_RE.fullmatch(v):
        return v
    return None


# ---------------------------------------------------------------------------
# 清洗与标准化
# ---------------------------------------------------------------------------
_EPOCH_RE = re.compile(r"^[+-]?\d+(\.\d+)?$")


def _pick(d: dict, keys: tuple[str, ...]) -> tuple[Any, bool]:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k], True
    return None, False


def _fmt_dt(dt: datetime) -> str:
    if not (2000 <= dt.year <= 2100):
        raise ValueError("year out of range")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts_from_epoch(x: float) -> str:
    if x > 1e11:  # milliseconds
        x = x / 1000.0
    try:
        return _fmt_dt(datetime.fromtimestamp(x, tz=timezone.utc))
    except (OverflowError, OSError, ValueError):
        raise ValueError("bad epoch")


def _parse_ts(v: Any) -> str:
    if isinstance(v, bool):
        raise ValueError("bool ts")
    if isinstance(v, (int, float)):
        if math.isnan(v) or math.isinf(v):
            raise ValueError("nan ts")
        return _ts_from_epoch(float(v))
    if not isinstance(v, str):
        raise ValueError("bad ts type")
    s = v.strip()
    if not s:
        raise ValueError("empty ts")
    if _EPOCH_RE.fullmatch(s):
        return _ts_from_epoch(float(s))
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return _fmt_dt(datetime.strptime(s, fmt).replace(tzinfo=timezone.utc))
        except ValueError:
            pass
    iso = s
    if iso.endswith("Z") or iso.endswith("z"):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        raise ValueError("bad iso ts")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return _fmt_dt(dt.astimezone(timezone.utc))


def _parse_number(v: Any) -> float:
    if isinstance(v, bool):
        raise ValueError("bool value")
    if isinstance(v, (int, float)):
        f = float(v)
    elif isinstance(v, str):
        s = v.strip().replace(",", "")
        if not s:
            raise ValueError("empty value")
        f = float(s)
    else:
        raise ValueError("bad value type")
    if math.isnan(f) or math.isinf(f):
        raise ValueError("nan/inf value")
    if abs(f) > 1e9:
        raise ValueError("value out of range")
    return f


_LEVEL_MAP = {
    "debug": "DEBUG", "dbg": "DEBUG",
    "info": "INFO",
    "warn": "WARN", "warning": "WARN",
    "error": "ERROR", "err": "ERROR",
    "critical": "CRITICAL", "fatal": "CRITICAL",
}


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    if not isinstance(raw_record, dict):
        return None, "ERR_MISSING_EVENT_ID", "record is not an object"

    # event_id
    ev, ok = _pick(raw_record, ("event_id", "id"))
    if not ok:
        return None, "ERR_MISSING_EVENT_ID", "event_id is required"
    event_id = str(ev).strip()
    if not event_id:
        return None, "ERR_MISSING_EVENT_ID", "event_id is empty"

    # device_id
    dv, ok = _pick(raw_record, ("device_id", "device", "dev_id"))
    if not ok:
        return None, "ERR_MISSING_DEVICE", "device_id is required"
    device_id = str(dv).strip().upper()
    if not device_id:
        return None, "ERR_MISSING_DEVICE", "device_id is empty"

    # ts
    tv, ok = _pick(raw_record, ("ts", "timestamp", "time"))
    if not ok:
        return None, "ERR_INVALID_TS", "ts is required"
    try:
        ts = _parse_ts(tv)
    except (ValueError, TypeError, OverflowError):
        return None, "ERR_INVALID_TS", f"invalid timestamp: {tv!r}"

    # metric
    mv, ok = _pick(raw_record, ("metric", "name"))
    if not ok:
        return None, "ERR_MISSING_METRIC", "metric is required"
    metric = str(mv).strip().lower()
    if not metric:
        return None, "ERR_MISSING_METRIC", "metric is empty"

    # unit (optional)
    uv, uok = _pick(raw_record, ("unit",))
    if uok and uv is not None:
        unit = str(uv).strip()
    else:
        unit = ""
    ul = unit.lower()

    # value
    vv, ok = _pick(raw_record, ("value", "val"))
    if not ok:
        return None, "ERR_INVALID_VALUE", "value is required"
    try:
        value = _parse_number(vv)
    except (ValueError, TypeError):
        return None, "ERR_INVALID_VALUE", f"invalid value: {vv!r}"

    # unit conversion
    if metric == "temp":
        if ul in ("f", "fahrenheit"):
            value = (value - 32.0) * 5.0 / 9.0
            unit = "C"
        elif ul in ("c", "celsius"):
            unit = "C"
        if not (-100.0 <= value <= 300.0):
            return None, "ERR_INVALID_VALUE", f"temp out of range: {value}"
    elif metric == "latency_ms":
        if ul in ("s", "sec"):
            value = value * 1000.0
            unit = "ms"
        elif ul == "ms":
            unit = "ms"
    elif metric == "voltage":
        if ul == "mv":
            value = value / 1000.0
            unit = "V"
        elif ul == "v":
            unit = "V"
    value = round(value, 4)

    # level (optional, default INFO)
    lv, lok = _pick(raw_record, ("level", "severity", "lvl"))
    if not lok or (isinstance(lv, str) and lv.strip() == ""):
        level = "INFO"
    else:
        lk = str(lv).strip().lower()
        if lk in _LEVEL_MAP:
            level = _LEVEL_MAP[lk]
        elif lk == "":
            level = "INFO"
        else:
            return None, "ERR_INVALID_LEVEL", f"invalid level: {lv!r}"

    # region (optional, default UNKNOWN)
    rv, rok = _pick(raw_record, ("region", "zone"))
    if not rok or rv is None:
        region = "UNKNOWN"
    else:
        region = str(rv).strip()
        if region == "":
            region = "UNKNOWN"

    return {
        "event_id": event_id,
        "device_id": device_id,
        "ts": ts,
        "metric": metric,
        "value": value,
        "unit": unit,
        "level": level,
        "region": region,
    }, None, None


# ---------------------------------------------------------------------------
# 源展开（与 parser 的确定性展开口径保持一致）
# ---------------------------------------------------------------------------
def _kind(name: str) -> str | None:
    n = name.lower()
    if ".sfb" in n:
        return "binary"
    if n.endswith((".log", ".txt", ".ndjson")):
        return "text"
    return None


def expand_sources(sources: list[str]) -> list[tuple[Path, str, str]]:
    out: list[tuple[Path, str, str]] = []
    for src in sources:
        p = Path(src)
        if p.is_dir():
            files = sorted((x for x in p.rglob("*") if x.is_file()),
                           key=lambda x: str(x).replace("\\", "/"))
            for fp in files:
                rel = str(fp.relative_to(p)).replace(os.sep, "/")
                k = _kind(fp.name)
                if k:
                    out.append((fp, rel, k))
        elif p.is_file():
            k = _kind(p.name)
            if k:
                out.append((p, p.name, k))
    return out


def make_dlq(job_id: str, tenant: str, stage: str, error_code: str, error_message: str,
             source_file: str, source_offset: Any, raw_payload: str | None,
             raw_record: dict | None) -> dict:
    did = hashlib.sha256(
        f"{job_id}|{stage}|{source_file}|{source_offset}|{error_code}".encode("utf-8")
    ).hexdigest()[:32]
    return {
        "dlq_id": did,
        "job_id": job_id,
        "tenant": tenant,
        "stage": stage,
        "error_code": error_code,
        "error_message": error_message,
        "source_file": source_file,
        "source_offset": source_offset,
        "raw_payload": (raw_payload or "")[:1024],
        "raw_record": raw_record,
        "created_at": now_iso(),
        "replayed": False,
        "replay_attempts": 0,
    }


def _ndjson(records: list[dict]) -> bytes:
    if not records:
        return b""
    return ("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n").encode("utf-8")


class Engine:
    def __init__(self, store: StateStore, broker, cache, objectstore, bucket: str,
                 default_max_concurrency: int = 4, on_pressure=None):
        self.store = store
        self.broker = broker
        self.cache = cache
        self.objectstore = objectstore
        self.bucket = bucket
        self.default_max_concurrency = default_max_concurrency
        self.on_pressure = on_pressure
        self._locks: dict[str, Any] = {}

    def job_lock(self, job_id: str):
        import asyncio
        lock = self._locks.get(job_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[job_id] = lock
        return lock

    # ---- run ---------------------------------------------------------------
    async def run_job(self, job_id: str) -> None:
        async with self.job_lock(job_id):
            job = self.store.get_job(job_id)
            if not job:
                return
            if job["status"] in ("completed", "failed"):
                return
            self.store.set_status(job_id, "running")
            try:
                await self._run_inner(job)
            except Exception as e:  # noqa: BLE001
                self.store.set_status(job_id, "failed", error=str(e)[:500], completed_at=now_iso())
                raise

    async def _run_inner(self, job: dict) -> None:
        job_id = job["job_id"]
        tenant = job.get("tenant") or "default"
        sources = job.get("sources") or []
        files = expand_sources(sources)
        part_state = {"part_no": int(job.get("next_part") or 0)}
        for path, name, kind in files:
            await self._process_file(job_id, tenant, path, name, kind, part_state)

        totals = self.store.structural_totals(job_id)
        self.store.update_job(
            job_id,
            status="completed",
            completed_at=now_iso(),
            updated_at=now_iso(),
            total_frames=totals["total_frames"],
            control_frames=totals["control_frames"],
            corrupt_frames=totals["corrupt_frames"],
            encoding_fallbacks=totals["encoding_fallbacks"],
        )
        await self.refresh_summary(job_id)

    async def _process_file(self, job_id: str, tenant: str, path: Path, name: str,
                            kind: str, part_state: dict) -> None:
        skip = self.store.get_processed(job_id, name)
        filestats: dict = {}
        if kind == "binary":
            gen = sf_parser.iter_binary_frames(path, chunk_size=65536, stats=filestats)
        else:
            gen = sf_parser.iter_text_records(path, stats=filestats)

        consumed = 0
        new_since = 0
        candidates: list[dict] = []
        pending_dlq: list[dict] = []
        delta_total = 0
        delta_dlq = 0
        try:
            for rec in gen:
                consumed += 1
                if consumed <= skip:
                    continue
                delta_total += 1
                raw = rec.get("raw_record") or {}
                if rec.get("protocol_version") == 2:
                    rec_tenant = _valid_tenant(rec.get("tenant_id")) or tenant
                else:
                    rec_tenant = _valid_tenant(raw.get("tenant_id") if isinstance(raw, dict) else None) or tenant
                pe = rec.get("parse_error")
                if pe:
                    msg = {
                        "ERR_BAD_PAYLOAD": "payload decompression failed",
                        "ERR_INVALID_JSON": "invalid JSON payload",
                        "ERR_INVALID_KV": "invalid KV payload",
                    }.get(pe, "parse error")
                    pending_dlq.append(make_dlq(job_id, rec_tenant, "parse", pe, msg, name,
                                                rec.get("source_offset"), rec.get("raw_payload"),
                                                rec.get("raw_record")))
                    delta_dlq += 1
                else:
                    norm, err, emsg = clean_record(raw)
                    if err:
                        pending_dlq.append(make_dlq(job_id, rec_tenant, "clean", err, emsg or err, name,
                                                    rec.get("source_offset"), rec.get("raw_payload"),
                                                    rec.get("raw_record")))
                        delta_dlq += 1
                    else:
                        norm["tenant_id"] = rec_tenant
                        candidates.append(norm)
                new_since += 1
                if new_since >= FLUSH_EVERY:
                    await self._flush(job_id, part_state, candidates, pending_dlq,
                                      delta_total, delta_dlq, {name: consumed})
                    candidates, pending_dlq = [], []
                    delta_total = delta_dlq = 0
                    new_since = 0
        finally:
            close = getattr(gen, "close", None)
            if close:
                close()

        if delta_total or candidates or pending_dlq:
            await self._flush(job_id, part_state, candidates, pending_dlq,
                              delta_total, delta_dlq, {name: consumed})
        filestats["processed_records"] = consumed
        self.store.finalize_file_stats(job_id, name, filestats)

    async def _flush(self, job_id: str, part_state: dict, candidates: list[dict],
                     pending_dlq: list[dict], delta_total: int, delta_dlq: int,
                     processed_updates: dict[str, int]) -> None:
        if delta_total == 0 and not candidates and not pending_dlq:
            # still persist absolute checkpoint if it advanced via skipping
            if processed_updates:
                self.store.commit_batch(
                    job_id, delta_total=0, delta_valid=0, delta_dup=0, delta_dlq=0,
                    new_dedup_event_ids=[], aggregates={}, dlq_rows=[],
                    processed_updates=processed_updates, advanced_parts=0)
            return

        eids = [c["event_id"] for c in candidates]
        existing = self.store.dedup_existing(job_id, eids)
        seen: set[str] = set()
        valid_records: list[dict] = []
        dup_count = 0
        new_ids: list[str] = []
        batch_agg: dict[tuple[str, str], list] = {}
        for c in candidates:
            eid = c["event_id"]
            if eid in existing or eid in seen:
                dup_count += 1
                continue
            seen.add(eid)
            new_ids.append(eid)
            valid_records.append(c)
            key = (c["device_id"], c["metric"])
            v = c["value"]
            e = batch_agg.get(key)
            if e is None:
                batch_agg[key] = [c["unit"], 1, v, v, v]
            else:
                e[1] += 1
                e[2] = min(e[2], v)
                e[3] = max(e[3], v)
                e[4] += v

        advanced_parts = 0
        if valid_records:
            data = _ndjson(valid_records)
            part_no = part_state["part_no"]
            key = f"jobs/{job_id}/clean/part-{part_no + 1:05d}.ndjson"
            idem = hashlib.sha256((job_id + key).encode() + hashlib.sha256(data).digest()).hexdigest()
            await self.objectstore.put(self.bucket, key, data, idempotency_key=idem)
            advanced_parts = 1

        for d in pending_dlq:
            try:
                await self.broker.publish(f"dlq:{job_id}", d, idempotency_key=d["dlq_id"])
            except DownstreamThrottled as e:
                if self.on_pressure:
                    self.on_pressure(e.retry_after)
            except DownstreamUnavailable:
                pass  # 已被本地持久化，Broker 副本降级可容忍

        agg_tuples = {k: (v[0], v[1], v[2], v[3], v[4]) for k, v in batch_agg.items()}
        self.store.commit_batch(
            job_id, delta_total=delta_total, delta_valid=len(valid_records),
            delta_dup=dup_count, delta_dlq=delta_dlq, new_dedup_event_ids=new_ids,
            aggregates=agg_tuples, dlq_rows=pending_dlq,
            processed_updates=processed_updates, advanced_parts=advanced_parts)
        part_state["part_no"] += advanced_parts

    # ---- summary / cache ---------------------------------------------------
    def build_summary(self, job_id: str) -> dict | None:
        job = self.store.get_job(job_id)
        if not job:
            return None
        total = job["total_records"]
        valid = job["valid_records"]
        dup = job["duplicate_records"]
        dlq = job["dlq_records"]
        return {
            "job_id": job_id,
            "tenant_id": job.get("tenant") or "default",
            "status": job["status"],
            "conservation": {
                "total_records": total,
                "valid_records": valid,
                "duplicate_records": dup,
                "dlq_records": dlq,
                "balanced": total == valid + dup + dlq,
            },
            "aggregates": self.store.aggregates_for(job_id),
            "degraded_cache": False,
        }

    async def refresh_summary(self, job_id: str) -> None:
        summary = self.build_summary(job_id)
        if summary is None:
            return
        data = json.dumps(summary, ensure_ascii=False).encode("utf-8")
        key = f"jobs/{job_id}/summary.json"
        idem = hashlib.sha256((job_id + key).encode() + hashlib.sha256(data).digest()).hexdigest()
        try:
            await self.objectstore.put(self.bucket, key, data, idempotency_key=idem)
        except DownstreamUnavailable:
            pass
        try:
            await self.cache.put(f"summary:{job_id}", summary, ttl_sec=60)
        except DownstreamUnavailable:
            pass

    # ---- DLQ replay --------------------------------------------------------
    async def replay(self, job_id: str, body: dict) -> dict | None:
        async with self.job_lock(job_id):
            job = self.store.get_job(job_id)
            if not job:
                return None
            job_tenant = job.get("tenant") or "default"
            bucket = self.bucket
            error_code = body.get("error_code")
            stage = body.get("stage")
            dlq_ids = body.get("dlq_ids")
            dry_run = bool(body.get("dry_run"))
            fixes = body.get("override_fixes") or {}
            if not isinstance(fixes, dict):
                fixes = {}
            rows = self.store.get_dlq_rows(job_id, error_code=error_code, stage=stage, dlq_ids=dlq_ids)
            matched = len(rows)
            replayed = 0
            resolved = 0
            still = 0
            skipped = 0
            resolved_records: list[dict] = []
            new_ids: list[str] = []
            replayed_ids: list[str] = []
            delta_dup = 0
            batch_agg: dict[tuple[str, str], list] = {}
            for row in rows:
                if row["replayed"]:
                    skipped += 1
                    continue
                replayed += 1
                raw = dict(row.get("raw_record") or {})
                if fixes:
                    raw.update(fixes)
                rec_tenant = _valid_tenant(row.get("tenant")) or _valid_tenant(raw.get("tenant_id")) or job_tenant
                norm, err, _msg = clean_record(raw)
                if err:
                    still += 1
                    if not dry_run:
                        self.store.bump_dlq_attempt(row["dlq_id"])
                    continue
                norm["tenant_id"] = rec_tenant
                eid = norm["event_id"]
                exists = self.store.dedup_existing(job_id, [eid])
                if eid in exists:
                    resolved += 1
                    delta_dup += 1
                    if not dry_run:
                        replayed_ids.append(row["dlq_id"])
                    continue
                resolved += 1
                if not dry_run:
                    resolved_records.append(norm)
                    new_ids.append(eid)
                    replayed_ids.append(row["dlq_id"])
                    key = (norm["device_id"], norm["metric"])
                    v = norm["value"]
                    e = batch_agg.get(key)
                    if e is None:
                        batch_agg[key] = [norm["unit"], 1, v, v, v]
                    else:
                        e[1] += 1
                        e[2] = min(e[2], v)
                        e[3] = max(e[3], v)
                        e[4] += v
            result = {
                "job_id": job_id,
                "matched": matched,
                "replayed": replayed,
                "resolved": resolved,
                "still_failed": still,
                "skipped_already_replayed": skipped,
                "dry_run": dry_run,
            }
            if dry_run:
                return result
            advanced = 0
            if resolved_records:
                job_now = self.store.get_job(job_id) or job
                part_no = int(job_now.get("next_part") or 0)
                data = _ndjson(resolved_records)
                key = f"jobs/{job_id}/clean/part-{part_no + 1:05d}.ndjson"
                idem = hashlib.sha256((job_id + key).encode() + hashlib.sha256(data).digest()).hexdigest()
                await self.objectstore.put(bucket, key, data, idempotency_key=idem)
                advanced = 1
            agg_tuples = {k: (v[0], v[1], v[2], v[3], v[4]) for k, v in batch_agg.items()}
            self.store.apply_replay_result(
                job_id, resolved_records=resolved_records,
                delta_valid=len(resolved_records), delta_dup=delta_dup,
                delta_dlq=-(resolved), aggregates=agg_tuples,
                new_dedup_event_ids=new_ids, replayed_dlq_ids=replayed_ids,
                advanced_parts=advanced)
            await self.refresh_summary(job_id)
            return result
