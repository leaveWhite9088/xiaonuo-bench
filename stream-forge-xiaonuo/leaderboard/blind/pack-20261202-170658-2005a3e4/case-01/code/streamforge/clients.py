# -*- coding: utf-8 -*-
"""官方只读中间件（Broker / Cache / ObjectStore）异步客户端与容错封装。"""
from __future__ import annotations

import asyncio
import hashlib
import random
import time
from typing import Any
from urllib.parse import quote

import aiohttp


class BrokerRateLimitError(Exception):
    """下游 Broker 返回 429 限流拥塞。"""

    def __init__(self, retry_after: int = 1, message: str = "broker rate limited") -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class ComponentError(Exception):
    """下游组件不可用或重试耗尽。"""


class ComponentStats:
    def __init__(self) -> None:
        self.status: str = "ok"
        self.errors: int = 0


def _parse_retry_after(headers: Any, default: int = 1) -> int:
    raw = headers.get("Retry-After") if headers else None
    if raw is None:
        return default
    try:
        val = int(float(str(raw).strip()))
        return max(1, val)
    except Exception:
        return default


class BrokerClient:
    """官方 Broker 客户端：支持幂等发布、背压 429 传导与瞬时故障指数退避重试。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.stats = ComponentStats()

    async def health(self, timeout_sec: float = 1.0) -> bool:
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with self.session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                ok = resp.status == 200
                self.stats.status = "ok" if ok else "down"
                if not ok:
                    self.stats.errors += 1
                return ok
        except Exception:
            self.stats.status = "down"
            self.stats.errors += 1
            return False

    async def publish(
        self,
        topic: str,
        payload: Any,
        *,
        idempotency_key: str | None = None,
        propagate_429: bool = False,
        max_retries: int = 6,
        timeout_sec: float = 3.0,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/topics/{quote(topic, safe='')}/publish"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        last_err: Exception | None = None
        for attempt in range(max_retries):
            try:
                timeout = aiohttp.ClientTimeout(total=timeout_sec)
                async with self.session.post(
                    url, json={"payload": payload}, headers=headers, timeout=timeout
                ) as resp:
                    if resp.status in (200, 201):
                        self.stats.status = "ok"
                        return await resp.json()
                    if resp.status == 429:
                        retry_after = _parse_retry_after(resp.headers, default=1)
                        self.stats.errors += 1
                        if propagate_429:
                            raise BrokerRateLimitError(retry_after=retry_after)
                        await asyncio.sleep(min(float(retry_after), 2.0))
                        continue
                    if resp.status in (500, 502, 503, 504):
                        self.stats.errors += 1
                        last_err = ComponentError(f"broker HTTP {resp.status}")
                    else:
                        txt = await resp.text()
                        self.stats.errors += 1
                        raise ComponentError(f"broker HTTP {resp.status}: {txt[:200]}")
            except BrokerRateLimitError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.stats.errors += 1
                last_err = exc

            if attempt + 1 < max_retries:
                backoff = min(0.08 * (2**attempt), 1.5) + random.uniform(0.0, 0.04)
                await asyncio.sleep(backoff)

        self.stats.status = "down"
        raise ComponentError(f"broker publish failed after {max_retries} attempts: {last_err}")

    async def consume(self, topic: str, limit: int = 10, timeout_sec: float = 2.0) -> list[dict[str, Any]]:
        url = f"{self.base_url}/topics/{quote(topic, safe='')}/consume?limit={int(limit)}"
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with self.session.post(url, timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    self.stats.status = "ok"
                    return list(data.get("messages", []))
        except Exception:
            self.stats.errors += 1
        return []

    async def ack(self, topic: str, msg_ids: list[str], timeout_sec: float = 2.0) -> bool:
        if not msg_ids:
            return True
        url = f"{self.base_url}/topics/{quote(topic, safe='')}/ack"
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with self.session.post(url, json={"msg_ids": msg_ids}, timeout=timeout) as resp:
                if resp.status == 200:
                    self.stats.status = "ok"
                    return True
        except Exception:
            self.stats.errors += 1
        return False


class CacheClient:
    """官方 Cache 客户端：短超时快速降级 + 轻量熔断与自动自愈。"""

    def __init__(
        self,
        base_url: str,
        session: aiohttp.ClientSession,
        *,
        timeout_sec: float = 0.35,
        cooldown_sec: float = 1.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.timeout_sec = timeout_sec
        self.cooldown_sec = cooldown_sec
        self.stats = ComponentStats()
        self._degraded: bool = False
        self._next_probe_at: float = 0.0

    @property
    def is_degraded(self) -> bool:
        return self._degraded

    def _mark_ok(self) -> None:
        self._degraded = False
        self.stats.status = "ok"

    def _mark_down(self) -> None:
        self._degraded = True
        self.stats.status = "down"
        self.stats.errors += 1
        self._next_probe_at = time.monotonic() + self.cooldown_sec

    def _should_skip(self) -> bool:
        return self._degraded and time.monotonic() < self._next_probe_at

    async def health(self) -> bool:
        try:
            timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
            async with self.session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                if resp.status == 200:
                    self._mark_ok()
                    return True
                self._mark_down()
                return False
        except Exception:
            self._mark_down()
            return False

    async def get_value(self, key: str) -> tuple[Any | None, bool, bool]:
        """返回 (value, hit, degraded)。"""
        if self._should_skip():
            return None, False, True
        url = f"{self.base_url}/kv/{quote(key, safe='')}"
        try:
            timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
            async with self.session.get(url, timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    self._mark_ok()
                    return data.get("value"), True, False
                if resp.status == 404:
                    self._mark_ok()
                    return None, False, False
                self._mark_down()
                return None, False, True
        except Exception:
            self._mark_down()
            return None, False, True

    async def put_value(self, key: str, value: Any, ttl_sec: int = 60) -> bool:
        if self._should_skip():
            return False
        url = f"{self.base_url}/kv/{quote(key, safe='')}"
        try:
            timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
            async with self.session.put(
                url, json={"value": value, "ttl_sec": ttl_sec}, timeout=timeout
            ) as resp:
                if resp.status == 200:
                    self._mark_ok()
                    return True
                self._mark_down()
                return False
        except Exception:
            self._mark_down()
            return False

    async def delete_key(self, key: str) -> bool:
        if self._should_skip():
            return False
        url = f"{self.base_url}/kv/{quote(key, safe='')}"
        try:
            timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
            async with self.session.delete(url, timeout=timeout) as resp:
                if resp.status in (200, 404):
                    self._mark_ok()
                    return True
                self._mark_down()
                return False
        except Exception:
            self._mark_down()
            return False


class ObjectStoreClient:
    """官方 ObjectStore 客户端：支持幂等 PUT、指数退避重试及 504/超时内容 SHA-256 校验。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.stats = ComponentStats()

    async def health(self, timeout_sec: float = 1.0) -> bool:
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with self.session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                ok = resp.status == 200
                self.stats.status = "ok" if ok else "down"
                if not ok:
                    self.stats.errors += 1
                return ok
        except Exception:
            self.stats.status = "down"
            self.stats.errors += 1
            return False

    async def _verify_content_sha256(
        self, bucket: str, key: str, expected_sha256: str, timeout_sec: float = 4.0
    ) -> bool:
        """在 504/超时不确定状态下，拉取远端对象并校验完整 SHA-256 内容哈希（非仅比长度）。"""
        url = f"{self.base_url}/buckets/{quote(bucket, safe='')}/objects/{quote(key, safe='/')}"
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec)
            async with self.session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    return False
                h = hashlib.sha256()
                async for chunk in resp.content.iter_chunked(65536):
                    h.update(chunk)
                return h.hexdigest() == expected_sha256
        except Exception:
            return False

    async def put_object(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        idempotency_key: str | None = None,
        content_type: str = "application/octet-stream",
        max_retries: int = 8,
        timeout_sec: float = 5.0,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/buckets/{quote(bucket, safe='')}/objects/{quote(key, safe='/')}"
        expected_sha256 = hashlib.sha256(data).hexdigest()
        headers: dict[str, str] = {"Content-Type": content_type}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        last_err: Exception | None = None
        for attempt in range(max_retries):
            uncertain_timeout = False
            try:
                timeout = aiohttp.ClientTimeout(total=timeout_sec)
                async with self.session.put(url, data=data, headers=headers, timeout=timeout) as resp:
                    if resp.status in (200, 201):
                        self.stats.status = "ok"
                        return await resp.json()
                    if resp.status == 504:
                        self.stats.errors += 1
                        uncertain_timeout = True
                        last_err = ComponentError("objectstore HTTP 504")
                    elif resp.status in (429, 500, 502, 503):
                        self.stats.errors += 1
                        last_err = ComponentError(f"objectstore HTTP {resp.status}")
                    else:
                        txt = await resp.text()
                        self.stats.errors += 1
                        raise ComponentError(f"objectstore HTTP {resp.status}: {txt[:200]}")
            except asyncio.TimeoutError as exc:
                self.stats.errors += 1
                uncertain_timeout = True
                last_err = exc
            except aiohttp.ClientError as exc:
                self.stats.errors += 1
                last_err = exc

            # 遇到 504 或请求超时：先校验远端对象完整 SHA-256，仅内容完全一致才视作已落盘
            if uncertain_timeout:
                if await self._verify_content_sha256(bucket, key, expected_sha256):
                    self.stats.status = "ok"
                    return {"bucket": bucket, "key": key, "size": len(data), "verified_sha256": expected_sha256}

            if attempt + 1 < max_retries:
                backoff = min(0.08 * (2**attempt), 2.0) + random.uniform(0.0, 0.05)
                await asyncio.sleep(backoff)

        self.stats.status = "down"
        raise ComponentError(f"objectstore put_object({key}) failed after {max_retries} attempts: {last_err}")
