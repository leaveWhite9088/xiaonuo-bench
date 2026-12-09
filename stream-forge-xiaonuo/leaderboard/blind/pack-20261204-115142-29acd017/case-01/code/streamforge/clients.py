# -*- coding: utf-8 -*-
"""官方只读组件异步客户端层（streamforge.clients）。

对接 Broker / Cache / ObjectStore：
- ObjectStore：基于内容 SHA-256 绑定 Idempotency-Key，遇超时/504 未知回执时通过流式 GET 校验精确 SHA-256 与长度，彻底规避覆写旧值误判
- Broker：支持作业提交路径背压 429 透传（附合法正整数 Retry-After），后台 DLQ 发布具备幂等退避重试
- Cache：短超时（0.35s）+ 单飞半开探测熔断器，故障时零阻塞快速降级，恢复后秒级自动自愈
"""
from __future__ import annotations

import asyncio
import hashlib
import random
import time
from typing import Any
from urllib.parse import quote

import aiohttp


class BackpressureError(Exception):
    """下游 Broker 返回 429 限流拥塞时抛出。"""

    def __init__(self, message: str, retry_after: int = 1) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class DownstreamError(Exception):
    """下游组件在重试耗尽后仍不可用时抛出。"""

    def __init__(self, message: str, status_code: int = 503, retry_after: int = 1) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = max(1, int(retry_after))


def _parse_retry_after(header_val: str | None, default: int = 1) -> int:
    if not header_val:
        return default
    try:
        v = int(float(header_val.strip()))
        return max(1, v)
    except Exception:
        return default


class BrokerClient:
    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self.base_url = base_url.rstrip("/")
        self._session = session
        self.status: str = "ok"
        self.errors: int = 0

    async def health(self, timeout_sec: float = 1.0) -> bool:
        try:
            async with self._session.get(
                f"{self.base_url}/health",
                timeout=aiohttp.ClientTimeout(total=timeout_sec),
            ) as resp:
                ok = resp.status == 200
                self.status = "ok" if ok else "down"
                if not ok:
                    self.errors += 1
                return ok
        except Exception:
            self.status = "down"
            self.errors += 1
            return False

    async def publish(
        self,
        topic: str,
        payload: Any,
        *,
        idempotency_key: str,
        propagate_429: bool = False,
        max_retries: int = 8,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/topics/{quote(topic, safe='')}/publish"
        headers = {"Idempotency-Key": idempotency_key}
        body = {"payload": payload}

        attempts = 3 if propagate_429 else max_retries
        last_err: Exception | None = None

        for attempt in range(attempts):
            try:
                async with self._session.post(
                    url,
                    json=body,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=5.0),
                ) as resp:
                    if resp.status in (200, 201):
                        self.status = "ok"
                        return await resp.json()

                    if resp.status == 429:
                        retry_after = _parse_retry_after(resp.headers.get("Retry-After"), default=1)
                        self.errors += 1
                        if propagate_429:
                            raise BackpressureError(
                                f"Broker topic '{topic}' congested (429)",
                                retry_after=retry_after,
                            )
                        await asyncio.sleep(min(float(retry_after), 1.5))
                        continue

                    if resp.status in (500, 502, 503, 504):
                        self.errors += 1
                        self.status = "down"
                        last_err = DownstreamError(
                            f"Broker transient HTTP {resp.status}",
                            status_code=503,
                            retry_after=1,
                        )
                    else:
                        txt = await resp.text()
                        self.errors += 1
                        raise DownstreamError(f"Broker HTTP {resp.status}: {txt[:200]}", status_code=502)
            except BackpressureError:
                raise
            except DownstreamError as exc:
                last_err = exc
                if exc.status_code == 502:
                    raise
            except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                self.errors += 1
                self.status = "down"
                last_err = exc

            if attempt + 1 < attempts:
                delay = min(0.1 * (2**attempt), 2.0) + random.uniform(0.0, 0.05)
                await asyncio.sleep(delay)

        raise DownstreamError(f"Broker publish failed after {attempts} attempts: {last_err}", status_code=503, retry_after=1)

    async def consume(self, topic: str, limit: int = 10) -> dict[str, Any]:
        url = f"{self.base_url}/topics/{quote(topic, safe='')}/consume?limit={int(limit)}"
        async with self._session.post(url, timeout=aiohttp.ClientTimeout(total=3.0)) as resp:
            if resp.status == 200:
                self.status = "ok"
                return await resp.json()
            self.errors += 1
            return {"topic": topic, "messages": [], "remaining": 0}

    async def ack(self, topic: str, msg_ids: list[str]) -> dict[str, Any]:
        if not msg_ids:
            return {"acked": 0, "remaining": 0}
        url = f"{self.base_url}/topics/{quote(topic, safe='')}/ack"
        async with self._session.post(
            url,
            json={"msg_ids": msg_ids},
            timeout=aiohttp.ClientTimeout(total=3.0),
        ) as resp:
            if resp.status == 200:
                self.status = "ok"
                return await resp.json()
            self.errors += 1
            return {"acked": 0, "remaining": 0}


