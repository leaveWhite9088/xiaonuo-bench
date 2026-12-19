# -*- coding: utf-8 -*-
"""异步下游中间件客户端：Broker、Cache（带版本围栏与快速降级自愈）与 ObjectStore（SHA-256 校验容错）。"""
from __future__ import annotations

import asyncio
import hashlib
import random
import time
from typing import Any
from urllib.parse import quote

import aiohttp


def _quote_key_path(key: str) -> str:
    """保留 '/' 分隔符，对每段路径进行严格 URL 编码。"""
    return "/".join(quote(seg, safe="") for seg in key.split("/"))


def _parse_retry_after(raw: str | None, default: int = 1) -> int:
    if not raw:
        return default
    try:
        val = int(float(raw.strip()))
        return max(1, min(val, 60))
    except (ValueError, TypeError):
        return default


class BrokerClient:
    """官方只读 Broker HTTP 客户端。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession, timeout_sec: float = 4.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=timeout_sec)
        self._health_timeout = aiohttp.ClientTimeout(total=1.0)
        self.status = "ok"
        self.errors = 0

    async def health(self) -> bool:
        try:
            async with self._session.get(f"{self.base_url}/health", timeout=self._health_timeout) as resp:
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
        max_attempts: int = 5,
        fail_fast_on_429: bool = False,
    ) -> tuple[str, Any]:
        """发布消息至 Broker。

        返回:
          - ("ok", resp_json)
          - ("backpressure", retry_after_int)
          - ("error", message)
        """
        url = f"{self.base_url}/topics/{quote(topic, safe='')}/publish"
        headers = {"Idempotency-Key": idempotency_key}
        body = {"payload": payload}
        last_err = "unknown error"

        for attempt in range(max_attempts):
            try:
                async with self._session.post(url, json=body, headers=headers, timeout=self._timeout) as resp:
                    if resp.status in (200, 201):
                        self.status = "ok"
                        try:
                            data = await resp.json()
                        except Exception:
                            data = {}
                        return "ok", data
                    if resp.status == 429:
                        retry_after = _parse_retry_after(resp.headers.get("Retry-After"), default=1)
                        self.errors += 1
                        if fail_fast_on_429:
                            return "backpressure", retry_after
                        last_err = f"HTTP 429 (Retry-After={retry_after})"
                        if attempt + 1 < max_attempts:
                            await asyncio.sleep(min(float(retry_after), 0.25 * (2 ** attempt)) + random.uniform(0, 0.05))
                            continue
                        return "backpressure", retry_after
                    if resp.status in (500, 502, 503, 504):
                        self.errors += 1
                        self.status = "down" if resp.status == 503 else self.status
                        last_err = f"HTTP {resp.status}"
                        if attempt + 1 < max_attempts:
                            await asyncio.sleep(min(1.5, 0.08 * (2 ** attempt)) + random.uniform(0, 0.04))
                            continue
                        return "error", last_err
                    text = await resp.text()
                    self.errors += 1
                    return "error", f"HTTP {resp.status}: {text[:200]}"
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                self.errors += 1
                self.status = "down"
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt + 1 < max_attempts:
                    await asyncio.sleep(min(1.5, 0.08 * (2 ** attempt)) + random.uniform(0, 0.04))
                    continue
        return "error", last_err

    async def consume_and_ack(self, topic: str, limit: int = 16) -> int:
        """消费并确认内部调度 topic（防止 Broker 队列无限积压）。"""
        t_enc = quote(topic, safe="")
        try:
            async with self._session.post(
                f"{self.base_url}/topics/{t_enc}/consume?limit={int(limit)}",
                timeout=self._timeout,
            ) as resp:
                if resp.status != 200:
                    return 0
                data = await resp.json()
            msgs = data.get("messages") or []
            msg_ids = [m["msg_id"] for m in msgs if isinstance(m, dict) and m.get("msg_id")]
            if not msg_ids:
                return 0
            async with self._session.post(
                f"{self.base_url}/topics/{t_enc}/ack",
                json={"msg_ids": msg_ids},
                timeout=self._timeout,
            ) as resp:
                if resp.status == 200:
                    self.status = "ok"
                    return len(msg_ids)
        except Exception:
            pass
        return 0


class CacheClient:
    """官方只读 Cache HTTP 客户端：短超时快速降级、版本围栏防旧值回填与快速自愈。"""

    def __init__(
        self,
        base_url: str,
        session: aiohttp.ClientSession,
        timeout_sec: float = 0.35,
        breaker_cooldown_sec: float = 0.30,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=timeout_sec)
        self._breaker_cooldown = breaker_cooldown_sec
        self._open_until = 0.0
        self.status = "ok"
        self.errors = 0
        self._expected_ver: dict[str, int] = {}
        self._key_locks: dict[str, asyncio.Lock] = {}

    def _key_lock(self, key: str) -> asyncio.Lock:
        lock = self._key_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._key_locks[key] = lock
        return lock

    def _mark_ok(self) -> None:
        self._open_until = 0.0
        self.status = "ok"

    def _mark_down(self) -> None:
        self.errors += 1
        self.status = "down"
        self._open_until = time.monotonic() + self._breaker_cooldown

    def is_circuit_open(self) -> bool:
        return time.monotonic() < self._open_until

    def bump_expected_version(self, key: str, version: int) -> None:
        cur = self._expected_ver.get(key, 0)
        if version > cur:
            self._expected_ver[key] = version

    async def health(self) -> bool:
        """健康检查始终直探 Cache，一旦恢复立即重置熔断器。"""
        try:
            async with self._session.get(f"{self.base_url}/health", timeout=self._timeout) as resp:
                if resp.status == 200:
                    self._mark_ok()
                    return True
                self._mark_down()
                return False
        except Exception:
            self._mark_down()
            return False

    async def get_versioned(self, key: str, *, min_version: int = 0) -> tuple[Any | None, bool, bool]:
        """读取版本化缓存。返回 (value_or_None, hit, degraded)。"""
        if self.is_circuit_open():
            return None, False, True
        url = f"{self.base_url}/kv/{quote(key, safe='')}"
        try:
            async with self._session.get(url, timeout=self._timeout) as resp:
                if resp.status == 404:
                    self._mark_ok()
                    return None, False, False
                if resp.status == 200:
                    self._mark_ok()
                    envelope = await resp.json()
                    raw_val = envelope.get("value") if isinstance(envelope, dict) else None
                    if not isinstance(raw_val, dict) or "_ver" not in raw_val or "data" not in raw_val:
                        return None, False, False
                    cached_ver = int(raw_val["_ver"])
                    floor_ver = max(min_version, self._expected_ver.get(key, 0))
                    if floor_ver > 0 and cached_ver < floor_ver:
                        # 过期版本视为未命中，绝不返回旧数据
                        return None, False, False
                    return raw_val["data"], True, False
                self._mark_down()
                return None, False, True
        except Exception:
            self._mark_down()
            return None, False, True

    async def put_versioned(self, key: str, version: int, data: Any, *, ttl_sec: int = 60) -> bool:
        """带版本围栏的序列化写缓存，防止并发旧值回填。返回是否成功（False 表示降级或已跳过）。"""
        if self.is_circuit_open():
            return False
        floor = self._expected_ver.get(key, 0)
        if version < floor:
            return True  # 已被更新版本淘汰，正常丢弃

        lock = self._key_lock(key)
        async with lock:
            if version < self._expected_ver.get(key, 0):
                return True
            if self.is_circuit_open():
                return False
            url = f"{self.base_url}/kv/{quote(key, safe='')}"
            body = {"value": {"_ver": int(version), "data": data}, "ttl_sec": int(ttl_sec)}
            try:
                async with self._session.put(url, json=body, timeout=self._timeout) as resp:
                    if resp.status in (200, 201, 204):
                        self._mark_ok()
                        return True
                    self._mark_down()
                    return False
            except Exception:
                self._mark_down()
                return False

    async def invalidate(self, key: str, new_version: int) -> None:
        """同步推进版本围栏并串行删除旧缓存键。"""
        self.bump_expected_version(key, new_version)
        if self.is_circuit_open():
            return
        lock = self._key_lock(key)
        async with lock:
            if self._expected_ver.get(key, 0) > new_version:
                return
            url = f"{self.base_url}/kv/{quote(key, safe='')}"
            try:
                async with self._session.delete(url, timeout=self._timeout) as resp:
                    if resp.status in (200, 204, 404):
                        self._mark_ok()
                    else:
                        self._mark_down()
            except Exception:
                self._mark_down()


class ObjectStoreClient:
    """官方只读 ObjectStore HTTP 客户端：幂等退避重试 + 未知回执全文 SHA-256 校验。"""

    def __init__(self, base_url: str, session: aiohttp.ClientSession, timeout_sec: float = 5.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=timeout_sec)
        self._health_timeout = aiohttp.ClientTimeout(total=1.0)
        self.status = "ok"
        self.errors = 0

    async def health(self) -> bool:
        try:
            async with self._session.get(f"{self.base_url}/health", timeout=self._health_timeout) as resp:
                ok = resp.status == 200
                self.status = "ok" if ok else "down"
                if not ok:
                    self.errors += 1
                return ok
        except Exception:
            self.status = "down"
            self.errors += 1
            return False

    async def _verify_remote_sha256(self, url: str, expected_sha256: str) -> bool:
        """通过流式 GET 计算远端对象完整 SHA-256，防止覆盖写 504 时同长度旧版本误判成功。"""
        try:
            async with self._session.get(url, timeout=self._timeout) as resp:
                if resp.status != 200:
                    return False
                hasher = hashlib.sha256()
                async for chunk in resp.content.iter_chunked(65536):
                    hasher.update(chunk)
                return hasher.hexdigest() == expected_sha256
        except Exception:
            return False

    async def put_object_verified(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/x-ndjson",
        idempotency_key: str | None = None,
        max_attempts: int = 8,
    ) -> tuple[bool, str]:
        """写入对象并保证内容完整落盘（覆盖写遇到 504/超时均通过全文 SHA-256 校验）。"""
        expected_sha = hashlib.sha256(data).hexdigest()
        idem = idempotency_key or f"sf:{bucket}:{key}:{expected_sha[:20]}"
        url = f"{self.base_url}/buckets/{quote(bucket, safe='')}/objects/{_quote_key_path(key)}"
        headers = {
            "Content-Type": content_type,
            "Idempotency-Key": idem,
        }
        last_err = "unknown error"

        for attempt in range(max_attempts):
            ambiguous = False
            try:
                async with self._session.put(url, data=data, headers=headers, timeout=self._timeout) as resp:
                    if resp.status in (200, 201, 204):
                        self.status = "ok"
                        try:
                            info = await resp.json()
                        except Exception:
                            info = {}
                        remote_size = info.get("size") if isinstance(info, dict) else None
                        if isinstance(remote_size, int) and remote_size != len(data):
                            self.errors += 1
                            last_err = f"size mismatch: remote={remote_size} expected={len(data)}"
                        else:
                            return True, ""
                    elif resp.status in (502, 504):
                        self.errors += 1
                        last_err = f"HTTP {resp.status} (ambiguous write)"
                        ambiguous = True
                    elif resp.status in (429, 500, 503):
                        self.errors += 1
                        if resp.status == 503:
                            self.status = "down"
                        ra = _parse_retry_after(resp.headers.get("Retry-After"), default=1)
                        last_err = f"HTTP {resp.status}"
                        if attempt + 1 < max_attempts:
                            wait_s = min(2.0, 0.1 * (2 ** attempt)) if resp.status != 429 else min(float(ra), 1.5)
                            await asyncio.sleep(wait_s + random.uniform(0, 0.05))
                            continue
                        return False, last_err
                    else:
                        self.errors += 1
                        text = await resp.text()
                        return False, f"HTTP {resp.status}: {text[:200]}"
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                self.errors += 1
                self.status = "down"
                last_err = f"{type(exc).__name__}: {exc}"
                ambiguous = True

            if ambiguous:
                # 未知回执：回读全文校验 SHA-256，确认本次内容是否已真实落盘
                if await self._verify_remote_sha256(url, expected_sha):
                    self.status = "ok"
                    return True, ""

            if attempt + 1 < max_attempts:
                await asyncio.sleep(min(2.0, 0.1 * (2 ** attempt)) + random.uniform(0, 0.05))

        return False, last_err
