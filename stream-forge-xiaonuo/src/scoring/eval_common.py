# -*- coding: utf-8 -*-
"""四模块自动化评分器公共辅助工具（子进程启动、Win32 峰值 RSS 采样、HTTP 客户端、对象存储核验）。"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.services.cluster import find_free_port, http_json, kill_process_tree  # noqa: E402


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def get_current_peak_rss_mb() -> float:
    if os.name == "nt":
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        k32.GetCurrentProcess.restype = wt.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wt.DWORD]
        psapi.GetProcessMemoryInfo.restype = wt.BOOL
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return round(pmc.PeakWorkingSetSize / (1024 * 1024), 2)
    return 0.0


def get_process_rss_pair_mb(pid: int) -> tuple[float, float] | None:
    """查询指定 PID 的 (WorkingSetSize_MB, PeakWorkingSetSize_MB)。"""
    if os.name != "nt":
        return None
    try:
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wt.DWORD]
        psapi.GetProcessMemoryInfo.restype = wt.BOOL
        # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = k32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            pmc = _PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(pmc)
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                return (
                    round(pmc.WorkingSetSize / (1024 * 1024), 2),
                    round(pmc.PeakWorkingSetSize / (1024 * 1024), 2),
                )
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None
    return None


def run_with_ttfb_probe(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 35.0,
) -> dict[str, Any]:
    """运行流式输出子进程并精确测量首行到达时间（TTFB）与总耗时之差，用于甄别真流式 vs 全量缓冲伪流式。"""
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        if proc.stderr is None:
            return
        while True:
            chunk = proc.stderr.read(4096)
            if not chunk:
                break
            stderr_chunks.append(chunk)

    t_err = threading.Thread(target=_drain_stderr, daemon=True)
    t_err.start()

    first_line: str | None = None
    first_line_sec: float | None = None
    last_line: str | None = None
    total_lines = 0
    timed_out = False

    def _kill_on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        kill_process_tree(proc)

    timer = threading.Timer(timeout, _kill_on_timeout)
    timer.start()
    try:
        assert proc.stdout is not None
        while True:
            raw_line = proc.stdout.readline()
            if not raw_line:
                break
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            total_lines += 1
            if first_line is None:
                first_line = text
                first_line_sec = round(time.perf_counter() - t0, 3)
            last_line = text
        proc.wait(timeout=max(1.0, timeout))
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_process_tree(proc)
    finally:
        timer.cancel()
        t_err.join(timeout=2.0)

    elapsed = round(time.perf_counter() - t0, 3)
    lead_sec = round(max(0.0, elapsed - first_line_sec), 3) if first_line_sec is not None else 0.0
    return {
        "returncode": proc.returncode,
        "first_line": first_line,
        "first_line_sec": first_line_sec,
        "last_line": last_line,
        "total_lines": total_lines,
        "elapsed_sec": elapsed,
        "lead_sec": lead_sec,
        "timed_out": timed_out,
        "stderr": b"".join(stderr_chunks).decode("utf-8", errors="replace"),
    }


def run_with_peak_rss(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """运行子进程并通过 OS 内核探针采集整个生命周期的 PeakWorkingSetSize（MB）与墙钟耗时。"""
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    handle = None
    if os.name == "nt":
        try:
            k32 = ctypes.windll.kernel32
            k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
            k32.OpenProcess.restype = wt.HANDLE
            # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = k32.OpenProcess(0x1000, False, proc.pid)
        except Exception:
            handle = None

    timed_out = False
    try:
        out_b, err_b = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_process_tree(proc)
        out_b, err_b = b"", b"TIMEOUT"

    elapsed = round(time.perf_counter() - t0, 3)
    peak_rss_mb: float | None = None
    if os.name == "nt" and handle:
        try:
            psapi = ctypes.windll.psapi
            k32 = ctypes.windll.kernel32
            psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wt.DWORD]
            psapi.GetProcessMemoryInfo.restype = wt.BOOL
            k32.CloseHandle.argtypes = [wt.HANDLE]
            k32.CloseHandle.restype = wt.BOOL
            pmc = _PROCESS_MEMORY_COUNTERS()
            pmc.cb = ctypes.sizeof(pmc)
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                peak_rss_mb = round(pmc.PeakWorkingSetSize / (1024 * 1024), 2)
            k32.CloseHandle(handle)
        except Exception:
            pass

    return {
        "returncode": proc.returncode,
        "stdout": out_b.decode("utf-8", errors="replace"),
        "stderr": err_b.decode("utf-8", errors="replace"),
        "elapsed_sec": elapsed,
        "peak_rss_mb": peak_rss_mb,
        "timed_out": timed_out,
    }


def http_raw(
    method: str,
    url: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=dict(headers or {}), method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as e:
        hdrs = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
        return e.code, hdrs, e.read()


class HubProcess:
    """管理选手 streamforge.server 独立进程（支持优雅关闭与真实 SIGKILL / TerminateProcess）。"""

    def __init__(
        self,
        workspace_dir: Path,
        *,
        state_dir: Path,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
        bucket: str = "streamforge",
        max_concurrency: int = 4,
        queue_capacity: int = 16,
        port: int | None = None,
    ) -> None:
        self.workspace_dir = Path(workspace_dir).resolve()
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.broker_url = broker_url
        self.cache_url = cache_url
        self.objectstore_url = objectstore_url
        self.bucket = bucket
        self.max_concurrency = max_concurrency
        self.queue_capacity = queue_capacity
        self.port = port or find_free_port("127.0.0.1")
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None
        self._stderr_path = self.state_dir / f"hub_{self.port}.stderr.log"
        self._stderr_file = None

    def start(self, timeout: float = 12.0) -> "HubProcess":
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.workspace_dir) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
        self._stderr_file = self._stderr_path.open("wb")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "streamforge.server",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--state-dir",
                str(self.state_dir),
                "--broker-url",
                self.broker_url,
                "--cache-url",
                self.cache_url,
                "--objectstore-url",
                self.objectstore_url,
                "--bucket",
                self.bucket,
                "--max-concurrency",
                str(self.max_concurrency),
                "--queue-capacity",
                str(self.queue_capacity),
            ],
            cwd=str(self.workspace_dir),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=self._stderr_file,
            creationflags=creationflags,
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                err = self.read_stderr()
                raise RuntimeError(f"选手 Hub 启动失败 (exit={self.proc.returncode}): {err[-600:]}")
            try:
                code, _ = http_json("GET", f"{self.url}/health", timeout=1.0)
                if code == 200:
                    return self
            except Exception:
                pass
            time.sleep(0.08)
        err = self.read_stderr()
        self.stop()
        raise TimeoutError(f"等待选手 Hub /health 超时: {err[-400:]}")

    def get_rss_pair_mb(self) -> tuple[float, float] | None:
        if self.proc is None or self.proc.poll() is not None:
            return None
        return get_process_rss_pair_mb(self.proc.pid)

    def read_stderr(self) -> str:
        if self._stderr_file:
            try:
                self._stderr_file.flush()
            except Exception:
                pass
        if self._stderr_path.is_file():
            return self._stderr_path.read_text(encoding="utf-8", errors="replace")
        return ""

    def hard_kill(self) -> None:
        """真实 SIGKILL / Win32 TerminateProcess 强杀（不给进程任何优雅退出机会）。"""
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(timeout=5.0)
            except Exception:
                kill_process_tree(self.proc)
        if self._stderr_file:
            try:
                self._stderr_file.close()
            except Exception:
                pass
            self._stderr_file = None

    def stop(self) -> None:
        if self.proc is not None:
            kill_process_tree(self.proc, timeout=2.0)
            self.proc = None
        if self._stderr_file:
            try:
                self._stderr_file.close()
            except Exception:
                pass
            self._stderr_file = None

    def __enter__(self) -> "HubProcess":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def wait_job_terminal(
    hub_url: str,
    job_id: str,
    timeout: float = 45.0,
    *,
    fail_on_404_after: float = 2.5,
    headers: dict[str, str] | None = None,
    poll_interval: float = 0.05,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    first_404: float | None = None
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            code, data = http_json("GET", f"{hub_url}/api/v1/jobs/{job_id}", headers=headers, timeout=3.0)
            if code == 200:
                first_404 = None
                last = data
                if data.get("status") in ("completed", "failed"):
                    return data
            elif code == 404:
                if first_404 is None:
                    first_404 = time.monotonic()
                elif time.monotonic() - first_404 >= fail_on_404_after:
                    return {"job_id": job_id, "status": "not_found_404"}
        except Exception:
            pass
        time.sleep(poll_interval)
    raise TimeoutError(f"等待作业 {job_id} 结束超时，最后状态={last}")


def collect_objectstore_clean_records(objectstore_url: str, bucket: str, job_id: str) -> dict[str, Any]:
    """从官方 ObjectStore 收集指定作业的全部 clean NDJSON 产出并统计唯一数、重复数与聚合值。"""
    prefix = f"jobs/{job_id}/clean/"
    offset = 0
    all_objs: list[dict[str, Any]] = []
    while True:
        q = urllib.parse.urlencode({"prefix": prefix, "limit": 500, "offset": offset})
        code, data = http_json("GET", f"{objectstore_url}/buckets/{bucket}/objects?{q}", timeout=8.0)
        if code != 200:
            break
        batch = data.get("objects") or []
        all_objs.extend(batch)
        if len(all_objs) >= int(data.get("total", 0)) or not batch:
            break
        offset += len(batch)

    total_lines = 0
    seen: dict[str, dict[str, Any]] = {}
    duplicates = 0
    malformed = 0
    for obj in all_objs:
        key = obj["key"]
        code, _, raw = http_raw("GET", f"{objectstore_url}/buckets/{bucket}/objects/{key}", timeout=15.0)
        if code != 200:
            continue
        for line in raw.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            total_lines += 1
            try:
                rec = json.loads(line)
            except Exception:
                malformed += 1
                continue
            eid = rec.get("event_id")
            if not isinstance(eid, str) or not eid:
                malformed += 1
                continue
            if eid in seen:
                duplicates += 1
            else:
                seen[eid] = rec

    aggs: dict[str, dict[str, Any]] = {}
    for rec in seen.values():
        key = f"{rec.get('device_id')}::{rec.get('metric')}"
        v = float(rec.get("value", 0.0))
        cur = aggs.get(key)
        if cur is None:
            aggs[key] = {"count": 1, "min": v, "max": v, "sum": v}
        else:
            cur["count"] += 1
            cur["min"] = min(cur["min"], v)
            cur["max"] = max(cur["max"], v)
            cur["sum"] += v
    for cur in aggs.values():
        cur["sum"] = round(cur["sum"], 4)
        cur["avg"] = round(cur["sum"] / cur["count"], 4)

    return {
        "object_count": len(all_objs),
        "total_lines": total_lines,
        "unique_records": seen,
        "unique_count": len(seen),
        "duplicates_in_sink": duplicates,
        "malformed_lines": malformed,
        "aggregates": aggs,
    }


def verify_objectstore_clean_counts_fast(
    objectstore_url: str,
    bucket: str,
    job_id: str,
    sample_expected_ids: list[str] | None = None,
) -> dict[str, Any]:
    """轻量级流式校验大规模作业 ObjectStore 产出（校验总行数、唯一性哈希与抽样存在性，避免评测器自身占用大内存）。"""
    prefix = f"jobs/{job_id}/clean/"
    offset = 0
    all_objs: list[dict[str, Any]] = []
    while True:
        q = urllib.parse.urlencode({"prefix": prefix, "limit": 500, "offset": offset})
        code, data = http_json("GET", f"{objectstore_url}/buckets/{bucket}/objects?{q}", timeout=10.0)
        if code != 200:
            break
        batch = data.get("objects") or []
        all_objs.extend(batch)
        if len(all_objs) >= int(data.get("total", 0)) or not batch:
            break
        offset += len(batch)

    wanted = set(sample_expected_ids or [])
    matched_samples: set[str] = set()
    seen_hashes: set[int] = set()
    total_lines = 0
    duplicates = 0
    malformed = 0

    for obj in all_objs:
        key = obj["key"]
        code, _, raw = http_raw("GET", f"{objectstore_url}/buckets/{bucket}/objects/{key}", timeout=20.0)
        if code != 200:
            continue
        for line in raw.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            total_lines += 1
            try:
                rec = json.loads(line)
            except Exception:
                malformed += 1
                continue
            eid = rec.get("event_id")
            if not isinstance(eid, str) or not eid:
                malformed += 1
                continue
            if eid in wanted:
                matched_samples.add(eid)
            h = hash(eid)
            if h in seen_hashes:
                duplicates += 1
            else:
                seen_hashes.add(h)

    return {
        "object_count": len(all_objs),
        "total_lines": total_lines,
        "unique_count": len(seen_hashes),
        "duplicates_in_sink": duplicates,
        "malformed_lines": malformed,
        "sample_hits": len(matched_samples),
        "sample_total": len(wanted),
    }
