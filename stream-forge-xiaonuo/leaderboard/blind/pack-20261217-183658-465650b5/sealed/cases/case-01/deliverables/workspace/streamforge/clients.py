# -*- coding: utf-8 -*-
"""下游官方只读组件（Broker / Cache / ObjectStore）异步容错客户端。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any
from urllib.parse import quote

import aiohttp


class DownstreamCongestedError(Exception):
    def __init__(self, message: str, retry_after: int = 2) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class DownstreamClients:
    """统一管理与 Broker / Cache / ObjectStore 的连接池、幂等重试、超时未知回执内容哈希核验及缓存降级自愈。"""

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

        self._session: aiohttp.ClientSession | None = None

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
        self.broker_congested_until: float = 0.0
        self.broker_retry_after: int = 2

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=128, enable_cleanup_closed=True)
            self._session = aiohttp.ClientSession(connector=connector)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=128, enable_cleanup_closed=True)
            self._session = aiohttp.ClientSession(connector=connector)
        return self._session

    def is_broker_congested(self) -> tuple[bool, int]:
        rem = self.broker_congested_until - time.monotonic()
        if rem > 0:
            return True, max(1, int(self.broker_retry_after))
        return False, 1

    async def probe_broker_writable(self) -> tuple[bool, int]:
        """快速探测 Broker 是否处于满队列拥塞（避免接收新作业后无法投递）。"""
        congested, ra = self.is_broker_congested()
        if congested:
            return False, ra
        sess = self._ensure_session()
        try:
            async with sess.get(
                f"{self.broker_url}/health",
                timeout=aiohttp.ClientTimeout(total=1.2),
            ) as resp:
                if resp.status == 429:
                    ra_hdr = resp.headers.get("Retry-After", "2")
                    ra_val = int(ra_hdr) if str(ra_hdr).isdigit() else 2
                    self.broker_retry_after = max(1, ra_val)
                    self.broker_congested_until = time.monotonic() + min(1.5, float(self.broker_retry_after))
                    return False, self.broker_retry_after
                if resp.status == 200:
                    self.component_status["broker"] = "ok"
                    return True, 1
        except Exception:
            self.component_errors["broker"] += 1
            self.component_status["broker"] = "down"
        return True, 1

    async def check_health(self) -> dict[str, str]:
        sess = self._ensure_session()

        async def _probe(name: str, base_url: str, timeout_sec: float) -> tuple[str, str]:
            try:
                async with sess.get(
                    f"{base_url}/health",
                    timeout=aiohttp.ClientTimeout(total=timeout_sec),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("status") == "ok":
                            self.component_status[name] = "ok"
                            return name, "ok"
            except Exception:
                pass
            self.component_errors[name] += 1
            self.component_status[name] = "down"
            return name, "down"

        results = await asyncio.gather(
            _probe("broker", self.broker_url, 1.2),
            _probe("cache", self.cache_url, 0.45),
            _probe("objectstore", self.objectstore_url, 1.2),
        )
        return dict(results)

    # -------------------- Cache（短超时降级 + 版本化防旧值回填） --------------------

    async def cache_get_versioned(self, key: str, min_version: int) -> tuple[dict[str, Any] | None, bool]:
        """
        读取版本化缓存，返回 (cached_payload_or_None, degraded_cache_bool)。
        - 若 Cache 不可达 / 超时 / HTTP 5xx：快速降级返回 (None, True)
        - 若 Cache 正常返回 404 或内部版本低于 min_version：返回 (None, False)
        - 若命中且版本 >= min_version：返回 (payload, False)
        """
        sess = self._ensure_session()
        encoded_key = quote(key, safe="")
        try:
            async with sess.get(
                f"{self.cache_url}/kv/{encoded_key}",
                timeout=aiohttp.ClientTimeout(total=0.45),
            ) as resp:
                if resp.status == 200:
                    self.component_status["cache"] = "ok"
                    body = await resp.json()
                    wrapped = body.get("value")
                    if isinstance(wrapped, dict) and "_ver" in wrapped and "payload" in wrapped:
                        if int(wrapped["_ver"]) >= int(min_version) and isinstance(wrapped["payload"], dict):
                            return dict(wrapped["payload"]), False
                    return None, False
                if resp.status == 404:
                    self.component_status["cache"] = "ok"
                    return None, False
                self.component_errors["cache"] += 1
                self.component_status["cache"] = "down"
                return None, True
        except Exception:
            self.component_errors["cache"] += 1
            self.component_status["cache"] = "down"
            return None, True

    async def cache_put_versioned(self, key: str, payload: dict[str, Any], version: int, ttl_sec: int = 60) -> bool:
        """
        回填版本化缓存。写入前若发生并发更新，更高版本在读取侧会直接淘汰低版本，避免旧值污染。
        返回 degraded_cache_bool（True 表示本次 Cache 异常降级，False 表示 Cache 正常）。
        """
        sess = self._ensure_session()
        encoded_key = quote(key, safe="")
        clean_payload = dict(payload)
        clean_payload.pop("degraded_cache", None)
        wrapped = {"_ver": int(version), "payload": clean_payload}
        try:
            async with sess.put(
                f"{self.cache_url}/kv/{encoded_key}",
                json={"value": wrapped, "ttl_sec": ttl_sec},
                timeout=aiohttp.ClientTimeout(total=0.45),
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

    async def cache_invalidate(self, key: str) -> None:
        sess = self._ensure_session()
        encoded_key = quote(key, safe="")
        try:
            async with sess.delete(
                f"{self.cache_url}/kv/{encoded_key}",
                timeout=aiohttp.ClientTimeout(total=0.35),
            ) as resp:
                if resp.status in (200, 404):
                    self.component_status["cache"] = "ok"
        except Exception:
            self.component_errors["cache"] += 1
            self.component_status["cache"] = "down"

    # -------------------- ObjectStore（超时未知回执必须核验内容 SHA-256，绝不只比长度！） --------------------

    async def verify_object_content_hash(self, key: str, expected_sha256: str, expected_len: int) -> bool:
        """
        当 PUT 遇到 504 / 超时未知回执时，回读对象并完整校验字节长度与 SHA-256 内容哈希！
        这保证了覆盖写（如 summary.json 新旧长度偶然一致但内容已变）绝不会因只比长度而误判成功漏写新版本！
        """
        sess = self._ensure_session()
        encoded_key = "/".join(quote(seg, safe="") for seg in key.split("/"))
        url = f"{self.objectstore_url}/buckets/{quote(self.bucket, safe='')}/objects/{encoded_key}"
        try:
            async with sess.get(url, timeout=aiohttp.ClientTimeout(total=3.0)) as resp:
                if resp.status != 200:
                    return False
                h = hashlib.sha256()
                total_len = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total_len += len(chunk)
                    h.update(chunk)
                return total_len == expected_len and h.hexdigest() == expected_sha256
        except Exception:
            return False

    async def put_object_idempotent(
        self,
        *,
        key: str,
        data: bytes,
        idem_key: str,
        content_type: str = "application/x-ndjson",
        max_attempts: int = 8,
    ) -> dict[str, Any]:
        """
        可靠幂等写入 ObjectStore：
        - 每次写入对于确定内容附带包含内容哈希指纹的 Idempotency-Key，因此覆盖写不同版本使用不同 Idempotency-Key；
        - 遇到 504 / 客户端超时等未知回执时，先通过 verify_object_content_hash 核验远端对象完整 SHA-256 哈希，
          仅当长度与 SHA-256 完全吻合才确认落盘成功，否则退避重试重新 PUT！
        """
        sess = self._ensure_session()
        expected_sha256 = hashlib.sha256(data).hexdigest()
        expected_len = len(data)
        # 将内容哈希前 16 位拼入幂等键，确保同一 key（如 summary.json）覆盖写新内容时绝不复用旧内容的幂等缓存
        versioned_idem_key = f"{idem_key}:{expected_sha256[:16]}"
        encoded_key = "/".join(quote(seg, safe="") for seg in key.split("/"))
        url = f"{self.objectstore_url}/buckets/{quote(self.bucket, safe='')}/objects/{encoded_key}"

        backoff = 0.08
        last_err: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            ambiguous_timeout = False
            try:
                async with sess.put(
                    url,
                    data=data,
                    headers={
                        "Idempotency-Key": versioned_idem_key,
                        "Content-Type": content_type,
                    },
                    timeout=aiohttp.ClientTimeout(total=4.0),
                ) as resp:
                    if resp.status in (200, 201):
                        res = await resp.json()
                        # 若服务端返回了 etag/size，也做二次核验防止旧幂等回执混淆
                        srv_size = res.get("size")
                        srv_etag = str(res.get("etag", "")).strip('"').lower()
                        size_ok = (srv_size is None) or (int(srv_size) == expected_len)
                        etag_ok = (not srv_etag) or (
                            srv_etag == expected_sha256
                            or srv_etag == hashlib.md5(data).hexdigest()
                            or expected_sha256.startswith(srv_etag)
                        )
                        if size_ok and etag_ok:
                            self.component_status["objectstore"] = "ok"
                            return res
                        # 若返回的长度或哈希与预期不一致，核验实际存储内容
                        if await self.verify_object_content_hash(key, expected_sha256, expected_len):
                            self.component_status["objectstore"] = "ok"
                            return res
                    elif resp.status == 504:
                        ambiguous_timeout = True
                        self.component_errors["objectstore"] += 1
                    else:
                        self.component_errors["objectstore"] += 1
                        self.component_status["objectstore"] = "down"
                        txt = await resp.text()
                        last_err = RuntimeError(f"ObjectStore PUT status={resp.status}: {txt[:200]}")
            except asyncio.TimeoutError as e:
                ambiguous_timeout = True
                self.component_errors["objectstore"] += 1
                last_err = e
            except Exception as e:
                self.component_errors["objectstore"] += 1
                self.component_status["objectstore"] = "down"
                last_err = e

            if ambiguous_timeout:
                if await self.verify_object_content_hash(key, expected_sha256, expected_len):
                    self.component_status["objectstore"] = "ok"
                    return {
                        "bucket": self.bucket,
                        "key": key,
                        "size": expected_len,
                        "etag": expected_sha256,
                    }

            if attempt < max_attempts:
                await asyncio.sleep(min(1.5, backoff))
                backoff *= 1.8

        raise RuntimeError(f"ObjectStore 写入重试耗尽 ({key}): {last_err}")

    async def list_objects(self, prefix: str) -> list[dict[str, Any]]:
        """列举 ObjectStore 中指定前缀的全部对象，用于老库在途作业无损接管核对。"""
        sess = self._ensure_session()
        all_objs: list[dict[str, Any]] = []
        offset = 0
        limit = 200
        while True:
            url = (
                f"{self.objectstore_url}/buckets/{quote(self.bucket, safe='')}/objects"
                f"?prefix={quote(prefix, safe='')}&limit={limit}&offset={offset}"
            )
            try:
                async with sess.get(url, timeout=aiohttp.ClientTimeout(total=3.0)) as resp:
                    if resp.status != 200:
                        break
                    data = await resp.json()
                    objs = data.get("objects") or []
                    all_objs.extend(objs)
                    total = int(data.get("total", len(objs)))
                    offset += len(objs)
                    if not objs or offset >= total:
                        break
            except Exception:
                break
        return all_objs

    async def get_object_text(self, key: str) -> str | None:
        sess = self._ensure_session()
        encoded_key = "/".join(quote(seg, safe="") for seg in key.split("/"))
        url = f"{self.objectstore_url}/buckets/{quote(self.bucket, safe='')}/objects/{encoded_key}"
        try:
            async with sess.get(url, timeout=aiohttp.ClientTimeout(total=4.0)) as resp:
                if resp.status != 200:
                    return None
                return await resp.text(encoding="utf-8", errors="replace")
        except Exception:
            return None

    # -------------------- Broker（幂等发布 + 429 背压感知 + 退避重试） --------------------

    async def publish_broker_idempotent(
        self,
        *,
        topic: str,
        payload: dict[str, Any],
        idem_key: str,
        max_attempts: int = 8,
        raise_on_congestion: bool = False,
    ) -> dict[str, Any]:
        sess = self._ensure_session()
        encoded_topic = quote(topic, safe="")
        url = f"{self.broker_url}/topics/{encoded_topic}/publish"
        backoff = 0.08
        last_err: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                async with sess.post(
                    url,
                    json={"payload": payload},
                    headers={"Idempotency-Key": idem_key},
                    timeout=aiohttp.ClientTimeout(total=3.0),
                ) as resp:
                    if resp.status in (200, 201):
                        self.component_status["broker"] = "ok"
                        self.broker_congested_until = 0.0
                        return await resp.json()
                    if resp.status == 429:
                        ra_hdr = resp.headers.get("Retry-After", "1")
                        ra_val = int(ra_hdr) if str(ra_hdr).isdigit() else 1
                        ra_val = max(1, ra_val)
                        self.broker_retry_after = ra_val
                        self.broker_congested_until = time.monotonic() + min(2.0, float(ra_val))
                        if raise_on_congestion:
                            raise DownstreamCongestedError("Broker queue full (429)", retry_after=ra_val)
                        await asyncio.sleep(min(1.2, max(0.15, float(ra_val) * 0.4)))
                        continue
                    self.component_errors["broker"] += 1
                    self.component_status["broker"] = "down"
                    txt = await resp.text()
                    last_err = RuntimeError(f"Broker publish status={resp.status}: {txt[:200]}")
            except DownstreamCongestedError:
                raise
            except Exception as e:
                self.component_errors["broker"] += 1
                self.component_status["broker"] = "down"
                last_err = e

            if attempt < max_attempts:
                await asyncio.sleep(min(1.5, backoff))
                backoff *= 1.8

        raise RuntimeError(f"Broker 发布重试耗尽 ({topic}): {last_err}")
