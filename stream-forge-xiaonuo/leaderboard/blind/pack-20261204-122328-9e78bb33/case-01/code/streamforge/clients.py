# -*- coding: utf-8 -*-
"""下游官方只读组件（Broker / Cache / ObjectStore）异步容错客户端。

核心特性：
1. ObjectStore 写入采用内容 SHA-256 绑定幂等键，针对 504 / 超时未知回执通过流式读取比对内容哈希与长度，彻底杜绝覆盖写旧值误判；
2. Broker 发布支持幂等键重试、429 Retry-After 背压感知与传导；
3. Cache 采用亚秒级短超时快速降级与恢复后自动自愈，配合版本化键彻底消除并发旧值回填。
"""
from __future__ import annotations

import asyncio
import hashlib
import math
import random
import time
from typing import Any
from urllib.parse import quote

import aiohttp


class BrokerCongestedError(Exception):
    """下游 Broker 返回 429 拥塞限流时抛出，用于向接入层传导背压。"""

    def __init__(self, retry_after: int = 1, message: str = "Downstream broker congested") -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class DownstreamError(Exception):
    """下游核心组件在重试耗尽后仍不可用时抛出。"""


def _parse_retry_after(raw: str | None, default: int = 1) -> int:
    if not raw:
        return default
    try:
        val = float(raw.strip())
        if not math.isfinite(val) or val <= 0:
            return default
        return max(1, int(math.ceil(val)))
    except Exception:
        return default


