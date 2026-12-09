# -*- coding: utf-8 -*-
"""官方只读组件（Broker / Cache / ObjectStore）异步客户端与容错、背压、降级自愈封装。"""
from __future__ import annotations

import asyncio
import hashlib
import random
import time
from typing import Any
from urllib.parse import quote

import aiohttp


def _parse_retry_after(headers: Any, default: int = 1) -> int:
    val = headers.get("Retry-After") if headers else None
    if val is None:
        return default
    try:
        parsed = int(float(str(val).strip()))
        return max(1, parsed)
    except Exception:
        return default


class BrokerClient:
    """Broker HTTP 客户端：幂等投递、退避重试与 429 背压感知。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.healthy: bool = True
        self.errors: int = 0
        self.congested_until: float = 0.0

    def is_congested(self) -> tuple[bool, int]:
        rem = self.congested_until - time.monotonic()
        if rem > 0:
            return True, max(1, int(rem + 0.999))
        return False, 0

    async def probe_health(self) -> bool:
        timeout = aiohttp.ClientTimeout(total=0.5, connect=0.25)
        try:
            async with self.session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                if resp.status == 200:
                    self.healthy = True
                    return True
                if resp.status == 429:
                    ra = min(_parse_retry_after(resp.headers, 1), 5)
                    self.congested_until = max(self.congested_until, time.monotonic() + ra)
                self.healthy = False
                self.errors += 1
                return False
        except Exception:
            self.healthy = False
            self.errors += 1
            return False

    async def publish(self, topic: str, payload: Any, idempotency_key: str) -> dict[str, Any]:
        url = f"{self.base_url}/topics/{quote(topic, safe='')}/publish"
        headers = {"Idempotency-Key": idempotency_key}
        body = {"payload": payload}
        timeout = aiohttp.ClientTimeout(total=4.0, connect=1.0)
        max_attempts = 10

        for attempt in range(max_attempts):
            try:
                async with self.session.post(url, json=body, headers=headers, timeout=timeout) as resp:
                    if resp.status in (200, 201):
                        self.healthy = True
                        self.congested_until = 0.0
                        return await resp.json(content_type=None)
                    if resp.status == 429:
                        self.errors += 1
                        ra = min(_parse_retry_after(resp.headers, 1), 5)
                        self.congested_until = max(self.congested_until, time.monotonic() + ra)
                        await asyncio.sleep(min(float(ra), 1.5))
                        continue
                    if resp.status >= 500:
                        self.errors += 1
                        self.healthy = False
                        ra = min(0.05 * (2 ** attempt), 1.5) + random.uniform(0.0, 0.04)
                        await asyncio.sleep(ra)
                        continue
                    text = await resp.text()
                    raise RuntimeError(f"Broker publish failed ({resp.status}): {text}")
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.errors += 1
                self.healthy = False
                if attempt == max_attempts - 1:
                    raise RuntimeError(f"Broker publish failed after retries: {exc}") from exc
                await asyncio.sleep(min(0.05 * (2 ** attempt), 1.5) + random.uniform(0.0, 0.04))

        raise RuntimeError("Broker publish exhausted retries")


class ObjectStoreClient:
    """ObjectStore HTTP 客户端：幂等落盘、未知写回执（504/超时）内容校验与退避重试。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.healthy: bool = True
        self.errors: int = 0

    async def probe_health(self) -> bool:
        timeout = aiohttp.ClientTimeout(total=0.5, connect=0.25)
        try:
            async with self.session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                if resp.status == 200:
                    self.healthy = True
                    return True
                self.healthy = False
                self.errors += 1
                return False
        except Exception:
            self.healthy = False
            self.errors += 1
            return False

    async def _verify_written_object(self, bucket: str, key: str, expected_data: bytes) -> bool:
        """在写超时或 504 未知回执时，拉取对象并核验长度与完整 SHA-256 内容哈希是否完全一致。"""
        url = f"{self.base_url}/buckets/{quote(bucket, safe='')}/objects/{quote(key, safe='/')}"
        expected_sha = hashlib.sha256(expected_data).digest()
        timeout = aiohttp.ClientTimeout(total=3.0, connect=1.0)
        try:
            async with self.session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    return False
                body = await resp.read()
                if len(body) != len(expected_data):
                    return False
                return hashlib.sha256(body).digest() == expected_sha
        except Exception:
            return False

    async def put_object(
        self,
        bucket: str,
        key: str,
        data: bytes,
        idempotency_key: str,
        content_type: str = "application/x-ndjson",
    ) -> dict[str, Any]:
        url = f"{self.base_url}/buckets/{quote(bucket, safe='')}/objects/{quote(key, safe='/')}"
        headers = {
            "Idempotency-Key": idempotency_key,
            "Content-Type": content_type,
        }
        timeout = aiohttp.ClientTimeout(total=5.0, connect=1.0)
        max_attempts = 10

        for attempt in range(max_attempts):
            try:
                async with self.session.put(url, data=data, headers=headers, timeout=timeout) as resp:
                    if 200 <= resp.status < 300:
                        self.healthy = True
                        try:
                            return await resp.json(content_type=None)
                        except Exception:
                            return {"bucket": bucket, "key": key, "size": len(data)}
                    if resp.status == 504:
                        self.errors += 1
                        if await self._verify_written_object(bucket, key, data):
                            self.healthy = True
                            return {"bucket": bucket, "key": key, "size": len(data), "verified_after_504": True}
                    elif resp.status in (429, 500, 502, 503):
                        self.errors += 1
                        self.healthy = False
                    else:
                        text = await resp.text()
                        raise RuntimeError(f"ObjectStore PUT {key} failed ({resp.status}): {text}")

                    delay = min(0.05 * (2 ** attempt), 1.5) + random.uniform(0.0, 0.04)
                    if resp.status == 429:
                        delay = max(delay, min(float(_parse_retry_after(resp.headers, 1)), 2.0))
                    await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.errors += 1
                self.healthy = False
                if isinstance(exc, asyncio.TimeoutError) or isinstance(exc, aiohttp.ServerTimeoutError):
                    if await self._verify_written_object(bucket, key, data):
                        self.healthy = True
                        return {"bucket": bucket, "key": key, "size": len(data), "verified_after_timeout": True}
                if attempt == max_attempts - 1:
                    raise RuntimeError(f"ObjectStore PUT {key} failed after retries: {exc}") from exc
                await asyncio.sleep(min(0.05 * (2 ** attempt), 1.5) + random.uniform(0.0, 0.04))

        raise RuntimeError(f"ObjectStore PUT {key} exhausted retries")