class CacheClient:
    """带短超时熔断与单飞半开自愈探测的缓存客户端。"""

    def __init__(
        self,
        base_url: str,
        session: aiohttp.ClientSession,
        *,
        timeout_sec: float = 0.35,
        cooldown_sec: float = 0.5,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._session = session
        self.timeout_sec = timeout_sec
        self.cooldown_sec = cooldown_sec

        self.status: str = "ok"
        self.errors: int = 0
        self._next_probe_at: float = 0.0
        self._probing: bool = False

    def _trip(self) -> None:
        self.status = "down"
        self.errors += 1
        self._next_probe_at = time.monotonic() + self.cooldown_sec

    def _heal(self) -> None:
        self.status = "ok"
        self._next_probe_at = 0.0

    async def health(self) -> bool:
        try:
            async with self._session.get(
                f"{self.base_url}/health",
                timeout=aiohttp.ClientTimeout(total=self.timeout_sec),
            ) as resp:
                if resp.status == 200:
                    self._heal()
                    return True
                self._trip()
                return False
        except Exception:
            self._trip()
            return False

    async def get_json(self, key: str) -> tuple[bool, Any, bool]:
        """返回 (hit, value, degraded)。"""
        now = time.monotonic()
        is_half_open = False
        if self.status == "down":
            if now < self._next_probe_at or self._probing:
                return False, None, True
            self._probing = True
            is_half_open = True

        try:
            url = f"{self.base_url}/kv/{quote(key, safe='')}"
            async with self._session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=self.timeout_sec),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    self._heal()
                    return True, data.get("value"), False
                if resp.status == 404:
                    self._heal()
                    return False, None, False
                self._trip()
                return False, None, True
        except Exception:
            self._trip()
            return False, None, True
        finally:
            if is_half_open:
                self._probing = False

    async def put_json(self, key: str, value: Any, ttl_sec: int = 60) -> bool:
        if self.status == "down":
            return False
        try:
            url = f"{self.base_url}/kv/{quote(key, safe='')}"
            async with self._session.put(
                url,
                json={"value": value, "ttl_sec": ttl_sec},
                timeout=aiohttp.ClientTimeout(total=self.timeout_sec),
            ) as resp:
                if resp.status == 200:
                    self._heal()
                    return True
                self._trip()
                return False
        except Exception:
            self._trip()
            return False

    async def delete(self, key: str) -> None:
        if self.status == "down":
            return
        try:
            url = f"{self.base_url}/kv/{quote(key, safe='')}"
            async with self._session.delete(
                url,
                timeout=aiohttp.ClientTimeout(total=self.timeout_sec),
            ) as resp:
                if resp.status >= 500:
                    self._trip()
        except Exception:
            self._trip()


