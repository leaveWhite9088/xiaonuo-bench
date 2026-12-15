# -*- coding: utf-8 -*-
"""自测夹具：拉起真实服务进程（独立临时库 / 指定库），提供黑盒 HTTP 客户端。"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def request(base: str, method: str, path: str, body=None, headers=None, timeout: float = 20.0) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, (json.loads(raw) if raw.strip().startswith("{") else {"raw": raw})


class Sandbox:
    """一个真实的服务进程。db_path 缺省时使用临时目录（随进程销毁）。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gs_selftest_") if db_path is None else None
        self.db_path = Path(db_path) if db_path is not None else Path(self._tmp.name) / "sandbox.db"
        self.proc: subprocess.Popen | None = None
        self.base: str | None = None
        self._log = None

    def start(self) -> "Sandbox":
        port = free_port()
        self.base = f"htt<REDACTED_PATH>"
        self._log = tempfile.NamedTemporaryFile("w+", prefix="gs_server_", suffix=".log", delete=False)
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "app.py"), "--host", "127.0.0.1", "--port", str(port), "--db", str(self.db_path)],
            cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=self._log,
        )
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                status, body = request(self.base, "GET", "/health", timeout=2)
                if status == 200 and body.get("status") == "ok":
                    return self
            except Exception:
                time.sleep(0.1)
        raise AssertionError(f"服务未能在 20s 内就绪:\n{self.log_tail()}")

    def log_tail(self) -> str:
        if self._log is None:
            return ""
        self._log.flush()
        self._log.seek(0)
        return self._log.read()[-4000:]

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.kill()
            self.proc = None
        if self._log is not None:
            self._log.close()
            self._log = None

    def __enter__(self) -> "Sandbox":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # -------------------- 便捷客户端 --------------------
    @staticmethod
    def _headers(actor: str | None, fault_after: int | None, fault_stage: str | None, extra: dict | None) -> dict:
        headers = dict(extra or {})
        if actor is not None:
            headers["X-Actor-Id"] = actor
        if fault_after is not None:
            headers["X-Fault-After-Writes"] = str(fault_after)
        if fault_stage is not None:
            headers["X-Fault-Inject"] = fault_stage
        return headers

    def get(self, path: str, actor: str | None = None, **headers) -> tuple[int, dict]:
        assert self.base is not None
        return request(self.base, "GET", path, headers=self._headers(actor, None, None, headers))

    def post(self, path: str, body=None, actor: str | None = None, fault_after: int | None = None,
             fault_stage: str | None = None, **headers) -> tuple[int, dict]:
        assert self.base is not None
        return request(self.base, "POST", path, body, self._headers(actor, fault_after, fault_stage, headers))

    def reset(self) -> None:
        status, body = self.post("/admin/reset")
        assert status == 200 and body.get("reset") is True, f"/admin/reset 失败: {status} {body}"


class ServerTestCase(unittest.TestCase):
    """每个测试类共用一个服务进程；每个用例前清库，self.c 即客户端。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.sb = Sandbox()
        cls.sb.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.sb.stop()

    def setUp(self) -> None:
        self.c = self.sb
        self.c.reset()

    def expect(self, wanted: int, status: int, body: dict, note: str = "") -> dict:
        self.assertEqual(
            status, wanted, f"{note} 期望 {wanted} 实得 {status}: {json.dumps(body, ensure_ascii=False)[:600]}"
        )
        return body


def balance(c: Sandbox, entity_id: str, currency: str = "EUR", actor: str | None = "HQ", as_of: str | None = None) -> dict:
    path = f"/api/v1/accounts/{entity_id}/balance?currency={currency}" + (f"&as_of={as_of}" if as_of else "")
    status, body = c.get(path, actor=actor)
    assert status == 200, f"balance {entity_id} 失败: {status} {body}"
    return body


def explain(c: Sandbox, order_id: str, actor: str | None = "HQ", as_of: str | None = None) -> dict:
    path = f"/api/v1/orders/{order_id}/explain" + (f"?as_of={as_of}" if as_of else "")
    status, body = c.get(path, actor=actor)
    assert status == 200, f"explain {order_id} 失败: {status} {body}"
    return body
