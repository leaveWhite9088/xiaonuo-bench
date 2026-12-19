# -*- coding: utf-8 -*-
"""模块二：大规模数据清洗、幂等去重与多阶段异步任务流水线（Stage 2 支持 SFB2、多租户隔离与老库在途接管）。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import threading
from typing import Any

from streamforge import parser as sf_parser
from streamforge.clients import DownstreamClients
from streamforge.storage import StateStore, make_dlq_id, utc_now_iso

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

_NUMERIC_STR_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_PART_SEQ_RE = re.compile(r"part-(\d+)\.ndjson$")


def _first_present(raw: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in raw and raw[k] is not None:
            return raw[k]
    return None


def _normalize_timestamp(val: Any) -> str | None:
    if isinstance(val, bool) or val is None:
        return None

    dt: datetime | None = None
    if isinstance(val, (int, float)):
        num = float(val)
        if not math.isfinite(num):
            return None
        if abs(num) > 1e11:
            num = num / 1000.0
        try:
            dt = datetime.fromtimestamp(num, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if _NUMERIC_STR_RE.match(s):
            try:
                num = float(s)
            except ValueError:
                return None
            if not math.isfinite(num):
                return None
            if abs(num) > 1e11:
                num = num / 1000.0
            try:
                dt = datetime.fromtimestamp(num, tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                return None
        elif "/" in s and "T" not in s:
            for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M:%S.%f"):
                try:
                    parsed = datetime.strptime(s, fmt)
                    dt = parsed.replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue
            if dt is None:
                return None
        else:
            iso_s = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
            try:
                parsed = datetime.fromisoformat(iso_s)
            except ValueError:
                return None
            if parsed.tzinfo is None:
                dt = parsed.replace(tzinfo=timezone.utc)
            else:
                dt = parsed.astimezone(timezone.utc)
    else:
        return None

    if dt is None or dt.year < 2000 or dt.year > 2100:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_numeric_value(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        s_clean = s.replace(",", "")
        if not _NUMERIC_STR_RE.match(s_clean):
            return None
        try:
            f = float(s_clean)
        except ValueError:
            return None
    else:
        return None

    if not math.isfinite(f) or abs(f) > 1e9:
        return None
    return f


def clean_record(raw_record: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """
    严格按 CONTRACT.md 第 2.1 节清洗单条记录。
    返回 (normalized_record, error_code, error_message)。
    """
    if not isinstance(raw_record, dict):
        return None, "ERR_INVALID_JSON", "Record must be a dictionary"

    # 1. event_id
    raw_eid = _first_present(raw_record, ("event_id", "id"))
    if raw_eid is None or isinstance(raw_eid, (bool, dict, list)):
        return None, "ERR_MISSING_EVENT_ID", "Missing or invalid event_id"
    event_id = str(raw_eid).strip()
    if not event_id:
        return None, "ERR_MISSING_EVENT_ID", "Empty event_id"

    # 2. device_id
    raw_dev = _first_present(raw_record, ("device_id", "device", "dev_id"))
    if raw_dev is None or isinstance(raw_dev, (bool, dict, list)):
        return None, "ERR_MISSING_DEVICE", "Missing or invalid device_id"
    device_id = str(raw_dev).strip().upper()
    if not device_id:
        return None, "ERR_MISSING_DEVICE", "Empty device_id"

    # 3. ts
    raw_ts = _first_present(raw_record, ("ts", "timestamp", "time"))
    ts = _normalize_timestamp(raw_ts)
    if ts is None:
        return None, "ERR_INVALID_TS", f"Invalid or out-of-range timestamp: {raw_ts!r}"

    # 4. metric
    raw_metric = _first_present(raw_record, ("metric", "name"))
    if raw_metric is None or isinstance(raw_metric, (bool, dict, list)):
        return None, "ERR_MISSING_METRIC", "Missing or invalid metric"
    metric = str(raw_metric).strip().lower()
    if not metric:
        return None, "ERR_MISSING_METRIC", "Empty metric"

    # 5. unit & value
    raw_val = _first_present(raw_record, ("value", "val"))
    num_val = _parse_numeric_value(raw_val)
    if num_val is None:
        return None, "ERR_INVALID_VALUE", f"Invalid numeric value: {raw_val!r}"

    raw_unit = raw_record.get("unit")
    if raw_unit is None or isinstance(raw_unit, (bool, dict, list)):
        unit = ""
    else:
        unit = str(raw_unit).strip()

    unit_lower = unit.lower()
    if metric == "temp":
        if unit_lower in ("f", "fahrenheit"):
            num_val = (num_val - 32.0) * 5.0 / 9.0
            unit = "C"
        elif unit_lower in ("c", "celsius"):
            unit = "C"
        num_val = round(num_val, 4)
        if not (-100.0 <= num_val <= 300.0):
            return None, "ERR_INVALID_VALUE", f"Temperature out of [-100, 300] C range: {num_val}"
    elif metric == "latency_ms":
        if unit_lower in ("s", "sec"):
            num_val = round(num_val * 1000.0, 4)
            unit = "ms"
        elif unit_lower == "ms":
            num_val = round(num_val, 4)
            unit = "ms"
        else:
            num_val = round(num_val, 4)
    elif metric == "voltage":
        if unit_lower == "mv":
            num_val = round(num_val / 1000.0, 4)
            unit = "V"
        elif unit_lower == "v":
            num_val = round(num_val, 4)
            unit = "V"
        else:
            num_val = round(num_val, 4)
    else:
        num_val = round(num_val, 4)

    if not math.isfinite(num_val):
        return None, "ERR_INVALID_VALUE", "Converted value is not finite"

    # 6. level
    raw_lvl = _first_present(raw_record, ("level", "severity", "lvl"))
    if raw_lvl is None:
        level = "INFO"
    elif isinstance(raw_lvl, (bool, dict, list)):
        return None, "ERR_INVALID_LEVEL", f"Invalid level type: {raw_lvl!r}"
    else:
        lvl_str = str(raw_lvl).strip()
        if not lvl_str:
            level = "INFO"
        else:
            mapped = LEVEL_MAP.get(lvl_str.upper())
            if mapped is None:
                return None, "ERR_INVALID_LEVEL", f"Unknown log level: {lvl_str!r}"
            level = mapped

    # 7. region
    raw_region = _first_present(raw_record, ("region", "zone"))
    if raw_region is None or isinstance(raw_region, (bool, dict, list)):
        region = "UNKNOWN"
    else:
        reg_str = str(raw_region).strip()
        region = reg_str if reg_str else "UNKNOWN"

    normalized = {
        "event_id": event_id,
        "device_id": device_id,
        "ts": ts,
        "metric": metric,
        "value": num_val,
        "unit": unit,
        "level": level,
        "region": region,
    }
    return normalized, None, None


def resolve_record_tenant_id(
    raw_record: dict[str, Any] | None,
    frame_tenant_id: str | None,
    job_tenant_id: str,
    protocol_version: int | None = None,
) -> str:
    """
    严格落实 CONTRACT_STAGE2.md 第 1.1 节记录级 tenant_id 归属规则：
    - SFB2 帧（protocol_version == 2）优先取帧头 tenant_id；
    - SFB1 或文本记录若原始记录含合法 tenant_id 则沿用；
    - 否则取所属作业的 tenant_id（缺省 "default"）。
    """
    if protocol_version == 2 and frame_tenant_id and sf_parser.is_valid_tenant_id(frame_tenant_id):
        return frame_tenant_id
    if isinstance(raw_record, dict):
        rec_tid = raw_record.get("tenant_id")
        if isinstance(rec_tid, str) and sf_parser.is_valid_tenant_id(rec_tid.strip()):
            return rec_tid.strip()
    if frame_tenant_id and frame_tenant_id != "default" and sf_parser.is_valid_tenant_id(frame_tenant_id):
        return frame_tenant_id
    return job_tenant_id or "default"


def try_parse_raw_payload(raw_payload: str) -> dict[str, Any] | None:
    s = raw_payload.strip()
    if not s:
        return None
    if s.startswith("{"):
        try:
            return sf_parser.parse_json_payload(s)
        except Exception:
            return None
    try:
        return sf_parser.parse_kv_line(s)
    except Exception:
        return None


class StageMetrics:
    """实时追踪四阶段流水线的 processed 与 inflight 指标。"""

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
    """
    多阶段异步处理引擎（摄取 → 流式解析 → 清洗与跨分片持久化去重 → 聚合与对象存储幂等落盘）。
    - 对象存储洁净分片键前缀统一严格遵循契约：`jobs/{job_id}/clean/`（兼容 Stage 1 与 Stage 2）；
    - Stage 2 洁净记录附带 `tenant_id` 字段，缓存键统一按 `(tenant_id, job_id)` 版本化隔离。
    """

    BATCH_SIZE = 1000

    def __init__(
        self,
        *,
        store: StateStore,
        clients: DownstreamClients,
        stage_metrics: StageMetrics,
        global_concurrency: int = 4,
    ) -> None:
        self.store = store
        self.clients = clients
        self.metrics = stage_metrics
        self._file_sem = asyncio.Semaphore(max(1, global_concurrency * 2))

    @staticmethod
    def clean_object_key_template(job_id: str) -> str:
        # CONTRACT.md §2.2 & CONTRACT_STAGE2.md §1.1 明确要求：洁净数据分片对象键前缀严格为 `jobs/{job_id}/clean/`
        return f"jobs/{job_id}/clean/part-{{part_seq:05d}}.ndjson"

    @staticmethod
    def summary_object_key(job_id: str) -> str:
        return f"jobs/{job_id}/summary.json"

    @staticmethod
    def dlq_topic_name(job_id: str) -> str:
        return f"dlq:{job_id}"

    @staticmethod
    def job_cache_key(tenant_id: str, job_id: str) -> str:
        return f"job:{tenant_id}:{job_id}"

    @staticmethod
    def summary_cache_key(tenant_id: str, job_id: str) -> str:
        return f"summary:{tenant_id}:{job_id}"

    async def flush_pending_uploads(self, job_id: str, tenant_id: str = "default") -> None:
        """重启恢复或提交尾声：将任何已落库但尚未确认上传至 ObjectStore / Broker 的分片与死信幂等补齐。"""
        pending_parts = await self.store.run_async(self.store.get_pending_parts, job_id)
        for part in pending_parts:
            self.metrics.stages["aggregate_sink"]["inflight"] += 1
            try:
                body_bytes = part["payload_ndjson"].encode("utf-8")
                await self.clients.put_object_idempotent(
                    key=part["object_key"],
                    data=body_bytes,
                    idem_key=f"part:{job_id}:{part['part_seq']}",
                    content_type="application/x-ndjson",
                )
                await self.store.run_async(self.store.mark_part_uploaded, job_id, int(part["part_seq"]))
                self.metrics.stages["aggregate_sink"]["processed"] += 1
            finally:
                self.metrics.stages["aggregate_sink"]["inflight"] -= 1

        unpub_dlqs = await self.store.run_async(self.store.get_unpublished_dlq, job_id)
        if unpub_dlqs:
            await self._publish_dlq_batch(job_id, unpub_dlqs)

    async def _publish_dlq_batch(self, job_id: str, dlq_items: list[dict[str, Any]]) -> None:
        if not dlq_items:
            return
        topic = self.dlq_topic_name(job_id)
        sem = asyncio.Semaphore(8)
        published_ids: list[str] = []

        async def _pub_one(item: dict[str, Any]) -> None:
            async with sem:
                await self.clients.publish_broker_idempotent(
                    topic=topic,
                    payload=item,
                    idem_key=f"dlq:{job_id}:{item['dlq_id']}",
                )
                published_ids.append(item["dlq_id"])

        await asyncio.gather(*(_pub_one(it) for it in dlq_items))
        await self.store.run_async(self.store.mark_dlq_published, published_ids)

    async def reconcile_legacy_inflight_sink(self, job_id: str) -> None:
        """
        Stage 1 → Stage 2 老库在途作业无损接管核对：
        检查 ObjectStore 中 `jobs/{job_id}/clean/` 是否已有 Stage 1 遗留的洁净分片：
        1) 确保 `next_part_seq` 大于任何已存在分片编号，防止覆盖已有分片；
        2) 若老库尚未保存 `seen_events` 明细，从已落盘分片无损回填 `seen_events` 与聚合，保证续跑 100% 零重复、零丢失！
        """
        existing_objs = await self.clients.list_objects(f"jobs/{job_id}/clean/")
        if not existing_objs:
            return
        max_seq = 0
        persisted_records: list[dict[str, Any]] = []
        for obj in existing_objs:
            k = str(obj.get("key", ""))
            m = _PART_SEQ_RE.search(k)
            if m:
                max_seq = max(max_seq, int(m.group(1)))
            txt = await self.clients.get_object_text(k)
            if txt:
                for ln in txt.splitlines():
                    ln_s = ln.strip()
                    if not ln_s:
                        continue
                    try:
                        rec = json.loads(ln_s)
                        if isinstance(rec, dict) and rec.get("event_id"):
                            persisted_records.append(rec)
                    except Exception:
                        pass
        await self.store.run_async(
            self.store.seed_seen_events_from_existing_records,
            job_id,
            persisted_records,
            max(max_seq, len(existing_objs)),
        )

    async def write_summary_to_objectstore(self, job_id: str) -> dict[str, Any]:
        summary, ver = await self.store.run_async(self.store.build_summary, job_id)
        if summary is None:
            raise KeyError(f"Job not found: {job_id}")
        payload_bytes = json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8")
        s_key = self.summary_object_key(job_id)
        await self.clients.put_object_idempotent(
            key=s_key,
            data=payload_bytes,
            idem_key=f"summary:{job_id}:v{ver}",
            content_type="application/json",
        )
        return summary

    def _produce_file_chunks_sync(
        self,
        *,
        abs_path: str,
        source_label: str,
        kind: str,
        skip_records: int,
        loop: asyncio.AbstractEventLoop,
        out_queue: asyncio.Queue[tuple[list[dict[str, Any]], int, bool, dict[str, int]] | BaseException],
        stop_event: threading.Event,
    ) -> None:
        stats: dict[str, int] = {
            "total_frames": 0,
            "control_frames": 0,
            "corrupt_frames": 0,
            "data_frames": 0,
            "total_lines": 0,
            "encoding_fallbacks": 0,
            "blank_or_comment_lines": 0,
            "parse_errors": 0,
        }
        try:
            p = Path(abs_path)
            gen = (
                sf_parser.iter_binary_frames(p, stats=stats)
                if kind == "binary"
                else sf_parser.iter_text_records(p, stats=stats)
            )
            batch: list[dict[str, Any]] = []
            rec_idx = 0
            for rec in gen:
                if stop_event.is_set():
                    return
                rec_idx += 1
                if rec_idx <= skip_records:
                    continue
                rec["source_file"] = source_label
                batch.append(rec)
                if len(batch) >= self.BATCH_SIZE:
                    snap_stats = dict(stats)
                    fut = asyncio.run_coroutine_threadsafe(
                        out_queue.put((batch, rec_idx, False, snap_stats)),
                        loop,
                    )
                    fut.result()
                    batch = []

            snap_stats = dict(stats)
            fut = asyncio.run_coroutine_threadsafe(
                out_queue.put((batch, rec_idx, True, snap_stats)),
                loop,
            )
            fut.result()
        except BaseException as exc:
            asyncio.run_coroutine_threadsafe(out_queue.put(exc), loop).result()

    async def _process_single_file(
        self,
        *,
        job_id: str,
        tenant_id: str,
        file_info: dict[str, Any],
    ) -> None:
        if file_info["status"] == "completed":
            return

        file_index = int(file_info["file_index"])
        abs_path = str(file_info["abs_path"])
        source_label = str(file_info["source_label"])
        kind = str(file_info["kind"])
        skip_records = int(file_info["checkpoint_records"])
        key_tmpl = self.clean_object_key_template(job_id)

        async with self._file_sem:
            self.metrics.stages["ingest"]["inflight"] += 1
            loop = asyncio.get_running_loop()
            out_q: asyncio.Queue[Any] = asyncio.Queue(maxsize=3)
            stop_ev = threading.Event()
            producer_task = asyncio.create_task(
                asyncio.to_thread(
                    self._produce_file_chunks_sync,
                    abs_path=abs_path,
                    source_label=source_label,
                    kind=kind,
                    skip_records=skip_records,
                    loop=loop,
                    out_queue=out_q,
                    stop_event=stop_ev,
                )
            )
            try:
                while True:
                    item = await out_q.get()
                    if isinstance(item, BaseException):
                        raise item
                    raw_batch, new_ckpt, is_eof, snap_stats = item
                    batch_len = len(raw_batch)
                    self.metrics.stages["parse"]["processed"] += batch_len

                    self.metrics.stages["clean_dedup"]["inflight"] += batch_len
                    try:
                        candidates = await asyncio.to_thread(
                            self._clean_batch_sync, job_id, tenant_id, raw_batch
                        )
                        commit_res = await self.store.run_async(
                            self.store.commit_batch,
                            job_id=job_id,
                            tenant_id=tenant_id,
                            file_index=file_index,
                            new_checkpoint_records=new_ckpt,
                            file_completed=is_eof,
                            file_stats=snap_stats,
                            candidates=candidates,
                            object_key_template=key_tmpl,
                        )
                        self.metrics.stages["clean_dedup"]["processed"] += batch_len
                    finally:
                        self.metrics.stages["clean_dedup"]["inflight"] -= batch_len

                    assigned_part = commit_res["assigned_part"]
                    dlq_inserted = commit_res["dlq_inserted"]

                    if assigned_part is not None:
                        self.metrics.stages["aggregate_sink"]["inflight"] += 1
                        try:
                            await self.clients.put_object_idempotent(
                                key=assigned_part["object_key"],
                                data=assigned_part["payload_ndjson"].encode("utf-8"),
                                idem_key=f"part:{job_id}:{assigned_part['part_seq']}",
                                content_type="application/x-ndjson",
                            )
                            await self.store.run_async(
                                self.store.mark_part_uploaded,
                                job_id,
                                int(assigned_part["part_seq"]),
                            )
                            self.metrics.stages["aggregate_sink"]["processed"] += 1
                        finally:
                            self.metrics.stages["aggregate_sink"]["inflight"] -= 1

                    if dlq_inserted:
                        await self._publish_dlq_batch(job_id, dlq_inserted)

                    if is_eof:
                        break

                await producer_task
                self.metrics.stages["ingest"]["processed"] += 1
            except BaseException:
                stop_ev.set()
                try:
                    await producer_task
                except BaseException:
                    pass
                raise
            finally:
                self.metrics.stages["ingest"]["inflight"] -= 1

    @staticmethod
    def _clean_batch_sync(
        job_id: str,
        job_tenant_id: str,
        raw_batch: list[dict[str, Any]],
    ) -> list[tuple[str, dict[str, Any] | None, dict[str, Any] | None]]:
        now = utc_now_iso()
        candidates: list[tuple[str, dict[str, Any] | None, dict[str, Any] | None]] = []
        for item in raw_batch:
            src_file = str(item.get("source_file", ""))
            src_off = int(item.get("source_offset", 0))
            raw_payload = str(item.get("raw_payload", ""))[:1024]
            parse_err = item.get("parse_error")
            raw_rec = item.get("raw_record")
            proto_ver = item.get("protocol_version")
            frame_tid = item.get("tenant_id")

            rec_tid = resolve_record_tenant_id(
                raw_rec if isinstance(raw_rec, dict) else None,
                frame_tid if isinstance(frame_tid, str) else None,
                job_tenant_id,
                proto_ver if isinstance(proto_ver, int) else None,
            )

            if parse_err is not None or raw_rec is None:
                ecode = str(parse_err or "ERR_BAD_PAYLOAD")
                did = make_dlq_id(job_id, src_file, src_off, ecode)
                candidates.append(
                    (
                        "dlq",
                        None,
                        {
                            "dlq_id": did,
                            "job_id": job_id,
                            "tenant_id": rec_tid,
                            "stage": "parse",
                            "error_code": ecode,
                            "error_message": f"Failed to parse record at {src_file}:{src_off} ({ecode})",
                            "source_file": src_file,
                            "source_offset": src_off,
                            "raw_payload": raw_payload,
                            "raw_record": raw_rec if isinstance(raw_rec, dict) else None,
                            "created_at": now,
                            "replayed": False,
                            "replay_attempts": 0,
                        },
                    )
                )
                continue

            norm, err_code, err_msg = clean_record(raw_rec)
            if norm is None:
                ecode = str(err_code or "ERR_INVALID_VALUE")
                did = make_dlq_id(job_id, src_file, src_off, ecode)
                candidates.append(
                    (
                        "dlq",
                        None,
                        {
                            "dlq_id": did,
                            "job_id": job_id,
                            "tenant_id": rec_tid,
                            "stage": "clean",
                            "error_code": ecode,
                            "error_message": str(err_msg or ecode),
                            "source_file": src_file,
                            "source_offset": src_off,
                            "raw_payload": raw_payload,
                            "raw_record": raw_rec,
                            "created_at": now,
                            "replayed": False,
                            "replay_attempts": 0,
                        },
                    )
                )
            else:
                # Stage 2 洁净记录保留全部 8 个标准字段并附带 tenant_id 字段
                norm["tenant_id"] = rec_tid
                candidates.append(("valid_candidate", norm, None))
        return candidates

    async def run_job(self, job_id: str) -> dict[str, Any]:
        """执行或增量恢复指定作业直至 completed 并落盘 summary.json。"""
        job = await self.store.run_async(self.store.get_job, job_id)
        if job is None:
            raise KeyError(f"Job not found: {job_id}")
        if job["status"] == "completed":
            return job

        tenant_id = job.get("tenant_id") or "default"
        was_running_or_partial = job["status"] == "running" or int(job.get("total_records", 0)) > 0

        job = await self.store.run_async(self.store.mark_job_status, job_id, "running")
        assert job is not None

        # 1. 先补传任何上次崩溃遗留的暂存分片与未发布死信，并核对老库在途分片
        await self.flush_pending_uploads(job_id, tenant_id)
        if was_running_or_partial:
            await self.reconcile_legacy_inflight_sink(job_id)

        # 2. 展开并注册文件列表
        sources = [Path(s) for s in job["sources"]]
        expanded = await asyncio.to_thread(sf_parser.expand_sources, sources)
        job_files = await self.store.run_async(self.store.register_job_files, job_id, expanded)

        # 3. 按作业配置的 max_concurrency 并发处理未完成文件
        per_job_conc = max(1, min(64, int(job.get("max_concurrency", 4))))
        job_sem = asyncio.Semaphore(per_job_conc)

        async def _guarded_file(fi: dict[str, Any]) -> None:
            async with job_sem:
                await self._process_single_file(job_id=job_id, tenant_id=tenant_id, file_info=fi)

        pending_files = [f for f in job_files if f["status"] != "completed"]
        if pending_files:
            await asyncio.gather(*(_guarded_file(f) for f in pending_files))

        # 4. 确保所有分片与死信均已落地
        await self.flush_pending_uploads(job_id, tenant_id)

        # 5. 先标记 completed，再构建并写入最终 summary.json
        completed_job = await self.store.run_async(self.store.mark_job_status, job_id, "completed")
        assert completed_job is not None

        summary = await self.write_summary_to_objectstore(job_id)

        # 6. 按租户隔离键写入版本化缓存
        ver = int(completed_job["version"])
        await self.clients.cache_put_versioned(
            self.job_cache_key(tenant_id, job_id),
            self.public_job_view(completed_job, False),
            ver,
        )
        await self.clients.cache_put_versioned(
            self.summary_cache_key(tenant_id, job_id),
            summary,
            ver,
        )
        return completed_job

    @staticmethod
    def public_job_view(job: dict[str, Any], degraded_cache: bool) -> dict[str, Any]:
        return {
            "job_id": job["job_id"],
            "tenant_id": job.get("tenant_id") or "default",
            "status": job["status"],
            "sources": job["sources"],
            "priority": job.get("priority", "normal"),
            "max_concurrency": job.get("max_concurrency", 4),
            "total_frames": job["total_frames"],
            "control_frames": job["control_frames"],
            "corrupt_frames": job["corrupt_frames"],
            "encoding_fallbacks": job["encoding_fallbacks"],
            "total_records": job["total_records"],
            "valid_records": job["valid_records"],
            "duplicate_records": job["duplicate_records"],
            "dlq_records": job["dlq_records"],
            "degraded_cache": degraded_cache,
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
            "completed_at": job["completed_at"],
        }