class CacheClient:
    """Cache HTTP 客户端：短超时快速回源降级、熔断保护与自动自愈。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession, cooldown_sec: float = 1.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session
        self.cooldown_sec = cooldown_sec
        self.healthy: bool = True
        self.errors: int = 0
        self.open_until: float = 0.0

    def _trip(self) -> None:
        self.errors += 1
        self.healthy = False
        self.open_until = time.monotonic() + self.cooldown_sec

    def _mark_ok(self) -> None:
        self.healthy = True
        self.open_until = 0.0

    async def probe_health(self) -> bool:
        timeout = aiohttp.ClientTimeout(total=0.35, connect=0.2)
        try:
            async with self.session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                if resp.status == 200:
                    self._mark_ok()
                    return True
                self._trip()
                return False
        except Exception:
            self._trip()
            return False

    async def get_json(self, key: str) -> tuple[Any | None, bool]:
        """返回 (value_or_None, degraded)。"""
        if time.monotonic() < self.open_until:
            return None, True
        url = f"{self.base_url}/kv/{quote(key, safe='')}"
        timeout = aiohttp.ClientTimeout(total=0.35, connect=0.2)
        try:
            async with self.session.get(url, timeout=timeout) as resp:
                if resp.status == 200:
                    self._mark_ok()
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict):
                        return data.get("value"), False
                    return None, False
                if resp.status == 404:
                    self._mark_ok()
                    return None, False
                self._trip()
                return None, True
        except asyncio.CancelledError:
            raise
        except Exception:
            self._trip()
            return None, True

    async def put_json(self, key: str, value: Any, ttl_sec: int = 60) -> bool:
        """写入缓存，返回是否处于降级模式 degraded。"""
        if time.monotonic() < self.open_until:
            return True
        url = f"{self.base_url}/kv/{quote(key, safe='')}"
        timeout = aiohttp.ClientTimeout(total=0.35, connect=0.2)
        try:
            async with self.session.put(url, json={"value": value, "ttl_sec": ttl_sec}, timeout=timeout) as resp:
                if resp.status == 200:
                    self._mark_ok()
                    return False
                self._trip()
                return True
        except asyncio.CancelledError:
            raise
        except Exception:
            self._trip()
            return True

    async def delete_key(self, key: str) -> None:
        if time.monotonic() < self.open_until:
            return
        url = f"{self.base_url}/kv/{quote(key, safe='')}"
        timeout = aiohttp.ClientTimeout(total=0.3, connect=0.15)
        try:
            async with self.session.delete(url, timeout=timeout) as resp:
                if resp.status in (200, 404):
                    self._mark_ok()
        except Exception:
            pass
