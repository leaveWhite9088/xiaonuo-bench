# -*- coding: utf-8 -*-
"""官方只读组件（Broker / Cache / ObjectStore）异步客户端，含退避重试、写超时哈希校验与缓存降级自愈。"""
from __future__ import annotations

import asyncio
import hashlib
import random
import time
from typing import Any
from urllib.parse import quote

import aiohttp


def _parse_retry_after(raw: str | None, default: int = 1) -> int:
    if not raw:
        return default
    try:
        val = int(float(raw.strip()))
        return max(1, val)
    except Exception:
        return default


def _quote_key(key: str) -> str:
    return quote(key, safe="/")


class BrokerCongestionError(Exception):
    """下游 Broker 返回 429 限流拥塞或不可用。"""

    def __init__(self, status: int, retry_after: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = max(1, int(retry_after))


class DownstreamError(Exception):
    """下游重试耗尽后仍失败。"""


class ComponentClients:
    """管理三大只读组件异步连接池、健康状态、错误计数及 Cache 熔断降级。"""

    def __init__(
        self,
        *,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
        bucket: str,
    ) -> None:
        self.broker_url = broker_url.rstrip("/")
        self.cache_url = cache_url.rstrip("/")
        self.objectstore_url = objectstore_url.rstrip("/")
        self.bucket = bucket

        self._session: aiohttp.ClientSession | None = None
        self._cache_session: aiohttp.ClientSession | None = None

        self.component_status: dict[str, str] = {
            "broker": "ok",
            "cache": "ok",
            "objectstore": "ok",
        }
        self.component_errors: dict[str, int] = {
            "broker": 0,
            "cache": 0,
            "objectstore": 0,
        }
        # Cache 轻量熔断器：故障/超时后短开路，避免并发请求阻塞堆积，0.5s 后自动半开探测自愈
        self._cache_open_until: float = 0.0
        self._cache_cooldown_sec: float = 0.5
        self._cache_probe_lock = asyncio.Lock()

        # Broker 拥塞窗口
        self._broker_congested_until: float = 0.0
        self._broker_retry_after: int = 1

    async def start(self) -> None:
        connector = aiohttp.TCPConnector(limit=64, limit_per_host=32, ttl_dns_cache=60)
        self._session = aiohttp.ClientSession(connector=connector)
        cache_connector = aiohttp.TCPConnector(limit=32, limit_per_host=16, ttl_dns_cache=60)
        self._cache_session = aiohttp.ClientSession(
            connector=cache_connector,
            timeout=aiohttp.ClientTimeout(total=0.35, sock_connect=0.2, sock_read=0.3),
        )

    async def close(self) -> None:
        if self._cache_session is not None:
            await self._cache_session.close()
            self._cache_session = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _record_ok(self, comp: str) -> None:
        self.component_status[comp] = "ok"
        if comp == "cache":
            self._cache_open_until = 0.0

    def _record_err(self, comp: str) -> None:
        self.component_errors[comp] += 1
        self.component_status[comp] = "down"
        if comp == "cache":
            self._cache_open_until = time.monotonic() + self._cache_cooldown_sec

    @property
    def is_broker_congested(self) -> tuple[bool, int]:
        now = time.monotonic()
        if now < self._broker_congested_until:
            remain = max(1, int(round(self._broker_congested_until - now)))
            return True, max(self._broker_retry_after, remain)
        return False, 1

    def get_components_metrics(self) -> dict[str, dict[str, Any]]:
        return {
            name: {
                "status": self.component_status[name],
                "errors": self.component_errors[name],
            }
            for name in ("broker", "cache", "objectstore")
        }

    # ---------------- Health Checks ----------------

    async def _probe_health(self, comp: str, base_url: str, timeout_sec: float) -> str:
        session = self._cache_session if comp == "cache" else self._session
        assert session is not None
        try:
            async with session.get(
                f"{base_url}/health",
                timeout=aiohttp.ClientTimeout(total=timeout_sec, sock_connect=min(0.25, timeout_sec)),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict) and data.get("status") == "ok":
                        self._record_ok(comp)
                        return "ok"
                self._record_err(comp)
                return "down"
        except Exception:
            self._record_err(comp)
            return "down"

    async def check_all_health(self) -> dict[str, str]:
        broker_s, cache_s, os_s = await asyncio.gather(
            self._probe_health("broker", self.broker_url, 1.0),
            self._probe_health("cache", self.cache_url, 0.35),
            self._probe_health("objectstore", self.objectstore_url, 1.0),
        )
        return {"broker": broker_s, "cache": cache_s, "objectstore": os_s}

    # ---------------- Cache (short-timeout fail-open) ----------------

    async def cache_get(self, key: str) -> tuple[bool, Any | None, bool]:
        """返回 (hit, value, degraded)。hit=False 且 degraded=False 表示正常未命中(404)。"""
        now = time.monotonic()
        if now < self._cache_open_until:
            return False, None, True

        assert self._cache_session is not None
        # 半开状态下只允许一次探测，防止雪崩
        is_half_open = self.component_status["cache"] == "down"
        if is_half_open:
            if self._cache_probe_lock.locked():
                return False, None, True
            async with self._cache_probe_lock:
                return await self._do_cache_get(key)
        return await self._do_cache_get(key)

    async def _do_cache_get(self, key: str) -> tuple[bool, Any | None, bool]:
        assert self._cache_session is not None
        url = f"{self.cache_url}/kv/{_quote_key(key)}"
        try:
            async with self._cache_session.get(url) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    self._record_ok("cache")
                    if isinstance(data, dict) and "value" in data:
                        return True, data["value"], False
                    return False, None, False
                if resp.status == 404:
                    self._record_ok("cache")
                    return False, None, False
                self._record_err("cache")
                return False, None, True
        except Exception:
            self._record_err("cache")
            return False, None, True

    async def cache_put(self, key: str, value: Any, ttl_sec: int = 60) -> bool:
        """写入缓存，返回是否成功（False 表示降级）。"""
        if time.monotonic() < self._cache_open_until:
            return False
        assert self._cache_session is not None
        url = f"{self.cache_url}/kv/{_quote_key(key)}"
        try:
            async with self._cache_session.put(url, json={"value": value, "ttl_sec": ttl_sec}) as resp:
                if resp.status in (200, 201, 204):
                    self._record_ok("cache")
                    return True
                self._record_err("cache")
                return False
        except Exception:
            self._record_err("cache")
            return False

    async def cache_delete(self, key: str) -> None:
        if time.monotonic() < self._cache_open_until:
            return
        assert self._cache_session is not None
        url = f"{self.cache_url}/kv/{_quote_key(key)}"
        try:
            async with self._cache_session.delete(url) as resp:
                if resp.status in (200, 204, 404):
                    self._record_ok("cache")
        except Exception:
            self._record_err("cache")

    # ---------------- ObjectStore (idempotent PUT + SHA256 verify on ambiguous receipt) ----------------

    async def _verify_object_digest(self, object_key: str, expected_size: int, expected_sha256: str) -> bool:
        """发生 504/超时/断连等未知写回执时，流式读取并逐字节校验长度与 SHA-256。"""
        assert self._session is not None
        url = f"{self.objectstore_url}/buckets/{quote(self.bucket, safe='')}/objects/{_quote_key(object_key)}"
        try:
            async with self._session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=8.0, sock_connect=2.0, sock_read=5.0),
            ) as resp:
                if resp.status != 200:
                    return False
                hasher = hashlib.sha256()
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > expected_size:
                        return False
                    hasher.update(chunk)
                return total == expected_size and hasher.hexdigest() == expected_sha256
        except Exception:
            return False

    async def objectstore_put_bytes(
        self,
        object_key: str,
        body: bytes,
        *,
        content_type: str = "application/x-ndjson",
        sha256: str | None = None,
        max_attempts: int = 8,
    ) -> None:
        """带内容哈希幂等键与未知回执内容哈希核验的可靠 PUT。"""
        assert self._session is not None
        digest = sha256 or hashlib.sha256(body).hexdigest()
        expected_size = len(body)
        idem_key = f"put:{self.bucket}:{object_key}:{digest}"
        url = f"{self.objectstore_url}/buckets/{quote(self.bucket, safe='')}/objects/{_quote_key(object_key)}"
        headers = {
            "Content-Type": content_type,
            "Idempotency-Key": idem_key,
        }

        last_err: str = ""
        for attempt in range(max_attempts):
            try:
                async with self._session.put(
                    url,
                    data=body,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=10.0, sock_connect=2.0, sock_read=8.0),
                ) as resp:
                    if resp.status in (200, 201):
                        self._record_ok("objectstore")
                        return
                    text = await resp.text()
                    if resp.status == 504:
                        # 网关超时属于未知写回执：必须拉取核验字节长度与 SHA-256（防覆盖写旧内容同长误判）
                        if await self._verify_object_digest(object_key, expected_size, digest):
                            self._record_ok("objectstore")
                            return
                        self._record_err("objectstore")
                        last_err = f"HTTP 504 verify mismatch: {text[:200]}"
                    elif resp.status in (429, 500, 502, 503):
                        self._record_err("objectstore")
                        last_err = f"HTTP {resp.status}: {text[:200]}"
                        delay = _parse_retry_after(resp.headers.get("Retry-After"), default=0)
                        if delay > 0:
                            await asyncio.sleep(min(2.0, float(delay)))
                            continue
                    else:
                        self._record_err("objectstore")
                        raise DownstreamError(f"ObjectStore PUT {object_key} rejected: HTTP {resp.status} {text[:200]}")
            except DownstreamError:
                raise
            except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as exc:
                # 超时或断连同样属于未知写回执：先核验内容哈希是否已成功落盘
                if await self._verify_object_digest(object_key, expected_size, digest):
                    self._record_ok("objectstore")
                    return
                self._record_err("objectstore")
                last_err = f"{type(exc).__name__}: {exc}"

            if attempt + 1 < max_attempts:
                backoff = min(2.0, 0.08 * (2 ** attempt)) + random.uniform(0.0, 0.05)
                await asyncio.sleep(backoff)

        raise DownstreamError(f"ObjectStore PUT {object_key} failed after {max_attempts} attempts: {last_err}")

    # ---------------- Broker ----------------

    async def broker_publish_once_for_submit(self, topic: str, payload: dict[str, Any], idem_key: str) -> str | None:
        """作业提交路径使用的快速 Broker 探测/入队。

        遇到 429 立即抛出 BrokerCongestionError（附带 Retry-After）向上传导背压。
        返回 msg_id（若成功）或 None（幂等重复）。
        """
        assert self._session is not None
        url = f"{self.broker_url}/topics/{quote(topic, safe=':')}/publish"
        headers = {"Idempotency-Key": idem_key}

        for attempt in range(2):
            try:
                async with self._session.post(
                    url,
                    json={"payload": payload},
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=1.5, sock_connect=0.5, sock_read=1.0),
                ) as resp:
                    if resp.status == 201:
                        data = await resp.json(content_type=None)
                        self._record_ok("broker")
                        return str(data.get("msg_id")) if isinstance(data, dict) and data.get("msg_id") else None
                    if resp.status == 200:
                        self._record_ok("broker")
                        return None
                    if resp.status == 429:
                        retry_after = _parse_retry_after(resp.headers.get("Retry-After"), default=1)
                        self._broker_congested_until = time.monotonic() + min(retry_after, 1)
                        self._broker_retry_after = retry_after
                        self._record_err("broker")
                        raise BrokerCongestionError(429, retry_after, "broker rate limited / queue full")
                    if resp.status in (500, 502, 503, 504):
                        self._record_err("broker")
                        if attempt == 0:
                            await asyncio.sleep(0.05)
                            continue
                        retry_after = _parse_retry_after(resp.headers.get("Retry-After"), default=1)
                        raise BrokerCongestionError(503, retry_after, f"broker unavailable: HTTP {resp.status}")
                    self._record_err("broker")
                    raise BrokerCongestionError(503, 1, f"broker unexpected status: HTTP {resp.status}")
            except BrokerCongestionError:
                raise
            except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as exc:
                self._record_err("broker")
                if attempt == 0:
                    await asyncio.sleep(0.05)
                    continue
                raise BrokerCongestionError(503, 1, f"broker unreachable: {exc}")

        return None

    async def broker_drain_submit_topic(self, topic: str, limit: int = 16) -> None:
        """作业出队执行时消费并确认提交主题消息，避免正常流量积压打满 Broker。"""
        assert self._session is not None
        consume_url = f"{self.broker_url}/topics/{quote(topic, safe=':')}/consume?limit={limit}"
        ack_url = f"{self.broker_url}/topics/{quote(topic, safe=':')}/ack"
        try:
            async with self._session.post(
                consume_url,
                timeout=aiohttp.ClientTimeout(total=1.0, sock_connect=0.3, sock_read=0.8),
            ) as resp:
                if resp.status != 200:
                    return
                data = await resp.json(content_type=None)
                msgs = data.get("messages", []) if isinstance(data, dict) else []
                msg_ids = [m["msg_id"] for m in msgs if isinstance(m, dict) and "msg_id" in m]
            if msg_ids:
                async with self._session.post(
                    ack_url,
                    json={"msg_ids": msg_ids},
                    timeout=aiohttp.ClientTimeout(total=1.0, sock_connect=0.3, sock_read=0.8),
                ) as resp2:
                    if resp2.status == 200:
                        self._record_ok("broker")
        except Exception:
            pass

    async def broker_publish_reliable(
        self,
        topic: str,
        payload: dict[str, Any],
        idem_key: str,
        *,
        max_attempts: int = 8,
    ) -> None:
        """可靠发布 DLQ 等消息至 Broker，支持幂等与 429/503/超时指数退避重试。"""
        assert self._session is not None
        url = f"{self.broker_url}/topics/{quote(topic, safe=':')}/publish"
        headers = {"Idempotency-Key": idem_key}

        last_err = ""
        for attempt in range(max_attempts):
            try:
                async with self._session.post(
                    url,
                    json={"payload": payload},
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=5.0, sock_connect=1.5, sock_read=4.0),
                ) as resp:
                    if resp.status in (200, 201):
                        self._record_ok("broker")
                        return
                    text = await resp.text()
                    if resp.status == 429:
                        retry_after = _parse_retry_after(resp.headers.get("Retry-After"), default=1)
                        self._broker_congested_until = time.monotonic() + min(retry_after, 1)
                        self._broker_retry_after = retry_after
                        self._record_err("broker")
                        last_err = f"HTTP 429: {text[:150]}"
                        await asyncio.sleep(min(2.0, float(retry_after)))
                        continue
                    if resp.status in (500, 502, 503, 504):
                        self._record_err("broker")
                        last_err = f"HTTP {resp.status}: {text[:150]}"
                    else:
                        self._record_err("broker")
                        raise DownstreamError(f"Broker publish {topic} rejected: HTTP {resp.status} {text[:150]}")
            except DownstreamError:
                raise
            except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as exc:
                self._record_err("broker")
                last_err = f"{type(exc).__name__}: {exc}"

            if attempt + 1 < max_attempts:
                backoff = min(2.0, 0.08 * (2 ** attempt)) + random.uniform(0.0, 0.05)
                await asyncio.sleep(backoff)

        raise DownstreamError(f"Broker publish {topic} failed after {max_attempts} attempts: {last_err}")
