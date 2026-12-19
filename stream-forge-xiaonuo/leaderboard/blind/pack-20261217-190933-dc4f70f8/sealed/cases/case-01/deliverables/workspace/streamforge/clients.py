# -*- coding: utf-8 -*-
"""下游官方中间件异步 HTTP 客户端（Broker / Cache / ObjectStore），含退避重试、写超时哈希核验与缓存快速降级自愈。"""
from __future__ import annotations

import asyncio
import hashlib
import random
import time
from typing import Any
from urllib.parse import quote

import aiohttp


class BrokerBackpressureError(Exception):
    """下游 Broker 返回 429 限流拥塞。"""

    def __init__(self, retry_after: int = 1, message: str = "Broker queue backpressure") -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class BrokerUnavailableError(Exception):
    """下游 Broker 暂时不可用。"""

    def __init__(self, retry_after: int = 2, message: str = "Broker temporarily unavailable") -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


def _parse_retry_after(raw: str | None, default: int = 1) -> int:
    if not raw:
        return default
    try:
        v = int(float(raw.strip()))
        return max(1, v)
    except Exception:
        return default


def _backoff_delay(attempt: int, base: float = 0.1, cap: float = 2.0) -> float:
    raw = min(cap, base * (2 ** min(attempt, 6)))
    return raw + random.uniform(0.0, min(0.15, raw * 0.3))