class DownstreamClients:
    """统一管理对 Broker、Cache、ObjectStore 的连接池、容错重试与健康状态。"""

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
        self._cache_session: aiohttp.ClientSession | None = None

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
        self._health_checked_at: float = 0.0

        self.broker_congested_until: float = 0.0
        self.broker_retry_after: int = 1

        # 限制对下游并发连接洪峰的信号量
        self._os_sem = asyncio.Semaphore(32)
        self._broker_sem = asyncio.Semaphore(32)

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=128, limit_per_host=64, keepalive_timeout=30.0)
            self._session = aiohttp.ClientSession(connector=connector)
        if self._cache_session is None or self._cache_session.closed:
            cache_conn = aiohttp.TCPConnector(limit=64, limit_per_host=64, keepalive_timeout=15.0)
            self._cache_session = aiohttp.ClientSession(connector=cache_conn)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        if self._cache_session is not None and not self._cache_session.closed:
            await self._cache_session.close()

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            raise RuntimeError("DownstreamClients尚未初始化")
        return self._session

    @property
    def cache_session(self) -> aiohttp.ClientSession:
        if self._cache_session is None or self._cache_session.closed:
            raise RuntimeError("DownstreamClients cache_session尚未初始化")
        return self._cache_session

    def current_broker_congestion_retry_after(self) -> int | None:
        now = time.monotonic()
        if now < self.broker_congested_until:
            rem = int(math.ceil(self.broker_congested_until - now))
            return max(1, rem, self.broker_retry_after)
        return None

    async def _probe_single_health(self, name: str, base_url: str, timeout_sec: float) -> tuple[str, str]:
        sess = self.cache_session if name == "cache" else self.session
        try:
            async with sess.get(
                f"{base_url}/health",
                timeout=aiohttp.ClientTimeout(total=timeout_sec, connect=min(0.25, timeout_sec)),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict) and data.get("status") == "ok":
                        self.component_status[name] = "ok"
                        return name, "ok"
                self.component_status[name] = "down"
                return name, "down"
        except Exception:
            self.component_status[name] = "down"
            return name, "down"

    async def check_all_health(self, max_age_sec: float = 0.0) -> dict[str, str]:
        now = time.monotonic()
        if max_age_sec > 0 and (now - self._health_checked_at) < max_age_sec:
            return dict(self.component_status)
        results = await asyncio.gather(
            self._probe_single_health("broker", self.broker_url, 0.8),
            self._probe_single_health("cache", self.cache_url, 0.35),
            self._probe_single_health("objectstore", self.objectstore_url, 0.8),
        )
        self._health_checked_at = time.monotonic()
        return {k: v for k, v in results}

    # -------------------- Cache (短超时降级 + 自动自愈) --------------------

    async def cache_get(self, key: str) -> tuple[Any | None, bool, bool]:
        """读取缓存键。返回 (value, hit, degraded)。"""
        encoded_key = quote(key, safe=":-_.")
        url = f"{self.cache_url}/kv/{encoded_key}"
        try:
            async with self.cache_session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=0.35, connect=0.2),
            ) as resp:
                if resp.status == 200:
                    body = await resp.json(content_type=None)
                    self.component_status["cache"] = "ok"
                    return body.get("value"), True, False
                if resp.status == 404:
                    self.component_status["cache"] = "ok"
                    return None, False, False
                self.component_errors["cache"] += 1
                self.component_status["cache"] = "down"
                return None, False, True
        except Exception:
            self.component_errors["cache"] += 1
            self.component_status["cache"] = "down"
            return None, False, True

    async def cache_put(self, key: str, value: Any, ttl_sec: int = 60) -> bool:
        """写入缓存键。返回 degraded (True 表示缓存异常降级，False 表示正常)。"""
        encoded_key = quote(key, safe=":-_.")
        url = f"{self.cache_url}/kv/{encoded_key}"
        try:
            async with self.cache_session.put(
                url,
                json={"value": value, "ttl_sec": ttl_sec},
                timeout=aiohttp.ClientTimeout(total=0.35, connect=0.2),
            ) as resp:
                if resp.status == 200:
                    self.component_status["cache"] = "ok"
                    return False
                self.component_errors["cache"] += 1
                self.component_status["cache"] = "down"
                return True
        except Exception:
            self.component_errors["cache"] += 1
            self.component_status["cache"] = "down"
            return True

    async def cache_delete(self, key: str) -> None:
        encoded_key = quote(key, safe=":-_.")
        url = f"{self.cache_url}/kv/{encoded_key}"
        try:
            async with self.cache_session.delete(
                url,
                timeout=aiohttp.ClientTimeout(total=0.25, connect=0.15),
            ) as resp:
                await resp.read()
        except Exception:
            pass

    # -------------------- ObjectStore (幂等写 + 未知回执内容哈希核验) --------------------

    async def _verify_object_exact_content(
        self,
        bucket: str,
        key: str,
        expected_size: int,
        expected_sha256: str,
    ) -> bool:
        """流式回读校验远端对象长度与 SHA-256，防止覆盖写 504 超时误把同长度旧版本当成写入成功。"""
        url = f"{self.objectstore_url}/buckets/{quote(bucket, safe='')}/objects/{quote(key, safe='/')}"
        try:
            async with self.session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=4.0, connect=0.5),
            ) as resp:
                if resp.status != 200:
                    return False
                h = hashlib.sha256()
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > expected_size:
                        return False
                    h.update(chunk)
                return total == expected_size and h.hexdigest() == expected_sha256
        except Exception:
            return False

    async def objectstore_put(
        self,
        bucket: str,
        key: str,
        data: bytes,
        content_type: str = "application/x-ndjson",
        idempotency_key: str | None = None,
        max_retries: int = 12,
    ) -> dict[str, Any]:
        expected_sha256 = hashlib.sha256(data).hexdigest()
        expected_size = len(data)
        # 幂等键显式绑定内容哈希，确保合法覆盖写（如 replay 后更新 summary.json）不会命中旧幂等缓存
        idem_key = idempotency_key or f"put:{bucket}:{key}:{expected_sha256}"
        url = f"{self.objectstore_url}/buckets/{quote(bucket, safe='')}/objects/{quote(key, safe='/')}"

        last_err: Exception | None = None
        for attempt in range(max_retries):
            uncertain_receipt = False
            try:
                async with self._os_sem:
                    async with self.session.put(
                        url,
                        data=data,
                        headers={
                            "Content-Type": content_type,
                            "Idempotency-Key": idem_key,
                        },
                        timeout=aiohttp.ClientTimeout(total=6.0, connect=1.0),
                    ) as resp:
                        if resp.status in (200, 201):
                            res = await resp.json(content_type=None)
                            self.component_status["objectstore"] = "ok"
                            return res if isinstance(res, dict) else {"ok": True}
                        self.component_errors["objectstore"] += 1
                        if resp.status in (500, 502, 503, 504, 408, 429):
                            uncertain_receipt = resp.status in (500, 502, 504, 408)
                            raw = await resp.text()
                            last_err = DownstreamError(f"ObjectStore PUT {resp.status}: {raw[:200]}")
                        else:
                            raw = await resp.text()
                            raise DownstreamError(f"ObjectStore PUT non-retryable {resp.status}: {raw[:200]}")
            except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                self.component_errors["objectstore"] += 1
                self.component_status["objectstore"] = "down"
                uncertain_receipt = True
                last_err = exc

            # 若发生写超时 / 504 / 连接中断等未知回执，回源校验完整内容 SHA-256
            if uncertain_receipt and await self._verify_object_exact_content(
                bucket, key, expected_size, expected_sha256
            ):
                self.component_status["objectstore"] = "ok"
                return {
                    "bucket": bucket,
                    "key": key,
                    "size": expected_size,
                    "sha256": expected_sha256,
                    "verified_after_uncertain_receipt": True,
                }

            backoff = min(2.0, 0.05 * (1.8 ** attempt)) + random.uniform(0.0, 0.04)
            await asyncio.sleep(backoff)

        self.component_status["objectstore"] = "down"
        raise DownstreamError(f"ObjectStore PUT failed after {max_retries} attempts for {key}: {last_err}")

    # -------------------- Broker (幂等发布 + 429 背压感知 + 队列消费确认) --------------------

    async def broker_publish(
        self,
        topic: str,
        payload: dict[str, Any],
        idempotency_key: str,
        *,
        fail_fast_on_429: bool = False,
        max_retries: int = 12,
    ) -> dict[str, Any]:
        encoded_topic = quote(topic, safe=":-_.")
        url = f"{self.broker_url}/topics/{encoded_topic}/publish"
        last_err: Exception | None = None

        for attempt in range(max_retries):
            try:
                async with self._broker_sem:
                    async with self.session.post(
                        url,
                        json={"payload": payload},
                        headers={"Idempotency-Key": idempotency_key},
                        timeout=aiohttp.ClientTimeout(total=4.0, connect=0.8),
                    ) as resp:
                        if resp.status in (200, 201):
                            data = await resp.json(content_type=None)
                            self.component_status["broker"] = "ok"
                            if time.monotonic() >= self.broker_congested_until:
                                self.broker_congested_until = 0.0
                            return data if isinstance(data, dict) else {"ok": True}

                        if resp.status == 429:
                            retry_after = _parse_retry_after(resp.headers.get("Retry-After"), default=1)
                            # 标记短期拥塞窗口，供接入层感知背压；拥塞解除后自动过期或由成功发布清除
                            self.broker_retry_after = retry_after
                            self.broker_congested_until = time.monotonic() + min(float(retry_after), 1.5)
                            if fail_fast_on_429:
                                raise BrokerCongestedError(retry_after=retry_after)
                            await asyncio.sleep(min(float(retry_after), 1.0) + random.uniform(0.01, 0.05))
                            continue

                        self.component_errors["broker"] += 1
                        raw = await resp.text()
                        if resp.status in (500, 502, 503, 504, 408):
                            self.component_status["broker"] = "down"
                            last_err = DownstreamError(f"Broker publish {resp.status}: {raw[:200]}")
                        else:
                            raise DownstreamError(f"Broker publish non-retryable {resp.status}: {raw[:200]}")
            except BrokerCongestedError:
                raise
            except (asyncio.TimeoutError, aiohttp.ClientError) as exc:
                self.component_errors["broker"] += 1
                self.component_status["broker"] = "down"
                last_err = exc

            backoff = min(1.5, 0.05 * (1.7 ** attempt)) + random.uniform(0.0, 0.03)
            await asyncio.sleep(backoff)

        self.component_status["broker"] = "down"
        raise DownstreamError(f"Broker publish failed after {max_retries} attempts for {topic}: {last_err}")

    async def broker_consume_and_ack(self, topic: str, limit: int = 1) -> int:
        """从 Broker 消费并确认作业调度消息，用于排空作业队列深度以解除背压。"""
        encoded_topic = quote(topic, safe=":-_.")
        consume_url = f"{self.broker_url}/topics/{encoded_topic}/consume?limit={int(limit)}"
        ack_url = f"{self.broker_url}/topics/{encoded_topic}/ack"
        try:
            async with self.session.post(
                consume_url,
                timeout=aiohttp.ClientTimeout(total=2.0, connect=0.5),
            ) as resp:
                if resp.status != 200:
                    return 0
                body = await resp.json(content_type=None)
                messages = body.get("messages") or []
                msg_ids = [m["msg_id"] for m in messages if isinstance(m, dict) and "msg_id" in m]
                if not msg_ids:
                    return 0
            async with self.session.post(
                ack_url,
                json={"msg_ids": msg_ids},
                timeout=aiohttp.ClientTimeout(total=2.0, connect=0.5),
            ) as ack_resp:
                if ack_resp.status == 200:
                    self.component_status["broker"] = "ok"
                    return len(msg_ids)
        except Exception:
            pass
        return 0
