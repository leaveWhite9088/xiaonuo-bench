# -*- coding: utf-8 -*-
"""官方只读中间件组件（Broker / Cache / ObjectStore）异步 HTTP 客户端。"""
from __future__ import annotations

import asyncio
import hashlib
import time
from typing import Any
from urllib.parse import quote

import aiohttp


class BrokerBackpressureError(Exception):
    def __init__(self, retry_after: int = 1, message: str = "broker rate limited"):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class ComponentError(Exception):
    def __init__(self, component: str, status: int | None, message: str):
        super().__init__(f"{component} error (status={status}): {message}")
        self.component = component
        self.status = status


def _parse_retry_after(header_val: str | None, default: int = 1) -> int:
    if not header_val:
        return default
    try:
        v = int(float(header_val.strip()))
        return max(1, v)
    except Exception:
        return default


def _quote_key(key: str) -> str:
    return quote(key, safe="/")


class ComponentClients:
    """统一管理对 Broker / Cache / ObjectStore 的连接池与健康/错误状态。"""

    def __init__(
        self,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
    ) -> None:
        self.broker_url = broker_url.rstrip("/")
        self.cache_url = cache_url.rstrip("/")
        self.objectstore_url = objectstore_url.rstrip("/")
        self._session: aiohttp.ClientSession | None = None

        self.component_errors: dict[str, int] = {
            "broker": 0,
            "cache": 0,
            "objectstore": 0,
        }
        self.component_status: dict[str, str] = {
            "broker": "ok",
            "cache": "ok",
            "objectstore": "ok",
        }
        # Cache 轻量熔断控制：故障时短暂跳过请求避免拖慢热路径，到期自动探测恢复
        self._cache_down_until: float = 0.0
        self._cache_fail_streak: int = 0

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=64, limit_per_host=32, ttl_dns_cache=60)
            self._session = aiohttp.ClientSession(connector=connector)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            raise RuntimeError("ComponentClients session not started")
        return self._session

    async def _check_health(self, name: str, base_url: str, timeout_sec: float) -> str:
        try:
            async with self.session.get(
                f"{base_url}/health",
                timeout=aiohttp.ClientTimeout(total=timeout_sec),
            ) as resp:
                if resp.status == 200:
                    self.component_status[name] = "ok"
                    if name == "cache":
                        self._cache_fail_streak = 0
                        self._cache_down_until = 0.0
                    return "ok"
                self.component_status[name] = "down"
                self.component_errors[name] += 1
                return "down"
        except Exception:
            self.component_status[name] = "down"
            self.component_errors[name] += 1
            return "down"

    async def check_all_health(self) -> dict[str, str]:
        broker, cache, os_st = await asyncio.gather(
            self._check_health("broker", self.broker_url, 1.0),
            self._check_health("cache", self.cache_url, 0.4),
            self._check_health("objectstore", self.objectstore_url, 1.0),
        )
        return {"broker": broker, "cache": cache, "objectstore": os_st}

    # -------------------- Broker --------------------

    async def broker_publish(
        self,
        topic: str,
        payload: Any,
        idempotency_key: str,
        *,
        max_retries: int = 4,
        propagate_backpressure: bool = False,
    ) -> dict[str, Any]:
        url = f"{self.broker_url}/topics/{quote(topic, safe=':')}/publish"
        headers = {"Idempotency-Key": idempotency_key}
        body = {"payload": payload}

        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                async with self.session.post(
                    url,
                    json=body,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=5.0),
                ) as resp:
                    if resp.status in (200, 201):
                        self.component_status["broker"] = "ok"
                        return await resp.json()
                    if resp.status == 429:
                        retry_after = _parse_retry_after(resp.headers.get("Retry-After"), default=1)
                        self.component_errors["broker"] += 1
                        if propagate_backpressure:
                            raise BrokerBackpressureError(retry_after=retry_after)
                        if attempt < max_retries:
                            await asyncio.sleep(min(2.0, 0.15 * (2**attempt) + 0.05 * retry_after))
                            continue
                        raise BrokerBackpressureError(retry_after=retry_after)
                    if resp.status in (500, 502, 503, 504):
                        self.component_errors["broker"] += 1
                        txt = await resp.text()
                        last_exc = ComponentError("broker", resp.status, txt[:200])
                        if attempt < max_retries:
                            await asyncio.sleep(min(2.0, 0.1 * (2**attempt)))
                            continue
                        self.component_status["broker"] = "down"
                        raise last_exc
                    txt = await resp.text()
                    self.component_errors["broker"] += 1
                    raise ComponentError("broker", resp.status, txt[:200])
            except BrokerBackpressureError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.component_errors["broker"] += 1
                last_exc = exc
                if attempt < max_retries:
                    await asyncio.sleep(min(2.0, 0.1 * (2**attempt)))
                    continue
                self.component_status["broker"] = "down"
                raise ComponentError("broker", None, str(exc)) from exc
        raise ComponentError("broker", None, str(last_exc or "unknown broker error"))

    # -------------------- Cache --------------------

    def _mark_cache_success(self) -> None:
        self._cache_fail_streak = 0
        self._cache_down_until = 0.0
        self.component_status["cache"] = "ok"

    def _mark_cache_failure(self) -> None:
        self._cache_fail_streak += 1
        self.component_errors["cache"] += 1
        self.component_status["cache"] = "down"
        # 短暂熔断，允许很快恢复自愈
        self._cache_down_until = time.monotonic() + min(1.0, 0.2 * self._cache_fail_streak)

    async def cache_get(self, key: str) -> tuple[bool, Any, bool]:
        """返回 (hit, value, degraded)。"""
        now = time.monotonic()
        if now < self._cache_down_until:
            return False, None, True
        url = f"{self.cache_url}/kv/{_quote_key(key)}"
        try:
            async with self.session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=0.35),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    self._mark_cache_success()
                    return True, data.get("value"), False
                if resp.status == 404:
                    self._mark_cache_success()
                    return False, None, False
                self._mark_cache_failure()
                return False, None, True
        except Exception:
            self._mark_cache_failure()
            return False, None, True

    async def cache_put(self, key: str, value: Any, ttl_sec: int = 60) -> bool:
        """返回 degraded（True 表示写入失败/降级）。"""
        now = time.monotonic()
        if now < self._cache_down_until:
            return True
        url = f"{self.cache_url}/kv/{_quote_key(key)}"
        try:
            async with self.session.put(
                url,
                json={"value": value, "ttl_sec": ttl_sec},
                timeout=aiohttp.ClientTimeout(total=0.35),
            ) as resp:
                if resp.status == 200:
                    self._mark_cache_success()
                    return False
                self._mark_cache_failure()
                return True
        except Exception:
            self._mark_cache_failure()
            return True

    async def cache_delete(self, key: str) -> None:
        url = f"{self.cache_url}/kv/{_quote_key(key)}"
        try:
            async with self.session.delete(
                url,
                timeout=aiohttp.ClientTimeout(total=0.3),
            ) as resp:
                if resp.status in (200, 404):
                    self._mark_cache_success()
                else:
                    self._mark_cache_failure()
        except Exception:
            self._mark_cache_failure()

    # -------------------- ObjectStore --------------------

    async def objectstore_put(
        self,
        bucket: str,
        key: str,
        data: bytes,
        idempotency_key: str,
        *,
        content_type: str = "application/x-ndjson",
        max_retries: int = 5,
    ) -> dict[str, Any]:
        url = f"{self.objectstore_url}/buckets/{quote(bucket, safe='')}/objects/{_quote_key(key)}"
        expected_sha256 = hashlib.sha256(data).hexdigest()
        headers = {
            "Idempotency-Key": idempotency_key,
            "Content-Type": content_type,
        }

        last_exc: Exception | None = None
        ambiguous_write = False
        for attempt in range(max_retries + 1):
            if ambiguous_write:
                # 504/超时等不确定结果后，先回读并校验完整内容 SHA-256 哈希，绝不盲目信任长度
                existing = await self.objectstore_get_bytes(bucket, key)
                if existing is not None:
                    actual_sha256 = hashlib.sha256(existing).hexdigest()
                    if actual_sha256 == expected_sha256:
                        self.component_status["objectstore"] = "ok"
                        return {
                            "bucket": bucket,
                            "key": key,
                            "size": len(data),
                            "etag": expected_sha256,
                            "verified_after_ambiguous": True,
                        }
                ambiguous_write = False

            try:
                async with self.session.put(
                    url,
                    data=data,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=8.0),
                ) as resp:
                    if resp.status in (200, 201):
                        self.component_status["objectstore"] = "ok"
                        try:
                            return await resp.json()
                        except Exception:
                            return {"bucket": bucket, "key": key, "size": len(data)}
                    if resp.status in (500, 502, 503, 504):
                        self.component_errors["objectstore"] += 1
                        txt = await resp.text()
                        last_exc = ComponentError("objectstore", resp.status, txt[:200])
                        if resp.status == 504:
                            ambiguous_write = True
                        if attempt < max_retries:
                            await asyncio.sleep(min(2.0, 0.1 * (2**attempt)))
                            continue
                        self.component_status["objectstore"] = "down"
                        raise last_exc
                    txt = await resp.text()
                    self.component_errors["objectstore"] += 1
                    raise ComponentError("objectstore", resp.status, txt[:200])
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.component_errors["objectstore"] += 1
                last_exc = exc
                ambiguous_write = True
                if attempt < max_retries:
                    await asyncio.sleep(min(2.0, 0.1 * (2**attempt)))
                    continue
                self.component_status["objectstore"] = "down"
                raise ComponentError("objectstore", None, str(exc)) from exc
        raise ComponentError("objectstore", None, str(last_exc or "unknown objectstore error"))

    async def objectstore_get_bytes(self, bucket: str, key: str) -> bytes | None:
        url = f"{self.objectstore_url}/buckets/{quote(bucket, safe='')}/objects/{_quote_key(key)}"
        try:
            async with self.session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=5.0),
            ) as resp:
                if resp.status == 200:
                    self.component_status["objectstore"] = "ok"
                    return await resp.read()
                if resp.status == 404:
                    self.component_status["objectstore"] = "ok"
                    return None
                return None
        except Exception:
            return None

    async def objectstore_list(self, bucket: str, prefix: str = "", limit: int = 200, offset: int = 0) -> dict[str, Any]:
        url = f"{self.objectstore_url}/buckets/{quote(bucket, safe='')}/objects"
        params = {"prefix": prefix, "limit": str(limit), "offset": str(offset)}
        async with self.session.get(
            url,
            params=params,
            timeout=aiohttp.ClientTimeout(total=8.0),
        ) as resp:
            if resp.status == 200:
                self.component_status["objectstore"] = "ok"
                return await resp.json()
            txt = await resp.text()
            raise ComponentError("objectstore", resp.status, txt[:200])
