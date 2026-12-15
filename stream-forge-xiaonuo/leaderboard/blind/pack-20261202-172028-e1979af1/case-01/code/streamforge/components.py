# -*- coding: utf-8 -*-
"""模块三支撑：官方只读中间件（Broker / Cache / ObjectStore）异步 HTTP 客户端。

特性：
- 对 Broker/ObjectStore 的瞬时错误（429/503/超时/连接错误）做指数退避重试，
  并按 Idempotency-Key 保证幂等，避免丢单与重复写入；
- 对 Cache 采用短超时快速失败（fail-fast）以便上层快速回源降级，Cache 恢复后自动自愈；
- 记录组件健康状态与错误计数，供 /health 与 /api/v1/metrics 使用。
"""
from __future__ import annotations

import asyncio
from typing import Any

import aiohttp


class ComponentError(Exception):
    """组件返回非预期状态或不可恢复错误。"""


class DownstreamUnavailable(ComponentError):
    """组件网络不可达 / 超时 / 持续 5xx，重试后仍失败。"""


class DownstreamThrottled(ComponentError):
    """组件限流（429），携带建议的 Retry-After 秒数。"""

    def __init__(self, retry_after: float = 1.0):
        super().__init__(f"throttled retry_after={retry_after}")
        self.retry_after = retry_after


class _BaseClient:
    def __init__(self, base_url: str, session: aiohttp.ClientSession):
        self.base = base_url.rstrip("/")
        self.session = session
        self.status = "ok"
        self.errors = 0

    async def health(self) -> str:
        try:
            async with self.session.get(
                f"{self.base}/health", timeout=aiohttp.ClientTimeout(total=1.5)
            ) as resp:
                if resp.status == 200:
                    self.status = "ok"
                    return "ok"
                self.errors += 1
                self.status = "down"
                return "down"
        except Exception:
            self.errors += 1
            self.status = "down"
            return "down"

    @staticmethod
    def _parse_retry_after(headers: Any, default: float) -> float:
        ra = headers.get("Retry-After") if headers else None
        if ra:
            try:
                return max(0.05, float(ra))
            except (TypeError, ValueError):
                return default
        return default


