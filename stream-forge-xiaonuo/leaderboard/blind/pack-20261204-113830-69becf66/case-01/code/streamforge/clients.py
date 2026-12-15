# -*- coding: utf-8 -*-
"""下游组件（Broker / Cache / ObjectStore）HTTP 客户端：退避重试、幂等保护、缓存快速降级。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import random
import time
from urllib.parse import quote

import aiohttp


class DownstreamError(Exception):
    pass


class Congested(Exception):
    def __init__(self, retry_after: int = 1):
        super().__init__("broker congested")
        self.retry_after = max(1, int(retry_after))


def _retry_after(resp: aiohttp.ClientResponse, default: float = 1.0) -> float:
    try:
        return max(0.05, min(10.0, float(resp.headers.get("Retry-After", default))))
    except (TypeError, ValueError):
        return default


class Downstream:
    def __init__(self, broker: str, cache: str, objectstore: str, bucket: str):
        self.broker = broker.rstrip("/")
        self.cache = cache.rstrip("/")
        self.os = objectstore.rstrip("/")
        self.bucket = bucket
        self.session: aiohttp.ClientSession | None = None
        self.errors = {"broker": 0, "cache": 0, "objectstore": 0}
        self.last_ok = {"broker": True, "cache": True, "objectstore": True}
        self.cache_block_until = 0.0
        self.broker_block_until = 0.0
        self.broker_congested_until = 0.0

    async def start(self) -> None:
        self.session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=64, limit_per_host=32),
        )

    async def close(self) -> None:
        if self.session:
            await self.session.close()

    def _note(self, comp: str, ok: bool) -> None:
        self.last_ok[comp] = ok
        if not ok:
            self.errors[comp] += 1

    @staticmethod
    def _to(total: float) -> aiohttp.ClientTimeout:
        return aiohttp.ClientTimeout(total=total, connect=min(total, 2.0))

    # ------------------------------------------------------------------ health
    async def probe(self, comp: str, timeout: float = 0.6) -> bool:
        base = {"broker": self.broker, "cache": self.cache, "objectstore": self.os}[comp]
        try:
            async with self.session.get(base + "/health", timeout=self._to(timeout)) as r:  # type: ignore[union-attr]
                ok = r.status == 200
                await r.read()
        except Exception:
            ok = False
        self._note_probe(comp, ok)
        return ok

    def _note_probe(self, comp: str, ok: bool) -> None:
        self.last_ok[comp] = ok
        if comp == "cache" and ok:
            self.cache_block_until = 0.0
        if comp == "cache" and not ok:
            self.cache_block_until = time.monotonic() + 0.5

    # ------------------------------------------------------------------- cache
    async def cache_get(self, key: str) -> tuple[bool, object | None]:
        """返回 (cache_ok, value)；cache_ok False 表示已降级回源。"""
        if time.monotonic() < self.cache_block_until:
            return False, None
        try:
            async with self.session.get(f"{self.cache}/kv/{quote(key, safe='')}", timeout=self._to(0.4)) as r:  # type: ignore[union-attr]
                if r.status == 404:
                    await r.read()
                    self._note("cache", True)
                    return True, None
                if r.status != 200:
                    raise DownstreamError(str(r.status))
                body = await r.json(content_type=None)
            self._note("cache", True)
            return True, body.get("value")
        except Exception:
            self._note("cache", False)
            self.cache_block_until = time.monotonic() + 0.5
            return False, None

    async def cache_put(self, key: str, value: object, ttl: int = 120) -> bool:
        if time.monotonic() < self.cache_block_until:
            return False
        try:
            async with self.session.put(f"{self.cache}/kv/{quote(key, safe='')}", json={"value": value, "ttl_sec": ttl},  # type: ignore[union-attr]
                                        timeout=self._to(0.4)) as r:
                await r.read()
                if r.status != 200:
                    raise DownstreamError(str(r.status))
            self._note("cache", True)
            return True
        except Exception:
            self._note("cache", False)
            self.cache_block_until = time.monotonic() + 0.5
            return False

    # ------------------------------------------------------------ object store
    def _okey(self, key: str) -> str:
        return f"{self.os}/buckets/{quote(self.bucket, safe='')}/objects/{quote(key, safe='/')}"

    async def os_get(self, key: str, timeout: float = 15.0) -> bytes | None:
        async with self.session.get(self._okey(key), timeout=self._to(timeout)) as r:  # type: ignore[union-attr]
            if r.status == 404:
                await r.read()
                return None
            if r.status != 200:
                await r.read()
                raise DownstreamError(f"os get {r.status}")
            return await r.read()

    async def os_put(self, key: str, data: bytes, max_wait: float = 600.0) -> None:
        """可靠写入：瞬时错误/超时/未知回执后，先回读比对内容再决定是否重放，同内容同幂等键。"""
        idem = f"{key}#{hashlib.sha256(data).hexdigest()[:32]}"
        deadline = time.monotonic() + max_wait
        attempt = 0
        ambiguous = False
        while True:
            if ambiguous:
                try:
                    cur = await self.os_get(key, timeout=10.0)
                    if cur is not None and cur == data:  # 逐字节比对，而非仅比长度
                        self._note("objectstore", True)
                        return
                except Exception:
                    pass
            try:
                async with self.session.put(  # type: ignore[union-attr]
                    self._okey(key), data=data,
                    headers={"Idempotency-Key": idem, "Content-Type": "application/x-ndjson"},
                    timeout=self._to(10.0),
                ) as r:
                    await r.read()
                    if r.status in (200, 201):
                        self._note("objectstore", True)
                        return
                    if r.status in (400, 401, 403, 404, 405, 413, 422):
                        raise DownstreamError(f"os put rejected {r.status}")
                    wait = _retry_after(r, 0.2 * (2 ** min(attempt, 4)))
                    ambiguous = True
            except DownstreamError:
                self._note("objectstore", False)
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                wait = 0.2 * (2 ** min(attempt, 4))
                ambiguous = True
            self._note("objectstore", False)
            attempt += 1
            if time.monotonic() + wait > deadline:
                raise DownstreamError(f"object store write failed after {attempt} attempts: {key}")
            await asyncio.sleep(min(wait, 3.0) * (0.8 + 0.4 * random.random()))

    async def os_list(self, prefix: str) -> list[dict]:
        out: list[dict] = []
        offset = 0
        attempt = 0
        while True:
            try:
                url = f"{self.os}/buckets/{quote(self.bucket, safe='')}/objects"
                async with self.session.get(url, params={"prefix": prefix, "limit": 200, "offset": offset},  # type: ignore[union-attr]
                                            timeout=self._to(10.0)) as r:
                    if r.status != 200:
                        await r.read()
                        raise DownstreamError(f"os list {r.status}")
                    body = await r.json(content_type=None)
            except (DownstreamError, aiohttp.ClientError, asyncio.TimeoutError, OSError):
                self._note("objectstore", False)
                attempt += 1
                if attempt > 12:
                    raise DownstreamError("object listing failed")
                await asyncio.sleep(min(0.2 * attempt, 2.0))
                continue
            self._note("objectstore", True)
            objs = body.get("objects", [])
            out.extend(objs)
            offset += len(objs)
            if not objs or offset >= int(body.get("total", offset)):
                return out

    async def os_delete(self, key: str) -> None:
        for attempt in range(6):
            try:
                async with self.session.delete(self._okey(key), timeout=self._to(10.0)) as r:  # type: ignore[union-attr]
                    await r.read()
                    if r.status in (200, 204, 404):
                        self._note("objectstore", True)
                        return
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                pass
            self._note("objectstore", False)
            await asyncio.sleep(0.2 * (attempt + 1))
        raise DownstreamError(f"os delete failed: {key}")

    # ------------------------------------------------------------------ broker
    async def broker_publish(self, topic: str, payload: object, idem: str, attempts: int = 4) -> bool:
        """成功返回 True；持续拥塞抛 Congested；其他持续失败返回 False。"""
        if time.monotonic() < self.broker_block_until:
            return False
        last_congested: float | None = None
        for attempt in range(attempts):
            try:
                async with self.session.post(  # type: ignore[union-attr]
                    f"{self.broker}/topics/{quote(topic, safe='')}/publish",
                    json={"payload": payload}, headers={"Idempotency-Key": idem},
                    timeout=self._to(3.0),
                ) as r:
                    await r.read()
                    if r.status in (200, 201):
                        self._note("broker", True)
                        self.broker_congested_until = 0.0
                        return True
                    if r.status == 429:
                        ra = _retry_after(r, 1.0)
                        last_congested = ra
                        self.broker_congested_until = time.monotonic() + ra
                        self._note("broker", True)
                        await asyncio.sleep(min(ra, 1.0))
                        continue
                    self._note("broker", False)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                self._note("broker", False)
            await asyncio.sleep(0.1 * (2 ** attempt))
        if last_congested is not None:
            raise Congested(int(last_congested + 0.999))
        self.broker_block_until = time.monotonic() + 1.5
        return False

    async def broker_drain(self, topic: str, limit: int = 100) -> None:
        """消费并确认本中枢自己的提交凭证，避免凭证队列无限增长。"""
        try:
            async with self.session.post(  # type: ignore[union-attr]
                f"{self.broker}/topics/{quote(topic, safe='')}/consume", params={"limit": limit},
                timeout=self._to(3.0),
            ) as r:
                if r.status != 200:
                    await r.read()
                    return
                body = await r.json(content_type=None)
            ids = [m.get("msg_id") for m in body.get("messages", []) if m.get("msg_id") is not None]
            if ids:
                async with self.session.post(  # type: ignore[union-attr]
                    f"{self.broker}/topics/{quote(topic, safe='')}/ack", json={"msg_ids": ids},
                    timeout=self._to(3.0),
                ) as r2:
                    await r2.read()
        except Exception:
            pass