class BrokerClient:
    """官方只读队列代理 Broker 异步客户端。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self.base_url = base_url.rstrip("/")
        self._session = session
        self.status: str = "ok"
        self.errors: int = 0

    async def health_check(self, timeout_sec: float = 0.4) -> bool:
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec, sock_connect=min(0.25, timeout_sec))
            async with self._session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                if resp.status == 200:
                    self.status = "ok"
                    return True
        except Exception:
            pass
        self.status = "down"
        return False

    async def publish(
        self,
        topic: str,
        payload: Any,
        *,
        idempotency_key: str | None = None,
        propagate_429: bool = False,
        max_attempts: int = 15,
    ) -> dict[str, Any]:
        encoded_topic = quote(topic, safe=":-_.")
        url = f"{self.base_url}/topics/{encoded_topic}/publish"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        body = {"payload": payload}
        attempts = 4 if propagate_429 else max_attempts
        timeout = aiohttp.ClientTimeout(
            total=2.0 if propagate_429 else 5.0,
            sock_connect=1.0,
            sock_read=2.0 if propagate_429 else 4.0,
        )

        last_err: Exception | None = None
        for attempt in range(attempts):
            try:
                async with self._session.post(url, json=body, headers=headers, timeout=timeout) as resp:
                    if resp.status in (200, 201):
                        self.status = "ok"
                        try:
                            return await resp.json()
                        except Exception:
                            return {"ok": True}
                    if resp.status == 429:
                        ra = _parse_retry_after(resp.headers.get("Retry-After"), default=1)
                        if propagate_429:
                            raise BrokerBackpressureError(retry_after=ra)
                        self.errors += 1
                        await asyncio.sleep(min(float(ra), 1.5) + random.uniform(0.02, 0.12))
                        continue
                    if resp.status in (500, 502, 503, 504):
                        self.errors += 1
                        last_err = RuntimeError(f"Broker HTTP {resp.status}")
                        if attempt + 1 < attempts:
                            await asyncio.sleep(_backoff_delay(attempt, base=0.08, cap=1.5))
                            continue
                        self.status = "down"
                        if propagate_429:
                            raise BrokerUnavailableError(retry_after=2, message=str(last_err))
                        raise last_err
                    txt = await resp.text()
                    raise RuntimeError(f"Broker publish failed ({resp.status}): {txt[:200]}")
            except BrokerBackpressureError:
                raise
            except BrokerUnavailableError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.errors += 1
                last_err = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(_backoff_delay(attempt, base=0.08, cap=1.5))
                    continue
                self.status = "down"
                if propagate_429:
                    raise BrokerUnavailableError(retry_after=2, message=str(exc)) from exc
                raise

        if propagate_429:
            raise BrokerUnavailableError(retry_after=2, message=str(last_err or "Broker failed"))
        raise RuntimeError(f"Broker publish exhausted retries: {last_err}")

    async def consume_and_ack(self, topic: str, limit: int = 32) -> int:
        """消费并确认指定 topic 的调度消息，保持 Broker 队列深度健康。"""
        encoded_topic = quote(topic, safe=":-_.")
        timeout = aiohttp.ClientTimeout(total=2.0, sock_connect=0.8)
        try:
            async with self._session.post(
                f"{self.base_url}/topics/{encoded_topic}/consume",
                params={"limit": str(limit)},
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    return 0
                data = await resp.json()
            msgs = data.get("messages") or []
            msg_ids = [m["msg_id"] for m in msgs if isinstance(m, dict) and "msg_id" in m]
            if not msg_ids:
                return 0
            async with self._session.post(
                f"{self.base_url}/topics/{encoded_topic}/ack",
                json={"msg_ids": msg_ids},
                timeout=timeout,
            ) as ack_resp:
                if ack_resp.status == 200:
                    self.status = "ok"
                    return len(msg_ids)
        except Exception:
            pass
        return 0


class CacheClient:
    """官方只读缓存服务 Cache 客户端：短超时、快速熔断降级与即时探测自愈。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession, cooldown_sec: float = 0.6) -> None:
        self.base_url = base_url.rstrip("/")
        self._session = session
        self.status: str = "ok"
        self.errors: int = 0
        self._cooldown_sec = cooldown_sec
        self._circuit_open_until: float = 0.0

    @property
    def is_degraded(self) -> bool:
        return self.status != "ok"

    def _trip(self) -> None:
        self.errors += 1
        self.status = "down"
        self._circuit_open_until = time.monotonic() + self._cooldown_sec

    def _mark_ok(self) -> None:
        self.status = "ok"
        self._circuit_open_until = 0.0

    async def health_check(self, timeout_sec: float = 0.35) -> bool:
        """实时探测 Cache 健康态并立即刷新熔断状态，实现恢复秒级自愈。"""
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec, sock_connect=min(0.2, timeout_sec))
            async with self._session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                if resp.status == 200:
                    self._mark_ok()
                    return True
        except Exception:
            pass
        self.status = "down"
        self._circuit_open_until = time.monotonic() + self._cooldown_sec
        return False

    async def get_json(self, key: str) -> tuple[bool, Any | None, bool]:
        """返回 (hit, value, degraded_cache)。"""
        if time.monotonic() < self._circuit_open_until:
            return False, None, True
        encoded_key = quote(key, safe=":-_.")
        timeout = aiohttp.ClientTimeout(total=0.35, sock_connect=0.2, sock_read=0.25)
        try:
            async with self._session.get(f"{self.base_url}/kv/{encoded_key}", timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    self._mark_ok()
                    return True, data.get("value"), False
                if resp.status == 404:
                    self._mark_ok()
                    return False, None, False
                self._trip()
                return False, None, True
        except Exception:
            self._trip()
            return False, None, True

    async def put_json(self, key: str, value: Any, ttl_sec: int = 60) -> bool:
        """写入缓存，返回 degraded_cache 布尔值。"""
        if time.monotonic() < self._circuit_open_until:
            return True
        encoded_key = quote(key, safe=":-_.")
        timeout = aiohttp.ClientTimeout(total=0.35, sock_connect=0.2, sock_read=0.25)
        try:
            async with self._session.put(
                f"{self.base_url}/kv/{encoded_key}",
                json={"value": value, "ttl_sec": ttl_sec},
                timeout=timeout,
            ) as resp:
                if resp.status in (200, 201):
                    self._mark_ok()
                    return False
                self._trip()
                return True
        except Exception:
            self._trip()
            return True


class ObjectStoreClient:
    """官方只读对象存储 ObjectStore 异步客户端：退避重试、内容绑定幂等键与 504/超时内容哈希核验。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession) -> None:
        self.base_url = base_url.rstrip("/")
        self._session = session
        self.status: str = "ok"
        self.errors: int = 0

    def _object_url(self, bucket: str, key: str) -> str:
        return f"{self.base_url}/buckets/{quote(bucket, safe='')}/objects/{quote(key, safe='/')}"

    async def health_check(self, timeout_sec: float = 0.4) -> bool:
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec, sock_connect=min(0.25, timeout_sec))
            async with self._session.get(f"{self.base_url}/health", timeout=timeout) as resp:
                if resp.status == 200:
                    self.status = "ok"
                    return True
        except Exception:
            pass
        self.status = "down"
        return False

    async def verify_object_sha256(self, bucket: str, key: str, expected_sha256: str) -> bool:
        """在 504/超时未知回执后流式读回远端对象并严格比对 SHA-256，防止覆盖写同长度旧值误判。"""
        url = self._object_url(bucket, key)
        timeout = aiohttp.ClientTimeout(total=5.0, sock_connect=1.5, sock_read=4.0)
        try:
            async with self._session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    return False
                hasher = hashlib.sha256()
                async for chunk in resp.content.iter_chunked(65536):
                    if chunk:
                        hasher.update(chunk)
                return hasher.hexdigest() == expected_sha256
        except Exception:
            return False

    async def put_object(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_sha256: str | None = None,
        idempotency_key: str | None = None,
        content_type: str = "application/x-ndjson",
        max_attempts: int = 16,
    ) -> dict[str, Any]:
        sha_hex = content_sha256 or hashlib.sha256(data).hexdigest()
        idem = idempotency_key or f"sf:{bucket}:{key}:{sha_hex[:20]}"
        url = self._object_url(bucket, key)
        headers = {
            "Idempotency-Key": idem,
            "Content-Type": content_type,
        }
        timeout = aiohttp.ClientTimeout(total=6.0, sock_connect=1.5, sock_read=5.0)
        last_err: Exception | None = None

        for attempt in range(max_attempts):
            try:
                async with self._session.put(url, data=data, headers=headers, timeout=timeout) as resp:
                    if resp.status in (200, 201):
                        self.status = "ok"
                        try:
                            return await resp.json()
                        except Exception:
                            return {"bucket": bucket, "key": key, "size": len(data)}
                    if resp.status == 504:
                        # 写超时未知回执：先流式核验远端内容 SHA-256，仅内容完全一致才认定落盘成功
                        self.errors += 1
                        if await self.verify_object_sha256(bucket, key, sha_hex):
                            self.status = "ok"
                            return {"bucket": bucket, "key": key, "size": len(data), "verified": True}
                        last_err = RuntimeError("ObjectStore 504 and content not landed")
                        if attempt + 1 < max_attempts:
                            await asyncio.sleep(_backoff_delay(attempt, base=0.1, cap=2.0))
                            continue
                        self.status = "down"
                        raise last_err
                    if resp.status in (429, 500, 502, 503):
                        self.errors += 1
                        last_err = RuntimeError(f"ObjectStore HTTP {resp.status}")
                        ra = _parse_retry_after(resp.headers.get("Retry-After"), default=0) if resp.status == 429 else 0
                        delay = min(float(ra), 2.0) if ra > 0 else _backoff_delay(attempt, base=0.1, cap=2.0)
                        if attempt + 1 < max_attempts:
                            await asyncio.sleep(delay)
                            continue
                        self.status = "down"
                        raise last_err
                    txt = await resp.text()
                    raise RuntimeError(f"ObjectStore PUT failed ({resp.status}): {txt[:200]}")
            except (asyncio.TimeoutError, aiohttp.ServerTimeoutError, aiohttp.ClientError) as exc:
                self.errors += 1
                last_err = exc
                if await self.verify_object_sha256(bucket, key, sha_hex):
                    self.status = "ok"
                    return {"bucket": bucket, "key": key, "size": len(data), "verified": True}
                if attempt + 1 < max_attempts:
                    await asyncio.sleep(_backoff_delay(attempt, base=0.1, cap=2.0))
                    continue
                self.status = "down"
                raise

        raise RuntimeError(f"ObjectStore PUT exhausted retries for {key}: {last_err}")
