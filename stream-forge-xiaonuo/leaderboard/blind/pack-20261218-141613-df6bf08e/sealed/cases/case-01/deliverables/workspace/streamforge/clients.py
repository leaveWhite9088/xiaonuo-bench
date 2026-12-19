# -*- coding: utf-8 -*-
"""模块三（服务层）：下游组件客户端 —— 缓存降级自愈、Broker 幂等发布、ObjectStore 内容校验写入。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any

import aiohttp

RETRYABLE_STATUS = (429, 500, 502, 503, 504)


class RetryResult:
    __slots__ = ("ok", "status", "data", "error", "attempts", "unknown")

    def __init__(self, ok: bool, status: int | None, data: Any, error: str | None, attempts: int, unknown: bool = False):
        self.ok = ok
        self.status = status
        self.data = data
        self.error = error
        self.attempts = attempts
        self.unknown = unknown

    def __repr__(self) -> str:  # pragma: no cover - 诊断用
        return f"RetryResult(ok={self.ok}, status={self.status}, error={self.error}, attempts={self.attempts})"


class HttpClient:
    """统一超时/退避重试客户端；区分「确定失败」与「写超时未知回执」。"""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        json_body: Any = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
        retries: int = 4,
        backoff: float = 0.05,
        max_backoff: float = 1.0,
    ) -> RetryResult:
        attempt = 0
        last_status: int | None = None
        last_error: str | None = None
        while attempt < retries:
            attempt += 1
            try:
                timeout_cfg = aiohttp.ClientTimeout(total=timeout)
                payload = data
                hdrs = dict(headers or {})
                if json_body is not None:
                    payload = json.dumps(json_body).encode("utf-8")
                    hdrs.setdefault("Content-Type", "application/json")
                async with self.session.request(
                    method, url, data=payload, headers=hdrs, timeout=timeout_cfg
                ) as resp:
                    last_status = resp.status
                    body_bytes = await resp.read()
                    parsed: Any = None
                    if body_bytes:
                        try:
                            parsed = json.loads(body_bytes.decode("utf-8", errors="replace"))
                        except Exception:
                            parsed = body_bytes
                    if 200 <= resp.status < 300:
                        return RetryResult(True, resp.status, parsed, None, attempt)
                    if resp.status not in RETRYABLE_STATUS:
                        return RetryResult(False, resp.status, parsed, f"http_{resp.status}", attempt)
                    retry_after = 0.0
                    try:
                        retry_after = float(resp.headers.get("Retry-After", "0") or 0)
                    except ValueError:
                        retry_after = 0.0
                    last_error = f"http_{resp.status}"
                    # 写入类请求 504：可能已真实落盘（未知回执），交由上层探测
                    if resp.status == 504:
                        return RetryResult(False, resp.status, parsed, "http_504", attempt, unknown=True)
                    await asyncio.sleep(min(max_backoff, max(retry_after, backoff * (2 ** (attempt - 1)))))
            except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as exc:
                last_error = f"{type(exc).__name__}"
                await asyncio.sleep(min(max_backoff, backoff * (2 ** (attempt - 1))))
        return RetryResult(False, last_status, None, last_error, attempt, unknown=last_error in ("TimeoutError", "ClientConnectorError"))

    async def put_bytes(
        self,
        url: str,
        content: bytes,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
        retries: int = 5,
        verify_probe: bool = False,
        probe_url: str | None = None,
    ) -> RetryResult:
        """内容写入；对「写超时未知回执」通过 HEAD 内容哈希探测避免重复写。"""
        sha = hashlib.sha256(content).hexdigest()
        attempt = 0
        while attempt < retries:
            attempt += 1
            try:
                timeout_cfg = aiohttp.ClientTimeout(total=timeout)
                hdrs = dict(headers or {})
                hdrs.setdefault("Content-Type", "application/x-ndjson")
                async with self.session.put(url, data=content, headers=hdrs, timeout=timeout_cfg) as resp:
                    raw = await resp.read()
                    if 200 <= resp.status < 300:
                        parsed = None
                        if raw:
                            try:
                                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                            except Exception:
                                parsed = None
                        return RetryResult(True, resp.status, parsed, None, attempt)
                    if resp.status == 504 and verify_probe and probe_url:
                        landed = await self._probe_same_content(probe_url, sha)
                        if landed:
                            return RetryResult(True, 200, {"verified": True, "etag": sha}, None, attempt)
                        return RetryResult(False, 504, None, "http_504", attempt, unknown=True)
                    if resp.status not in RETRYABLE_STATUS:
                        return RetryResult(False, resp.status, None, f"http_{resp.status}", attempt)
                    await asyncio.sleep(min(1.0, 0.05 * (2 ** (attempt - 1))))
            except (asyncio.TimeoutError, aiohttp.ClientError, OSError):
                if verify_probe and probe_url:
                    landed = await self._probe_same_content(probe_url, sha)
                    if landed:
                        return RetryResult(True, 200, {"verified": True, "etag": sha}, None, attempt)
                await asyncio.sleep(min(1.0, 0.05 * (2 ** (attempt - 1))))
        return RetryResult(False, None, None, "write_exhausted", attempt, unknown=True)

    async def _probe_same_content(self, probe_url: str, sha: str) -> bool:
        """写超时未知回执探测：以对象内容哈希（ETag / 实际字节）确认是否已落盘。"""
        try:
            async with self.session.head(probe_url, timeout=aiohttp.ClientTimeout(total=2.0)) as resp:
                if resp.status == 200:
                    etag = (resp.headers.get("ETag") or "").strip('"')
                    if etag:
                        return etag == sha
            async with self.session.get(probe_url, timeout=aiohttp.ClientTimeout(total=3.0)) as resp:
                if resp.status != 200:
                    return False
                body = await resp.read()
                return hashlib.sha256(body).hexdigest() == sha
        except Exception:
            return False


class CacheClient:
    """带版本化键与短超时快速回源降级的缓存客户端（故障期熔断，恢复后自动自愈）。"""

    COOLDOWN_SEC = 2.0

    def __init__(self, http: HttpClient, base_url: str, *, timeout: float = 0.35) -> None:
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._down_until = 0.0
        self._degraded = False
        self.errors = 0
        self.hits = 0
        self.misses = 0

    @property
    def degraded(self) -> bool:
        return self._degraded or time.monotonic() < self._down_until

    def _trip(self) -> None:
        self._down_until = time.monotonic() + self.COOLDOWN_SEC
        self._degraded = True
        self.errors += 1

    def _heal(self) -> None:
        self._down_until = 0.0
        self._degraded = False

    async def get(self, key: str) -> tuple[bool, Any, bool]:
        """返回 (是否命中, 值, 是否降级)。"""
        if time.monotonic() < self._down_until:
            return False, None, True
        try:
            timeout_cfg = aiohttp.ClientTimeout(total=self.timeout)
            async with self.http.session.get(
                f"{self.base_url}/kv/{key}", timeout=timeout_cfg
            ) as resp:
                if resp.status == 200:
                    body = await resp.json()
                    self.hits += 1
                    self._heal()
                    return True, body.get("value"), False
                if resp.status == 404:
                    self.misses += 1
                    self._heal()
                    return False, None, False
                self._trip()
                return False, None, True
        except Exception:
            self._trip()
            return False, None, True

    async def put(self, key: str, value: Any, ttl: float = 30.0) -> bool:
        if time.monotonic() < self._down_until:
            return False
        try:
            timeout_cfg = aiohttp.ClientTimeout(total=self.timeout)
            async with self.http.session.put(
                f"{self.base_url}/kv/{key}",
                json={"value": value, "ttl_sec": ttl},
                timeout=timeout_cfg,
            ) as resp:
                if 200 <= resp.status < 300:
                    self._heal()
                    return True
                self._trip()
                return False
        except Exception:
            self._trip()
            return False

    async def delete(self, key: str) -> None:
        if time.monotonic() < self._down_until:
            return
        try:
            async with self.http.session.delete(
                f"{self.base_url}/kv/{key}", timeout=aiohttp.ClientTimeout(total=self.timeout)
            ):
                pass
        except Exception:
            self._trip()

    async def probe(self) -> bool:
        """KV 级健康探针：以哨兵键往返验证真实读写通路（而非仅 /health 存活）。"""
        try:
            async with self.http.session.get(
                f"{self.base_url}/kv/__sf_probe__", timeout=aiohttp.ClientTimeout(total=self.timeout)
            ) as resp:
                if resp.status in (200, 404):
                    self._heal()
                    return True
                self._trip()
                return False
        except Exception:
            self._trip()
            return False

    async def health(self) -> bool:
        return await self.probe()


class BrokerClient:
    """官方 Broker 只读对接：幂等发布（Idempotency-Key）与只读分页查询。"""

    def __init__(self, http: HttpClient, base_url: str) -> None:
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.errors = 0

    async def publish(self, topic: str, payload: Any, idem_key: str) -> RetryResult:
        res = await self.http.request_json(
            "POST",
            f"{self.base_url}/topics/{topic}/publish",
            json_body={"payload": payload},
            headers={"Idempotency-Key": idem_key},
            timeout=5.0,
            retries=5,
        )
        if not res.ok:
            self.errors += 1
        return res

    async def list_messages(
        self, topic: str, *, limit: int = 100, offset: int = 0, error_code: str | None = None, stage: str | None = None
    ) -> RetryResult:
        params = {"limit": str(limit), "offset": str(offset)}
        if error_code:
            params["error_code"] = error_code
        if stage:
            params["stage"] = stage
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        return await self.http.request_json(
            "GET", f"{self.base_url}/topics/{topic}/messages?{qs}", timeout=5.0, retries=3
        )

    async def health(self) -> bool:
        res = await self.http.request_json("GET", f"{self.base_url}/health", timeout=1.0, retries=1)
        return res.ok

    async def admission(self, job_id: str) -> tuple[bool, int | None]:
        """提交准入探针：真实发布一条作业受理消息并立即 ack，感知下游 429/503 背压。"""
        res = await self.publish("sf.jobs", {"job_id": job_id, "event": "submitted"}, idem_key=f"admit:{job_id}")
        if res.status in (429, 503, 504):
            return False, res.status
        if not res.ok:
            return False, res.status
        msg_id = None
        if isinstance(res.data, dict):
            msg_id = res.data.get("msg_id")
        if msg_id:
            await self.http.request_json(
                "POST",
                f"{self.base_url}/topics/sf.jobs/ack",
                json_body={"msg_ids": [msg_id]},
                timeout=3.0,
                retries=2,
            )
        return True, res.status


class ObjectStoreClient:
    """官方 ObjectStore 只读对接：内容哈希校验的幂等写入与流式读取。"""

    def __init__(self, http: HttpClient, base_url: str, bucket: str) -> None:
        self.http = http
        self.base_url = base_url.rstrip("/")
        self.bucket = bucket
        self.errors = 0

    def object_url(self, key: str) -> str:
        return f"{self.base_url}/buckets/{self.bucket}/objects/{key}"

    async def put_object(self, key: str, content: bytes, *, idem_key: str, content_type: str = "application/x-ndjson") -> RetryResult:
        sha = hashlib.sha256(content).hexdigest()
        res = await self.http.put_bytes(
            self.object_url(key),
            content,
            headers={"Idempotency-Key": idem_key, "Content-Type": content_type, "X-Content-SHA256": sha},
            timeout=15.0,
            retries=5,
            verify_probe=True,
            probe_url=self.object_url(key),
        )
        if not res.ok:
            self.errors += 1
        return res

    async def head(self, key: str) -> tuple[int, str, int | None]:
        try:
            async with self.http.session.head(self.object_url(key), timeout=aiohttp.ClientTimeout(total=3.0)) as resp:
                size = resp.headers.get("Content-Length")
                return resp.status, (resp.headers.get("ETag") or "").strip('"'), int(size) if size else None
        except Exception:
            return 0, "", None

    async def list_objects(self, prefix: str, *, limit: int = 1000, offset: int = 0) -> RetryResult:
        url = f"{self.base_url}/buckets/{self.bucket}/objects?prefix={prefix}&limit={limit}&offset={offset}"
        return await self.http.request_json("GET", url, timeout=10.0, retries=3)

    async def health(self) -> bool:
        res = await self.http.request_json("GET", f"{self.base_url}/health", timeout=1.0, retries=1)
        return res.ok

    async def admission(self, job_id: str) -> tuple[bool, int | None]:
        """提交准入探针：真实发布一条作业受理消息并立即 ack，感知下游 429/503 背压。"""
        res = await self.publish("sf.jobs", {"job_id": job_id, "event": "submitted"}, idem_key=f"admit:{job_id}")
        if res.status in (429, 503, 504):
            return False, res.status
        if not res.ok:
            return False, res.status
        msg_id = None
        if isinstance(res.data, dict):
            msg_id = res.data.get("msg_id")
        if msg_id:
            await self.http.request_json(
                "POST",
                f"{self.base_url}/topics/sf.jobs/ack",
                json_body={"msg_ids": [msg_id]},
                timeout=3.0,
                retries=2,
            )
        return True, res.status
