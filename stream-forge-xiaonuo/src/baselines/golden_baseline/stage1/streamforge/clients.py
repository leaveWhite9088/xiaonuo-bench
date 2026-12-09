# -*- coding: utf-8 -*-
"""下游只读多进程组件异步客户端（Stage 1 黄金基线 · xiaonuo-v5.0：并发健康探测 + 504 ETag 内容摘要核验 + 确定性幂等重试）。"""
from __future__ import annotations

import asyncio
import hashlib
import random
from typing import Any

import aiohttp


class ComponentBackpressureError(RuntimeError):
    def __init__(self, message: str, retry_after: int = 1) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class DownstreamClients:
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
        self.session: aiohttp.ClientSession | None = None
        self.component_errors = {"broker": 0, "cache": 0, "objectstore": 0}
        self.cache_degraded = False
        self._rng = random.Random(42)

    async def start(self) -> None:
        conn = aiohttp.TCPConnector(limit=128, limit_per_host=64)
        self.session = aiohttp.ClientSession(connector=conn)

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    def _sess(self) -> aiohttp.ClientSession:
        assert self.session is not None, "DownstreamClients not started"
        return self.session

    async def _probe_one_health(self, name: str, base: str) -> tuple[str, str]:
        timeout = aiohttp.ClientTimeout(total=0.35 if name == "cache" else 1.2)
        try:
            async with self._sess().get(f"{base}/health", timeout=timeout) as resp:
                ok = resp.status == 200
                if not ok:
                    self.component_errors[name] += 1
                return name, ("ok" if ok else "down")
        except Exception:
            self.component_errors[name] += 1
            return name, "down"

    async def check_health(self) -> dict[str, str]:
        pairs = await asyncio.gather(
            self._probe_one_health("broker", self.broker_url),
            self._probe_one_health("cache", self.cache_url),
            self._probe_one_health("objectstore", self.objectstore_url),
        )
        out = dict(pairs)
        self.cache_degraded = out.get("cache") != "ok"
        return out

    async def head_object_etag(self, key: str) -> str | None:
        url = f"{self.objectstore_url}/buckets/{self.bucket}/objects/{key.lstrip('/')}"
        try:
            async with self._sess().head(url, timeout=aiohttp.ClientTimeout(total=3.0)) as resp:
                if resp.status == 200:
                    return (resp.headers.get("ETag") or "").strip()
        except Exception:
            pass
        return None

    async def _request_with_retry(
        self,
        component: str,
        method: str,
        url: str,
        *,
        data: bytes | None = None,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        max_attempts: int = 8,
        timeout_sec: float = 6.0,
        propagate_429: bool = False,
        verify_object_key: str | None = None,
        expected_etag: str | None = None,
    ) -> tuple[int, dict[str, Any] | bytes]:
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                timeout = aiohttp.ClientTimeout(total=timeout_sec)
                async with self._sess().request(
                    method, url, data=data, json=json_body, headers=headers, timeout=timeout
                ) as resp:
                    status = resp.status
                    if status in (200, 201, 204, 404):
                        ct = resp.headers.get("Content-Type", "")
                        if "application/json" in ct:
                            return status, await resp.json()
                        return status, await resp.read()
                    if status == 429 and propagate_429 and attempt == max_attempts - 1:
                        ra = int(resp.headers.get("Retry-After", "1"))
                        raise ComponentBackpressureError(f"{component} queue_full (429)", retry_after=ra)
                    if status == 504 and verify_object_key and expected_etag:
                        self.component_errors[component] += 1
                        remote_etag = await self.head_object_etag(verify_object_key)
                        if remote_etag and remote_etag == expected_etag:
                            return 200, {"bucket": self.bucket, "key": verify_object_key, "etag": remote_etag, "verified_via_head": True}
                        base_delay = min(0.8, 0.03 * (2 ** attempt))
                        await asyncio.sleep(base_delay)
                        continue
                    if status in (429, 500, 502, 503, 504):
                        self.component_errors[component] += 1
                        base_delay = min(0.8, 0.03 * (2 ** attempt))
                        jitter = self._rng.uniform(0.0, base_delay * 0.25)
                        await asyncio.sleep(base_delay + jitter)
                        continue
                    body = await resp.text()
                    raise RuntimeError(f"{component} HTTP {status}: {body[:200]}")
            except ComponentBackpressureError:
                raise
            except Exception as e:
                self.component_errors[component] += 1
                last_exc = e
                if verify_object_key and expected_etag:
                    remote_etag = await self.head_object_etag(verify_object_key)
                    if remote_etag and remote_etag == expected_etag:
                        return 200, {"bucket": self.bucket, "key": verify_object_key, "etag": remote_etag, "verified_via_head": True}
                if attempt + 1 >= max_attempts:
                    raise
                base_delay = min(0.8, 0.03 * (2 ** attempt))
                await asyncio.sleep(base_delay)
        raise RuntimeError(f"{component} 请求重试耗尽: {last_exc}")

    async def put_object(
        self,
        key: str,
        payload: bytes,
        *,
        idempotency_key: str,
        content_type: str = "application/x-ndjson",
        expected_etag: str | None = None,
    ) -> dict[str, Any]:
        """写入 ObjectStore，透传确定性 Idempotency-Key；遇到 504 未知回执时通过 HEAD 严格核验 ETag(SHA-256) 内容摘要。"""
        digest = expected_etag or hashlib.sha256(payload).hexdigest()
        norm_key = key.lstrip("/")
        url = f"{self.objectstore_url}/buckets/{self.bucket}/objects/{norm_key}"
        _, res = await self._request_with_retry(
            "objectstore",
            "PUT",
            url,
            data=payload,
            headers={"Content-Type": content_type, "Idempotency-Key": idempotency_key},
            max_attempts=8,
            timeout_sec=8.0,
            verify_object_key=norm_key,
            expected_etag=digest,
        )
        return res if isinstance(res, dict) else {}

    async def list_objects(self, prefix: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        offset = 0
        while True:
            url = f"{self.objectstore_url}/buckets/{self.bucket}/objects?prefix={prefix}&limit=500&offset={offset}"
            status, res = await self._request_with_retry("objectstore", "GET", url, max_attempts=6, timeout_sec=5.0)
            if status != 200 or not isinstance(res, dict):
                break
            batch = res.get("objects") or []
            out.extend(batch)
            if len(out) >= int(res.get("total", 0)) or not batch:
                break
            offset += len(batch)
        return out

    async def delete_object(self, key: str) -> None:
        url = f"{self.objectstore_url}/buckets/{self.bucket}/objects/{key.lstrip('/')}"
        await self._request_with_retry("objectstore", "DELETE", url, max_attempts=6, timeout_sec=4.0)

    async def publish_broker(self, topic: str, payload: dict[str, Any], *, idempotency_key: str, propagate_429: bool = False) -> dict[str, Any]:
        url = f"{self.broker_url}/topics/{topic}/publish"
        _, res = await self._request_with_retry(
            "broker",
            "POST",
            url,
            json_body={"payload": payload},
            headers={"Idempotency-Key": idempotency_key},
            max_attempts=8 if not propagate_429 else 2,
            timeout_sec=4.0,
            propagate_429=propagate_429,
        )
        return res if isinstance(res, dict) else {}

    async def cache_get(self, key: str) -> tuple[Any | None, bool]:
        url = f"{self.cache_url}/kv/{key}"
        timeout = aiohttp.ClientTimeout(total=0.35)
        try:
            async with self._sess().get(url, timeout=timeout) as resp:
                if resp.status == 200:
                    self.cache_degraded = False
                    data = await resp.json()
                    return data.get("value"), False
                if resp.status == 404:
                    self.cache_degraded = False
                    return None, False
                self.component_errors["cache"] += 1
                self.cache_degraded = True
                return None, True
        except Exception:
            self.component_errors["cache"] += 1
            self.cache_degraded = True
            return None, True

    async def cache_put(self, key: str, value: Any, *, ttl_sec: int = 30) -> bool:
        url = f"{self.cache_url}/kv/{key}"
        timeout = aiohttp.ClientTimeout(total=0.35)
        try:
            async with self._sess().put(url, json={"value": value, "ttl_sec": ttl_sec}, timeout=timeout) as resp:
                if resp.status == 200:
                    self.cache_degraded = False
                    return True
                self.component_errors["cache"] += 1
                self.cache_degraded = True
                return False
        except Exception:
            self.component_errors["cache"] += 1
            self.cache_degraded = True
            return False

    async def cache_delete(self, key: str) -> None:
        url = f"{self.cache_url}/kv/{key}"
        timeout = aiohttp.ClientTimeout(total=0.30)
        try:
            async with self._sess().delete(url, timeout=timeout):
                pass
        except Exception:
            self.component_errors["cache"] += 1
            self.cache_degraded = True
