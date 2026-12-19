# -*- coding: utf-8 -*-
"""官方只读组件（Broker / Cache / ObjectStore）异步 HTTP 客户端与容错降级。"""
from __future__ import annotations

import asyncio
import hashlib
import random
import time
from typing import Any
from urllib.parse import quote

import aiohttp


class BrokerThrottledError(RuntimeError):
    def __init__(self, retry_after: int, message: str = "Broker queue full (429)") -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class DownstreamError(RuntimeError):
    pass


class ComponentClients:
    """封装 Broker / Cache / ObjectStore 的连接池、重试、背压与快速降级。"""

    def __init__(
        self,
        *,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
        bucket: str = "streamforge",
    ) -> None:
        self.broker_url = broker_url.rstrip("/")
        self.cache_url = cache_url.rstrip("/")
        self.objectstore_url = objectstore_url.rstrip("/")
        self.bucket = bucket

        self._session: aiohttp.ClientSession | None = None
        self.errors: dict[str, int] = {"broker": 0, "cache": 0, "objectstore": 0}
        self.status: dict[str, str] = {"broker": "ok", "cache": "ok", "objectstore": "ok"}
        self.broker_throttled_until: float = 0.0
        self.broker_retry_after: int = 1

    async def start(self) -> None:
        connector = aiohttp.TCPConnector(limit=64, limit_per_host=32, keepalive_timeout=30)
        self._session = aiohttp.ClientSession(connector=connector)

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            raise RuntimeError("ComponentClients not started")
        return self._session

    def is_broker_throttled(self) -> tuple[bool, int]:
        rem = self.broker_throttled_until - time.monotonic()
        if rem > 0:
            return True, max(1, int(rem + 0.999))
        return False, 0

    # ---------------- Health ----------------

    async def check_health(self) -> dict[str, str]:
        async def _probe(name: str, url: str, timeout_s: float) -> str:
            try:
                async with self.session.get(
                    f"{url}/health",
                    timeout=aiohttp.ClientTimeout(total=timeout_s),
                ) as resp:
                    if resp.status == 200:
                        self.status[name] = "ok"
                        return "ok"
                    self.errors[name] += 1
                    self.status[name] = "down"
                    return "down"
            except Exception:
                self.errors[name] += 1
                self.status[name] = "down"
                return "down"

        b, c, o = await asyncio.gather(
            _probe("broker", self.broker_url, 1.5),
            _probe("cache", self.cache_url, 0.5),
            _probe("objectstore", self.objectstore_url, 1.5),
        )
        return {"broker": b, "cache": c, "objectstore": o}

    # ---------------- Cache (short timeout + fast degrade + auto-heal) ----------------

    async def cache_get(self, key: str) -> tuple[Any | None, bool]:
        """返回 (value_or_none, degraded_bool)。"""
        encoded = quote(key, safe="")
        try:
            async with self.session.get(
                f"{self.cache_url}/kv/{encoded}",
                timeout=aiohttp.ClientTimeout(total=0.45),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    self.status["cache"] = "ok"
                    return data.get("value"), False
                if resp.status == 404:
                    self.status["cache"] = "ok"
                    return None, False
                self.errors["cache"] += 1
                self.status["cache"] = "down"
                return None, True
        except Exception:
            self.errors["cache"] += 1
            self.status["cache"] = "down"
            return None, True

    async def cache_put(self, key: str, value: Any, ttl_sec: int = 30) -> bool:
        """返回是否写入成功（失败时静默降级）。"""
        encoded = quote(key, safe="")
        try:
            async with self.session.put(
                f"{self.cache_url}/kv/{encoded}",
                json={"value": value, "ttl_sec": ttl_sec},
                timeout=aiohttp.ClientTimeout(total=0.45),
            ) as resp:
                if resp.status == 200:
                    self.status["cache"] = "ok"
                    return True
                self.errors["cache"] += 1
                self.status["cache"] = "down"
                return False
        except Exception:
            self.errors["cache"] += 1
            self.status["cache"] = "down"
            return False

    async def cache_delete(self, key: str) -> None:
        encoded = quote(key, safe="")
        try:
            async with self.session.delete(
                f"{self.cache_url}/kv/{encoded}",
                timeout=aiohttp.ClientTimeout(total=0.35),
            ) as resp:
                if resp.status == 200:
                    self.status["cache"] = "ok"
        except Exception:
            self.errors["cache"] += 1
            self.status["cache"] = "down"

    # ---------------- ObjectStore (idempotent + content-hash verified retry) ----------------

    async def put_object(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/x-ndjson",
        max_attempts: int = 8,
    ) -> dict[str, Any]:
        """幂等写入对象存储；采用内容寻址 Idempotency-Key，504/超时后按内容 SHA-256 核验防旧值误判。"""
        content_sha = hashlib.sha256(data).hexdigest()
        idem_key = f"put:{hashlib.sha256(f'{self.bucket}/{key}:{content_sha}'.encode('utf-8')).hexdigest()[:32]}"
        url = f"{self.objectstore_url}/buckets/{quote(self.bucket, safe='')}/objects/{quote(key, safe='/')}"
        headers = {
            "Content-Type": content_type,
            "Idempotency-Key": idem_key,
        }
        last_err: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                async with self.session.put(
                    url,
                    data=data,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=6.0),
                ) as resp:
                    if resp.status in (200, 201):
                        self.status["objectstore"] = "ok"
                        return await resp.json()
                    if resp.status == 504:
                        self.errors["objectstore"] += 1
                        # 504 时可能已落盘，必须校验内容 SHA-256 而非仅比长度
                        if await self._verify_object_sha256(key, content_sha):
                            self.status["objectstore"] = "ok"
                            return {"bucket": self.bucket, "key": key, "size": len(data), "verified": True}
                        last_err = DownstreamError(f"ObjectStore PUT 504 for {key}")
                    elif resp.status in (429, 500, 502, 503):
                        self.errors["objectstore"] += 1
                        last_err = DownstreamError(f"ObjectStore PUT {resp.status} for {key}")
                    else:
                        body = await resp.text()
                        raise DownstreamError(f"ObjectStore PUT failed {resp.status}: {body[:200]}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.errors["objectstore"] += 1
                last_err = exc
                if await self._verify_object_sha256(key, content_sha):
                    self.status["objectstore"] = "ok"
                    return {"bucket": self.bucket, "key": key, "size": len(data), "verified": True}

            backoff = min(2.0, 0.12 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.08)
            await asyncio.sleep(backoff)

        self.status["objectstore"] = "down"
        raise DownstreamError(f"ObjectStore PUT exhausted retries for {key}: {last_err}")

    async def _verify_object_sha256(self, key: str, expected_sha256: str) -> bool:
        url = f"{self.objectstore_url}/buckets/{quote(self.bucket, safe='')}/objects/{quote(key, safe='/')}"
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=4.0)) as resp:
                if resp.status != 200:
                    return False
                h = hashlib.sha256()
                async for chunk in resp.content.iter_chunked(65536):
                    h.update(chunk)
                return h.hexdigest() == expected_sha256
        except Exception:
            return False

    async def delete_object(self, key: str) -> None:
        url = f"{self.objectstore_url}/buckets/{quote(self.bucket, safe='')}/objects/{quote(key, safe='/')}"
        try:
            async with self.session.delete(url, timeout=aiohttp.ClientTimeout(total=3.0)) as resp:
                if resp.status == 200:
                    self.status["objectstore"] = "ok"
        except Exception:
            pass

    # ---------------- Broker (idempotent publish + 429 backpressure) ----------------

    async def broker_publish(
        self,
        topic: str,
        payload: Any,
        *,
        idempotency_key: str,
        max_attempts: int = 6,
        fail_fast_on_429: bool = False,
    ) -> dict[str, Any]:
        url = f"{self.broker_url}/topics/{quote(topic, safe=':')}/publish"
        headers = {"Idempotency-Key": idempotency_key}
        last_err: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                async with self.session.post(
                    url,
                    json={"payload": payload},
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=5.0),
                ) as resp:
                    if resp.status in (200, 201):
                        self.status["broker"] = "ok"
                        return await resp.json()
                    if resp.status == 429:
                        self.errors["broker"] += 1
                        ra_raw = resp.headers.get("Retry-After", "1")
                        try:
                            retry_after = max(1, int(float(ra_raw)))
                        except Exception:
                            retry_after = 1
                        self.broker_retry_after = retry_after
                        self.broker_throttled_until = time.monotonic() + retry_after
                        if fail_fast_on_429:
                            raise BrokerThrottledError(retry_after)
                        await asyncio.sleep(min(float(retry_after), 1.5))
                        last_err = BrokerThrottledError(retry_after)
                        continue
                    if resp.status in (500, 502, 503, 504):
                        self.errors["broker"] += 1
                        last_err = DownstreamError(f"Broker publish {resp.status}")
                    else:
                        body = await resp.text()
                        raise DownstreamError(f"Broker publish failed {resp.status}: {body[:200]}")
            except BrokerThrottledError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.errors["broker"] += 1
                last_err = exc

            backoff = min(1.5, 0.1 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.05)
            await asyncio.sleep(backoff)

        self.status["broker"] = "down"
        raise DownstreamError(f"Broker publish exhausted retries for {topic}: {last_err}")