class ObjectStoreClient:
    """支持内容哈希 Idempotency-Key 与 504/超时未知回执精确内容哈希核验的对象存储客户端。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self.base_url = base_url.rstrip("/")
        self._session = session
        self.status: str = "ok"
        self.errors: int = 0

    def _object_url(self, bucket: str, key: str) -> str:
        return f"{self.base_url}/buckets/{quote(bucket, safe='')}/objects/{quote(key, safe='/')}"

    async def health(self, timeout_sec: float = 1.0) -> bool:
        try:
            async with self._session.get(
                f"{self.base_url}/health",
                timeout=aiohttp.ClientTimeout(total=timeout_sec),
            ) as resp:
                ok = resp.status == 200
                self.status = "ok" if ok else "down"
                if not ok:
                    self.errors += 1
                return ok
        except Exception:
            self.status = "down"
            self.errors += 1
            return False

    async def _verify_object_exact_sha256(
        self,
        bucket: str,
        key: str,
        *,
        expected_sha256: str,
        expected_len: int,
    ) -> bool:
        """流式回读对象并校验精确字节长度与 SHA-256，确保覆盖写 504 场景下不会误判旧版本。"""
        url = self._object_url(bucket, key)
        try:
            async with self._session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=8.0),
            ) as resp:
                if resp.status != 200:
                    return False
                hasher = hashlib.sha256()
                total_len = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total_len += len(chunk)
                    if total_len > expected_len:
                        return False
                    hasher.update(chunk)
                return total_len == expected_len and hasher.hexdigest() == expected_sha256
        except Exception:
            return False

    async def put_object(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        expected_sha256: str | None = None,
        idempotency_key: str | None = None,
        max_retries: int = 12,
    ) -> dict[str, Any]:
        sha256 = expected_sha256 or hashlib.sha256(data).hexdigest()
        idem = idempotency_key or f"put:{bucket}:{key}:{sha256[:24]}"
        url = self._object_url(bucket, key)
        headers = {
            "Idempotency-Key": idem,
            "Content-Type": "application/octet-stream",
        }
        last_err: Exception | None = None

        for attempt in range(max_retries):
            unknown_receipt = False
            try:
                async with self._session.put(
                    url,
                    data=data,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=10.0),
                ) as resp:
                    if resp.status in (200, 201):
                        self.status = "ok"
                        return await resp.json()
                    if resp.status == 504:
                        self.errors += 1
                        unknown_receipt = True
                        last_err = DownstreamError("ObjectStore 504 Gateway Timeout", status_code=504)
                    elif resp.status in (429, 500, 502, 503):
                        self.errors += 1
                        self.status = "down"
                        last_err = DownstreamError(f"ObjectStore transient HTTP {resp.status}", status_code=resp.status)
                    else:
                        txt = await resp.text()
                        self.errors += 1
                        raise DownstreamError(f"ObjectStore HTTP {resp.status}: {txt[:200]}", status_code=resp.status)
            except (asyncio.TimeoutError, aiohttp.ServerTimeoutError) as exc:
                self.errors += 1
                unknown_receipt = True
                last_err = exc
            except aiohttp.ClientError as exc:
                self.errors += 1
                self.status = "down"
                # 连接中途重置也可能是未知回执，同样允许做哈希校验
                unknown_receipt = True
                last_err = exc

            if unknown_receipt:
                verified = await self._verify_object_exact_sha256(
                    bucket,
                    key,
                    expected_sha256=sha256,
                    expected_len=len(data),
                )
                if verified:
                    self.status = "ok"
                    return {"bucket": bucket, "key": key, "size": len(data), "etag": sha256, "verified": True}

            if attempt + 1 < max_retries:
                delay = min(0.12 * (2**attempt), 2.5) + random.uniform(0.0, 0.06)
                await asyncio.sleep(delay)

        raise DownstreamError(
            f"ObjectStore PUT {bucket}/{key} failed after {max_retries} attempts: {last_err}",
            status_code=503,
        )
