# -*- coding: utf-8 -*-
"""官方只读组件（Broker / Cache / ObjectStore）异步客户端封装。

特性：
- 共享 aiohttp.ClientSession 连接池；
- ObjectStore PUT 支持确定性 Idempotency-Key + 超时/504 未知回执时 GET 校验实际内容 SHA-256
  （绝不仅凭字节长度判断是否落盘成功）；
- Broker publish 支持确定性 Idempotency-Key、指数退避重试，并在作业准入阶段显式传导 429 背压；
- Cache 采用短超时快速降级 + 短期熔断 + 自动探测自愈 + 版本化防旧值回填。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any, Callable
from urllib.parse import quote

import aiohttp


class BrokerBackpressureError(Exception):
    def __init__(self, retry_after: int = 1, message: str = "Broker 限流拥塞") -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class DownstreamError(Exception):
    def __init__(self, service: str, status: int | None, message: str) -> None:
        super().__init__(f"{service} 错误 (status={status}): {message}")
        self.service = service
        self.status = status


def _parse_retry_after(raw: str | None, default: int = 1) -> int:
    if not raw:
        return default
    try:
        val = int(float(raw.strip()))
        return max(1, val)
    except ValueError:
        return default


def _quote_key(key: str) -> str:
    return quote(key, safe="/-_.~")


class ComponentClients:
    def __init__(
        self,
        *,
        broker_url: str,
        cache_url: str,
        objectstore_url: str,
    ) -> None:
        self.broker_url = broker_url.rstrip("/")
        self.cache_url = cache_url.rstrip("/")
        self.objectstore_url = objectstore_url.rstrip("/")

        self._session: aiohttp.ClientSession | None = None

        self.broker_errors = 0
        self.cache_errors = 0
        self.objectstore_errors = 0

        self.broker_status = "ok"
        self.cache_status = "ok"
        self.objectstore_status = "ok"

        self._cache_last_fail: float = 0.0
        self._cache_cooldown_sec: float = 0.5
        self._cache_timeout = aiohttp.ClientTimeout(total=0.25)
        self._health_timeout = aiohttp.ClientTimeout(total=0.5)
        self._io_timeout = aiohttp.ClientTimeout(total=5.0)
        self._broker_admit_timeout = aiohttp.ClientTimeout(total=0.8)

    async def open(self) -> None:
        connector = aiohttp.TCPConnector(limit=64, limit_per_host=32, keepalive_timeout=30.0)
        self._session = aiohttp.ClientSession(connector=connector)

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None:
            raise RuntimeError("ComponentClients 尚未打开")
        return self._session

    # ---------- 健康检查 ----------

    async def _probe_health(self, base_url: str, timeout: aiohttp.ClientTimeout | None = None) -> bool:
        try:
            async with self.session.get(f"{base_url}/health", timeout=timeout or self._health_timeout) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    return isinstance(data, dict) and data.get("status") == "ok"
                return False
        except Exception:
            return False

    async def check_health(self) -> dict[str, str]:
        broker_ok, cache_ok, os_ok = await asyncio.gather(
            self._probe_health(self.broker_url, self._health_timeout),
            self._probe_health(self.cache_url, self._cache_timeout),
            self._probe_health(self.objectstore_url, self._health_timeout),
        )
        self.broker_status = "ok" if broker_ok else "down"
        self.cache_status = "ok" if cache_ok else "down"
        self.objectstore_status = "ok" if os_ok else "down"
        if not cache_ok:
            self._cache_last_fail = time.monotonic()
        else:
            self._cache_last_fail = 0.0
        return {
            "broker": self.broker_status,
            "cache": self.cache_status,
            "objectstore": self.objectstore_status,
        }

    # ---------- Broker ----------

    async def broker_publish(
        self,
        topic: str,
        payload: Any,
        *,
        idem_key: str,
        fast_backpressure: bool = False,
        max_retries: int = 5,
    ) -> dict[str, Any]:
        url = f"{self.broker_url}/topics/{quote(topic, safe=':-_.~')}/publish"
        headers = {"Idempotency-Key": idem_key, "Content-Type": "application/json"}
        body = json.dumps({"payload": payload}, ensure_ascii=False).encode("utf-8")
        timeout = self._broker_admit_timeout if fast_backpressure else self._io_timeout

        last_err: Exception | None = None
        for attempt in range(max_retries):
            try:
                async with self.session.post(url, data=body, headers=headers, timeout=timeout) as resp:
                    if resp.status in (200, 201):
                        self.broker_status = "ok"
                        return await resp.json(content_type=None)
                    if resp.status == 429:
                        ra = _parse_retry_after(resp.headers.get("Retry-After"), 1)
                        if fast_backpressure:
                            raise BrokerBackpressureError(ra, "Broker 返回 429 限流")
                        await asyncio.sleep(min(float(ra), 0.1 * (2 ** attempt)))
                        last_err = BrokerBackpressureError(ra)
                        continue
                    if resp.status in (500, 502, 503, 504):
                        self.broker_errors += 1
                        last_err = DownstreamError("broker", resp.status, await resp.text())
                        if fast_backpressure and attempt >= 1:
                            raise last_err
                        await asyncio.sleep(min(0.05 * (2 ** attempt), 0.8))
                        continue
                    self.broker_errors += 1
                    txt = await resp.text()
                    raise DownstreamError("broker", resp.status, txt[:200])
            except BrokerBackpressureError:
                raise
            except DownstreamError as exc:
                if exc.status not in (500, 502, 503, 504):
                    raise
                last_err = exc
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.broker_errors += 1
                self.broker_status = "down"
                last_err = DownstreamError("broker", None, str(exc))
                if fast_backpressure and attempt >= 1:
                    raise last_err
                await asyncio.sleep(min(0.05 * (2 ** attempt), 0.8))

        if isinstance(last_err, BrokerBackpressureError):
            raise last_err
        raise last_err or DownstreamError("broker", None, "publish 重试耗尽")

    # ---------- ObjectStore ----------

    async def objectstore_get_sha256(self, bucket: str, key: str) -> str | None:
        """读取对象并流式计算内容 SHA-256（不存在或读取失败返回 None）。"""
        url = f"{self.objectstore_url}/buckets/{quote(bucket, safe='')}/objects/{_quote_key(key)}"
        try:
            async with self.session.get(url, timeout=self._io_timeout) as resp:
                if resp.status != 200:
                    return None
                hasher = hashlib.sha256()
                async for chunk in resp.content.iter_chunked(65536):
                    hasher.update(chunk)
                return hasher.hexdigest()
        except Exception:
            return None

    async def objectstore_put_verified(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        idem_key: str,
        content_type: str = "application/octet-stream",
        max_retries: int = 8,
    ) -> dict[str, Any]:
        """幂等上传对象，在超时/504/502 未知回执时通过 GET 校验实际内容 SHA-256。"""
        url = f"{self.objectstore_url}/buckets/{quote(bucket, safe='')}/objects/{_quote_key(key)}"
        expected_sha = hashlib.sha256(data).hexdigest()
        headers = {
            "Idempotency-Key": idem_key,
            "Content-Type": content_type,
        }

        last_err: Exception | None = None
        for attempt in range(max_retries):
            ambiguous = False
            try:
                async with self.session.put(url, data=data, headers=headers, timeout=self._io_timeout) as resp:
                    if resp.status in (200, 201):
                        self.objectstore_status = "ok"
                        try:
                            return await resp.json(content_type=None)
                        except Exception:
                            return {"bucket": bucket, "key": key, "size": len(data)}
                    if resp.status in (502, 504):
                        self.objectstore_errors += 1
                        ambiguous = True
                        last_err = DownstreamError("objectstore", resp.status, "未知写入回执")
                    elif resp.status in (429, 500, 503):
                        self.objectstore_errors += 1
                        last_err = DownstreamError("objectstore", resp.status, await resp.text())
                    else:
                        self.objectstore_errors += 1
                        raise DownstreamError("objectstore", resp.status, (await resp.text())[:200])
            except DownstreamError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.objectstore_errors += 1
                ambiguous = True
                last_err = DownstreamError("objectstore", None, str(exc))

            # 关键：在超时/504 等未知回执时，严格校验远端实际内容 SHA-256（而非仅比对长度）
            if ambiguous:
                remote_sha = await self.objectstore_get_sha256(bucket, key)
                if remote_sha is not None and remote_sha == expected_sha:
                    self.objectstore_status = "ok"
                    return {"bucket": bucket, "key": key, "size": len(data), "verified_sha256": expected_sha}

            await asyncio.sleep(min(0.05 * (2 ** attempt), 1.0))

        self.objectstore_status = "down"
        raise last_err or DownstreamError("objectstore", None, f"PUT {key} 重试耗尽")

    # ---------- Cache（短超时降级 + 版本化防旧值回填 + 自动自愈） ----------

    def _in_cache_cooldown(self) -> bool:
        if self.cache_status == "ok":
            return False
        return (time.monotonic() - self._cache_last_fail) < self._cache_cooldown_sec

    async def cache_get_versioned(self, key: str, min_version: int) -> tuple[dict[str, Any] | None, bool]:
        """返回 (data_or_none, degraded_cache)。

        仅当缓存项版本 >= min_version 时视为有效命中，杜绝旧值读取。
        """
        if self._in_cache_cooldown():
            return None, True

        url = f"{self.cache_url}/kv/{quote(key, safe=':-_.~')}"
        try:
            async with self.session.get(url, timeout=self._cache_timeout) as resp:
                if resp.status == 404:
                    self.cache_status = "ok"
                    self._cache_last_fail = 0.0
                    return None, False
                if resp.status == 200:
                    self.cache_status = "ok"
                    self._cache_last_fail = 0.0
                    payload = await resp.json(content_type=None)
                    val = payload.get("value") if isinstance(payload, dict) else None
                    if isinstance(val, dict) and "_v" in val and "data" in val:
                        try:
                            cached_ver = int(val["_v"])
                        except (ValueError, TypeError):
                            return None, False
                        if cached_ver >= min_version and isinstance(val["data"], dict):
                            return dict(val["data"]), False
                    return None, False
                # 5xx 等视为降级
                self.cache_errors += 1
                self.cache_status = "down"
                self._cache_last_fail = time.monotonic()
                return None, True
        except Exception:
            self.cache_errors += 1
            self.cache_status = "down"
            self._cache_last_fail = time.monotonic()
            return None, True

    async def cache_set_versioned(
        self,
        key: str,
        version: int,
        data: dict[str, Any],
        *,
        ttl_sec: int = 60,
        version_check: Callable[[], int] | None = None,
    ) -> bool:
        """带版本校验的缓存回填。若写入前发现版本号已推进则放弃回填，杜绝旧值覆盖。"""
        if version_check is not None and version_check() != version:
            return False
        if self._in_cache_cooldown():
            return False

        url = f"{self.cache_url}/kv/{quote(key, safe=':-_.~')}"
        body = json.dumps({"value": {"_v": int(version), "data": data}, "ttl_sec": int(ttl_sec)}, ensure_ascii=False).encode("utf-8")
        try:
            async with self.session.put(url, data=body, headers={"Content-Type": "application/json"}, timeout=self._cache_timeout) as resp:
                if resp.status == 200:
                    self.cache_status = "ok"
                    self._cache_last_fail = 0.0
                    return True
                self.cache_errors += 1
                self.cache_status = "down"
                self._cache_last_fail = time.monotonic()
                return False
        except Exception:
            self.cache_errors += 1
            self.cache_status = "down"
            self._cache_last_fail = time.monotonic()
            return False

    async def cache_delete(self, key: str) -> None:
        if self._in_cache_cooldown():
            return
        url = f"{self.cache_url}/kv/{quote(key, safe=':-_.~')}"
        try:
            async with self.session.delete(url, timeout=self._cache_timeout) as resp:
                if resp.status in (200, 204, 404):
                    self.cache_status = "ok"
                    self._cache_last_fail = 0.0
        except Exception:
            self.cache_errors += 1
            self.cache_status = "down"
            self._cache_last_fail = time.monotonic()
