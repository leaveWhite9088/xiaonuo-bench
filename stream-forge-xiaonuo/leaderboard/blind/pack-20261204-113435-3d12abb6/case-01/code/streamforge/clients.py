# -*- coding: utf-8 -*-
"""官方只读中间件异步客户端（Broker / Cache / ObjectStore）：退避重试、幂等保护、背压传导与缓存降级自愈。"""
from __future__ import annotations

import asyncio
import json
import random
import time
from typing import Any
from urllib.parse import quote

import aiohttp


class UpstreamError(RuntimeError):
    """下游不可恢复或重试耗尽异常。"""


class ObjectStoreClient:
    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.errors = 0
        self.status = "ok"

    async def health_check(self) -> str:
        try:
            timeout = aiohttp.ClientTimeout(total=0.8)
            async with self.session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                if resp.status == 200:
                    self.status = "ok"
                    return "ok"
        except Exception:
            pass
        self.status = "down"
        return "down"

    async def put_object(
        self,
        bucket: str,
        key: str,
        data: bytes,
        idempotency_key: str,
        max_retries: int = 8,
    ) -> dict[str, Any]:
        encoded_key = quote(key, safe="/")
        url = f"{self.base_url}/buckets/{quote(bucket, safe='')}/objects/{encoded_key}"
        headers = {
            "Idempotency-Key": idempotency_key,
            "Content-Type": "application/x-ndjson" if key.endswith(".ndjson") else "application/json",
        }
        last_err: Exception | None = None
        for attempt in range(max_retries):
            try:
                timeout = aiohttp.ClientTimeout(total=5.0)
                async with self.session.put(url, data=data, headers=headers, timeout=timeout) as resp:
                    if 200 <= resp.status < 300:
                        self.status = "ok"
                        try:
                            return await resp.json()
                        except Exception:
                            return {"bucket": bucket, "key": key}
                    if resp.status in (429, 500, 502, 503, 504):
                        self.errors += 1
                        retry_after = resp.headers.get("Retry-After")
                        delay = float(retry_after) if retry_after and retry_after.isdigit() else min(2.0, 0.1 * (2 ** attempt))
                        await asyncio.sleep(delay + random.uniform(0.0, 0.05))
                        continue
                    body = await resp.text()
                    raise UpstreamError(f"ObjectStore PUT {key} failed: {resp.status} {body}")
            except UpstreamError:
                raise
            except Exception as exc:
                self.errors += 1
                last_err = exc
                delay = min(2.0, 0.1 * (2 ** attempt))
                await asyncio.sleep(delay + random.uniform(0.0, 0.05))
        self.status = "down"
        raise UpstreamError(f"ObjectStore PUT {key} exhausted retries: {last_err}")