class BrokerClient(_BaseClient):
    async def _call(self, method: str, path: str, *, json_body: Any = None,
                    headers: dict | None = None, retries: int = 4,
                    timeout: float = 8.0, ok=(200, 201)) -> tuple[int, Any]:
        url = f"{self.base}{path}"
        last: Exception | None = None
        for attempt in range(retries):
            try:
                async with self.session.request(
                    method, url, json=json_body, headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    if resp.status in ok:
                        self.status = "ok"
                        try:
                            return resp.status, await resp.json(content_type=None)
                        except Exception:
                            return resp.status, await resp.text()
                    body = await resp.text()
                    if resp.status in (429, 503):
                        if resp.status == 429:
                            last = DownstreamThrottled(self._parse_retry_after(resp.headers, min(2.0 ** attempt, 5.0)))
                        else:
                            last = DownstreamUnavailable(f"503 {body[:160]}")
                    else:
                        raise ComponentError(f"{resp.status} {body[:160]}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last = DownstreamUnavailable(str(e))
            await asyncio.sleep(min(0.05 * (2 ** attempt), 1.0))
        self.errors += 1
        self.status = "down"
        if isinstance(last, DownstreamThrottled):
            raise last
        raise DownstreamUnavailable(str(last))

    async def stats(self) -> dict:
        _, body = await self._call("GET", "/stats", retries=2, timeout=2.0)
        return body if isinstance(body, dict) else {}

    async def publish(self, topic: str, payload: Any, idempotency_key: str | None = None,
                      retries: int = 5) -> dict:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        _, body = await self._call("POST", f"/topics/{topic}/publish",
                                   json_body={"payload": payload}, headers=headers,
                                   retries=retries, ok=(200, 201))
        return body if isinstance(body, dict) else {}

    async def list_messages(self, topic: str, limit: int = 100, offset: int = 0,
                            error_code: str | None = None, stage: str | None = None) -> dict:
        q = [f"limit={int(limit)}", f"offset={int(offset)}"]
        if error_code:
            q.append(f"error_code={error_code}")
        if stage:
            q.append(f"stage={stage}")
        _, body = await self._call("GET", f"/topics/{topic}/messages?" + "&".join(q),
                                   retries=3, timeout=4.0)
        return body if isinstance(body, dict) else {}


class CacheClient(_BaseClient):
    """短超时快速失败；任何失败都向上抛出以触发快速回源降级。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession, timeout: float = 0.6):
        super().__init__(base_url, session)
        self._timeout = timeout

    async def get(self, key: str) -> Any:
        try:
            async with self.session.get(
                f"{self.base}/kv/{key}", timeout=aiohttp.ClientTimeout(total=self._timeout)
            ) as resp:
                if resp.status == 200:
                    self.status = "ok"
                    body = await resp.json(content_type=None)
                    return body.get("value")
                if resp.status == 404:
                    self.status = "ok"
                    return None
                raise ComponentError(f"cache get {resp.status}")
        except Exception as e:
            self.errors += 1
            self.status = "down"
            raise DownstreamUnavailable(f"cache get: {e}")

    async def put(self, key: str, value: Any, ttl_sec: int = 5) -> None:
        try:
            async with self.session.put(
                f"{self.base}/kv/{key}", json={"value": value, "ttl_sec": ttl_sec},
                timeout=aiohttp.ClientTimeout(total=self._timeout),
            ) as resp:
                if resp.status not in (200, 201):
                    raise ComponentError(f"cache put {resp.status}")
                self.status = "ok"
        except Exception as e:
            self.errors += 1
            self.status = "down"
            raise DownstreamUnavailable(f"cache put: {e}")

    async def delete(self, key: str) -> None:
        try:
            async with self.session.delete(
                f"{self.base}/kv/{key}", timeout=aiohttp.ClientTimeout(total=self._timeout)
            ) as resp:
                if resp.status not in (200, 204, 404):
                    raise ComponentError(f"cache delete {resp.status}")
                self.status = "ok"
        except Exception as e:
            self.errors += 1
            self.status = "down"
            raise DownstreamUnavailable(f"cache delete: {e}")


class ObjectStoreClient(_BaseClient):
    async def _call(self, method: str, path: str, *, data: bytes | None = None,
                    headers: dict | None = None, retries: int = 5,
                    timeout: float = 20.0, ok=(200, 201)) -> tuple[int, Any]:
        url = f"{self.base}{path}"
        last: Exception | None = None
        for attempt in range(retries):
            try:
                async with self.session.request(
                    method, url, data=data, headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    if resp.status in ok:
                        self.status = "ok"
                        try:
                            return resp.status, await resp.json(content_type=None)
                        except Exception:
                            return resp.status, await resp.read()
                    body = await resp.text()
                    if resp.status in (429, 503):
                        last = DownstreamUnavailable(f"{resp.status} {body[:120]}")
                    else:
                        raise ComponentError(f"{resp.status} {body[:160]}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last = DownstreamUnavailable(str(e))
            await asyncio.sleep(min(0.05 * (2 ** attempt), 1.0))
        self.errors += 1
        self.status = "down"
        raise DownstreamUnavailable(str(last))

    async def put(self, bucket: str, key: str, data: bytes,
                  idempotency_key: str | None = None, retries: int = 5) -> dict:
        headers = {"Content-Type": "application/x-ndjson"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        _, body = await self._call("PUT", f"/buckets/{bucket}/objects/{key}",
                                   data=data, headers=headers, retries=retries)
        return body if isinstance(body, dict) else {}

    async def get_bytes(self, bucket: str, key: str, retries: int = 3) -> bytes | None:
        try:
            _, body = await self._call("GET", f"/buckets/{bucket}/objects/{key}",
                                       retries=retries, ok=(200,))
            if isinstance(body, bytes):
                return body
            if isinstance(body, str):
                return body.encode("utf-8")
            return b"" if body is None else body
        except ComponentError:
            return None

    async def head(self, bucket: str, key: str) -> bool:
        try:
            await self._call("HEAD", f"/buckets/{bucket}/objects/{key}", retries=2, ok=(200,))
            return True
        except ComponentError:
            return False

    async def list_objects(self, bucket: str, prefix: str = "", limit: int = 200,
                           offset: int = 0) -> dict:
        _, body = await self._call(
            "GET", f"/buckets/{bucket}/objects?prefix={prefix}&limit={limit}&offset={offset}",
            retries=3, timeout=8.0)
        return body if isinstance(body, dict) else {"total": 0, "objects": []}

    async def delete(self, bucket: str, key: str) -> None:
        await self._call("DELETE", f"/buckets/{bucket}/objects/{key}", retries=3)
