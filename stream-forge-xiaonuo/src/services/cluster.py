# -*- coding: utf-8 -*-
"""官方多进程中间件集群生命周期与受控故障注入管理器（src/services/cluster.py）。

职责：
1. 以独立子进程拉起 Broker / Cache / ObjectStore 三大只读官方组件；
2. 分配空闲本地端口、等待健康就绪；
3. 为测评脚本提供带管理密钥（X-Admin-Token）的故障注入、统计查询与重置接口；
4. 退出时彻底清理全部子进程树与临时对象目录，严禁在 Windows 上残留僵尸进程或占用端口。
"""
from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent


def find_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return int(s.getsockname()[1])


def kill_process_tree(proc: subprocess.Popen | None, timeout: float = 3.0) -> None:
    """在 Windows / POSIX 下安全彻底终止子进程树，确保无僵尸进程与端口残留。"""
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
        return
    except Exception:
        pass
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=3.0)
    except Exception:
        pass


def http_json(
    method: str,
    url: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any]]:
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except Exception:
            parsed = {"raw": raw}
        return e.code, parsed


class ServiceCluster:
    """管理官方 Broker / Cache / ObjectStore 三进程集群的上下文管理器。"""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        broker_capacity: int = 5000,
        host: str = "127.0.0.1",
    ) -> None:
        self.host = host
        self.broker_capacity = broker_capacity
        self.admin_token = secrets.token_hex(16)
        self._owns_dir = data_dir is None
        self.data_dir = Path(data_dir).resolve() if data_dir else Path(tempfile.mkdtemp(prefix="sf_cluster_"))
        self.os_dir = self.data_dir / "objectstore_data"
        self.os_dir.mkdir(parents=True, exist_ok=True)

        self.broker_port = find_free_port(host)
        self.cache_port = find_free_port(host)
        self.objectstore_port = find_free_port(host)

        self.broker_url = f"http://{host}:{self.broker_port}"
        self.cache_url = f"http://{host}:{self.cache_port}"
        self.objectstore_url = f"http://{host}:{self.objectstore_port}"

        self.procs: dict[str, subprocess.Popen] = {}
        self._stderr_files: dict[str, Any] = {}
        self._stderr_paths: dict[str, Path] = {}
        self._closed = False
        atexit.register(self.stop)

    def _spawn(self, name: str, cmd: list[str]) -> subprocess.Popen:
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
        err_path = self.data_dir / f"{name}.stderr.log"
        err_fh = err_path.open("wb")
        self._stderr_paths[name] = err_path
        self._stderr_files[name] = err_fh
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=err_fh,
            creationflags=creationflags,
        )
        self.procs[name] = proc
        return proc

    def _read_stderr(self, name: str) -> str:
        fh = self._stderr_files.get(name)
        if fh is not None:
            try:
                fh.flush()
            except Exception:
                pass
        p = self._stderr_paths.get(name)
        if p and p.is_file():
            return p.read_text(encoding="utf-8", errors="replace")
        return ""

    def _wait_ready(self, name: str, url: str, timeout: float = 12.0) -> None:
        deadline = time.monotonic() + timeout
        proc = self.procs[name]
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err = self._read_stderr(name)
                raise RuntimeError(f"官方组件 {name} 启动失败 (exit={proc.returncode}): {err[-800:]}")
            try:
                code, _ = http_json("GET", f"{url}/health", timeout=1.0)
                if code == 200:
                    return
            except Exception:
                pass
            time.sleep(0.08)
        raise TimeoutError(f"等待官方组件 {name} ({url}) 就绪超时")

    def start(self) -> "ServiceCluster":
        self._spawn(
            "broker",
            [
                sys.executable,
                str(HERE / "broker_service.py"),
                "--host",
                self.host,
                "--port",
                str(self.broker_port),
                "--admin-token",
                self.admin_token,
                "--default-capacity",
                str(self.broker_capacity),
            ],
        )
        self._spawn(
            "cache",
            [
                sys.executable,
                str(HERE / "cache_service.py"),
                "--host",
                self.host,
                "--port",
                str(self.cache_port),
                "--admin-token",
                self.admin_token,
            ],
        )
        self._spawn(
            "objectstore",
            [
                sys.executable,
                str(HERE / "objectstore_service.py"),
                "--host",
                self.host,
                "--port",
                str(self.objectstore_port),
                "--data-dir",
                str(self.os_dir),
                "--admin-token",
                self.admin_token,
            ],
        )
        try:
            self._wait_ready("broker", self.broker_url)
            self._wait_ready("cache", self.cache_url)
            self._wait_ready("objectstore", self.objectstore_url)
        except Exception:
            self.stop()
            raise
        return self

    def _url_for(self, service: str) -> str:
        mapping = {
            "broker": self.broker_url,
            "cache": self.cache_url,
            "objectstore": self.objectstore_url,
        }
        if service not in mapping:
            raise ValueError(f"未知服务: {service}")
        return mapping[service]

    def set_fault(self, service: str, **kwargs: Any) -> dict[str, Any]:
        code, data = http_json(
            "POST",
            f"{self._url_for(service)}/_admin/fault",
            body=kwargs,
            headers={"X-Admin-Token": self.admin_token},
            timeout=5.0,
        )
        if code != 200:
            raise RuntimeError(f"设置 {service} 故障失败: {code} {data}")
        return data

    def clear_faults(self) -> None:
        for svc in ("broker", "cache", "objectstore"):
            try:
                kwargs: dict[str, Any] = {
                    "mode": "none",
                    "delay_ms": 0,
                    "fail_rate": 0.0,
                    "fail_next": 0,
                    "fail_every_n": 0,
                }
                if svc == "broker":
                    kwargs["topic_filter"] = None
                elif svc == "objectstore":
                    kwargs["write_only"] = False
                    kwargs["get_delay_ms"] = 0
                    kwargs["stream_chunk_delay_ms"] = 0
                    kwargs["slow_key_prefix"] = None
                self.set_fault(svc, **kwargs)
            except Exception:
                pass

    def reset_all(self) -> None:
        for svc in ("broker", "cache", "objectstore"):
            http_json(
                "POST",
                f"{self._url_for(svc)}/_admin/reset",
                body={},
                headers={"X-Admin-Token": self.admin_token},
                timeout=5.0,
            )

    def get_stats(self, service: str) -> dict[str, Any]:
        code, data = http_json("GET", f"{self._url_for(service)}/stats", timeout=3.0)
        if code != 200:
            raise RuntimeError(f"获取 {service} 统计失败: {code} {data}")
        return data

    def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        for name, url in (("broker", self.broker_url), ("cache", self.cache_url), ("objectstore", self.objectstore_url)):
            try:
                http_json(
                    "POST",
                    f"{url}/_admin/shutdown",
                    body={},
                    headers={"X-Admin-Token": self.admin_token},
                    timeout=1.5,
                )
            except Exception:
                pass
        for name, proc in list(self.procs.items()):
            kill_process_tree(proc, timeout=2.0)
            fh = self._stderr_files.pop(name, None)
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass
        self.procs.clear()
        if self._owns_dir and self.data_dir.exists():
            shutil.rmtree(self.data_dir, ignore_errors=True)

    def __enter__(self) -> "ServiceCluster":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()