class BrokerClient:
    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.errors = 0
        self.status = "ok"
        self._backpressure_until: float = 0.0

    def backpressure_remaining_sec(self) -> int:
        rem = self._backpressure_until - time.monotonic()
        if rem > 0:
            return max(1, int(rem + 0.999))
        return 0

    async def health_check(self) -> str:
        try:
            timeout = aiohttp.ClientTimeout(total=0.8)
            async with self.session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                if resp.status == 200:
                    self.status = "ok"
                    return "ok"
        except Exception:
            pass
        self.status = "down"
        return "down"

    async def publish(
        self,
        topic: str,
        payload: dict[str, Any],
        idempotency_key: str,
        max_retries: int = 8,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/topics/{quote(topic, safe='')}/publish"
        headers = {"Idempotency-Key": idempotency_key}
        last_err: Exception | None = None
        for attempt in range(max_retries):
            try:
                timeout = aiohttp.ClientTimeout(total=4.0)
                async with self.session.post(
                    url, json={"payload": payload}, headers=headers, timeout=timeout
                ) as resp:
                    if resp.status in (200, 201):
                        self.status = "ok"
                        return await resp.json()
                    if resp.status == 429:
                        self.errors += 1
                        ra_hdr = resp.headers.get("Retry-After")
                        ra = int(ra_hdr) if ra_hdr and ra_hdr.isdigit() else 1
                        self._backpressure_until = max(self._backpressure_until, time.monotonic() + max(1, ra))
                        await asyncio.sleep(min(2.0, max(0.15, float(ra) * 0.5)) + random.uniform(0.0, 0.05))
                        continue
                    if resp.status in (500, 502, 503, 504):
                        self.errors += 1
                        delay = min(2.0, 0.1 * (2 ** attempt))
                        await asyncio.sleep(delay + random.uniform(0.0, 0.05))
                        continue
                    body = await resp.text()
                    raise UpstreamError(f"Broker publish {topic} failed: {resp.status} {body}")
            except UpstreamError:
                raise
            except Exception as exc:
                self.errors += 1
                last_err = exc
                delay = min(2.0, 0.1 * (2 ** attempt))
                await asyncio.sleep(delay + random.uniform(0.0, 0.05))
        self.status = "down"
        raise UpstreamError(f"Broker publish {topic} exhausted retries: {last_err}")


class CacheClient:
    """短超时快速降级与自动自愈 Cache 客户端。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.errors = 0
        self.status = "ok"
        self._last_failure_ts: float = 0.0
        self._cooldown_sec: float = 0.8

    def _in_cooldown(self) -> bool:
        return self.status == "down" and (time.monotonic() - self._last_failure_ts) < self._cooldown_sec

    async def health_check(self) -> str:
        try:
            timeout = aiohttp.ClientTimeout(total=0.4)
            async with self.session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                if resp.status == 200:
                    self.status = "ok"
                    return "ok"
        except Exception:
            pass
        self.errors += 1
        self.status = "down"
        self._last_failure_ts = time.monotonic()
        return "down"

    async def get_json(self, key: str) -> tuple[dict[str, Any] | None, bool]:
        """返回 (value_or_none, cache_healthy)。"""
        if self._in_cooldown():
            return None, False
        url = f"{self.base_url}/kv/{quote(key, safe='')}"
        try:
            timeout = aiohttp.ClientTimeout(total=0.35)
            async with self.session.get(url, timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    self.status = "ok"
                    val = data.get("value")
                    if isinstance(val, str):
                        val = json.loads(val)
                    return (val if isinstance(val, dict) else None), True
                if resp.status == 404:
                    self.status = "ok"
                    return None, True
                self.errors += 1
                self.status = "down"
                self._last_failure_ts = time.monotonic()
                return None, False
        except Exception:
            self.errors += 1
            self.status = "down"
            self._last_failure_ts = time.monotonic()
            return None, False

    async def put_json(self, key: str, value: dict[str, Any], ttl_sec: int = 30) -> bool:
        if self._in_cooldown():
            return False
        url = f"{self.base_url}/kv/{quote(key, safe='')}"
        try:
            timeout = aiohttp.ClientTimeout(total=0.35)
            async with self.session.put(url, json={"value": value, "ttl_sec": ttl_sec}, timeout=timeout) as resp:
                if resp.status == 200:
                    self.status = "ok"
                    return True
                self.errors += 1
                self.status = "down"
                self._last_failure_ts = time.monotonic()
                return False
        except Exception:
            self.errors += 1
            self.status = "down"
            self._last_failure_ts = time.monotonic()
            return False

    async def delete(self, key: str) -> bool:
        if self._in_cooldown():
            return False
        url = f"{self.base_url}/kv/{quote(key, safe='')}"
        try:
            timeout = aiohttp.ClientTimeout(total=0.35)
            async with self.session.delete(url, timeout=timeout) as resp:
                if resp.status in (200, 404):
                    self.status = "ok"
                    return True
        except Exception:
            pass
        self.errors += 1
        self.status = "down"
        self._last_failure_ts = time.monotonic()
        return False
