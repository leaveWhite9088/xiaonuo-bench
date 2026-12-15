# -*- coding: utf-8 -*-
"""官方只读组件异步客户端封装（Broker / Cache / ObjectStore）。"""
from __future__ import annotations

import asyncio
import hashlib
import random
import time
from typing import Any
from urllib.parse import quote

import aiohttp


class BrokerCongestedError(Exception):
    """下游 Broker 返回 429 限流拥塞时抛出，用于向上游 HTTP 提交接口传导背压。"""

    def __init__(self, retry_after: int = 1) -> None:
        super().__init__(f"Broker congested (retry_after={retry_after}s)")
        self.retry_after = max(1, int(retry_after))


def _parse_retry_after(headers: Any, default: int = 1) -> int:
    raw = headers.get("Retry-After") if headers else None
    if raw is not None:
        try:
            val = int(float(str(raw).strip()))
            return max(1, val)
        except (ValueError, TypeError):
            pass
    return max(1, default)


class DownstreamClients:
    """统一管理对 Broker、Cache 与 ObjectStore 的连接池、重试、内容校验与健康度追踪。"""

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
        self._broker_congested_until: float = 0.0

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(limit=128, limit_per_host=64, keepalive_timeout=30.0)
            self._session = aiohttp.ClientSession(connector=connector)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    @property
    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            raise RuntimeError("DownstreamClients session not started")
        return self._session

    def broker_retry_after(self) -> int | None:
        rem = self._broker_congested_until - time.monotonic()
        if rem > 0:
            return max(1, int(rem) + (1 if rem % 1 > 0.05 else 0))
        return None

    # ------------------------------------------------------------------
    # Health checks
    # ------------------------------------------------------------------

    async def _probe_component(self, name: str, base_url: str, timeout_sec: float = 0.35) -> str:
        try:
            timeout = aiohttp.ClientTimeout(total=timeout_sec, connect=0.2)
            async with self.session.get(f"{base_url}/health", timeout=timeout) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, dict) and data.get("status") == "ok":
                        self.component_status[name] = "ok"
                        return "ok"
                self.component_status[name] = "down"
                self.component_errors[name] += 1
                return "down"
        except Exception:
            self.component_status[name] = "down"
            self.component_errors[name] += 1
            return "down"

    async def check_all_health(self) -> dict[str, str]:
        b_res, c_res, o_res = await asyncio.gather(
            self._probe_component("broker", self.broker_url, 0.5),
            self._probe_component("cache", self.cache_url, 0.25),
            self._probe_component("objectstore", self.objectstore_url, 0.5),
        )
        return {"broker": b_res, "cache": c_res, "objectstore": o_res}

    # ------------------------------------------------------------------
    # Cache (short timeout + tenant & version-pinned keys)
    # ------------------------------------------------------------------

    @staticmethod
    def _make_cache_key(tenant_id: str, namespace: str, entity_id: str, version: int) -> str:
        raw_key = f"sf:v2:{tenant_id}:{namespace}:{entity_id}:ver:{version}"
        return quote(raw_key, safe="")

    async def cache_get_versioned(
        self, tenant_id: str, namespace: str, entity_id: str, version: int
    ) -> tuple[dict[str, Any] | None, bool]:
        """读取租户+版本隔离缓存键。返回 (cached_dict_or_None, degraded_cache)。"""
        encoded = self._make_cache_key(tenant_id, namespace, entity_id, version)
        url = f"{self.cache_url}/kv/{encoded}"
        timeout = aiohttp.ClientTimeout(total=0.25, connect=0.15)
        try:
            async with self.session.get(url, timeout=timeout) as resp:
                if resp.status == 200:
                    payload = await resp.json(content_type=None)
                    self.component_status["cache"] = "ok"
                    val = payload.get("value") if isinstance(payload, dict) else None
                    if (
                        isinstance(val, dict)
                        and val.get("_ver") == version
                        and val.get("_tenant") == tenant_id
                    ):
                        data = dict(val.get("data", {}))
                        data["degraded_cache"] = False
                        return data, False
                    return None, False
                if resp.status == 404:
                    self.component_status["cache"] = "ok"
                    return None, False
                self.component_status["cache"] = "down"
                self.component_errors["cache"] += 1
                return None, True
        except Exception:
            self.component_status["cache"] = "down"
            self.component_errors["cache"] += 1
            return None, True

    async def cache_put_versioned(
        self,
        tenant_id: str,
        namespace: str,
        entity_id: str,
        version: int,
        data: dict[str, Any],
        ttl_sec: int = 30,
    ) -> bool:
        """回填租户+版本隔离缓存。返回是否成功（False 表示缓存降级）。"""
        encoded = self._make_cache_key(tenant_id, namespace, entity_id, version)
        url = f"{self.cache_url}/kv/{encoded}"
        clean_copy = dict(data)
        clean_copy["degraded_cache"] = False
        body = {
            "value": {"_ver": version, "_tenant": tenant_id, "data": clean_copy},
            "ttl_sec": ttl_sec,
        }
        timeout = aiohttp.ClientTimeout(total=0.25, connect=0.15)
        try:
            async with self.session.put(url, json=body, timeout=timeout) as resp:
                if resp.status in (200, 201):
                    self.component_status["cache"] = "ok"
                    return True
                self.component_status["cache"] = "down"
                self.component_errors["cache"] += 1
                return False
        except Exception:
            self.component_status["cache"] = "down"
            self.component_errors["cache"] += 1
            return False

    # ------------------------------------------------------------------
    # ObjectStore (Idempotency-Key + SHA-256 content verification on 504/timeout)
    # ------------------------------------------------------------------

    async def _verify_remote_object_content(
        self,
        bucket: str,
        key: str,
        expected_len: int,
        expected_sha256: str,
        expected_md5: str,
    ) -> bool:
        """当 PUT 超时或收到 504 未知回执时，流式拉取校验实际内容哈希，杜绝覆盖写旧值误判。"""
        url = f"{self.objectstore_url}/buckets/{quote(bucket, safe='')}/objects/{quote(key, safe='/')}"
        timeout = aiohttp.ClientTimeout(total=4.0, connect=1.0)
        try:
            async with self.session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    return False
                etag = (resp.headers.get("ETag") or "").strip().strip('"').lower()
                if etag and len(etag) in (32, 64):
                    cl = resp.headers.get("Content-Length")
                    if cl is not None and int(cl) == expected_len:
                        if etag in (expected_sha256.lower(), expected_md5.lower()):
                            await resp.release()
                            return True
                hasher = hashlib.sha256()
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > expected_len:
                        return False
                    hasher.update(chunk)
                return total == expected_len and hasher.hexdigest() == expected_sha256
        except Exception:
            return False

    async def put_object(
        self,
        bucket: str,
        key: str,
        body: bytes,
        sha256_hex: str | None = None,
        max_attempts: int = 30,
    ) -> dict[str, Any]:
        expected_sha256 = sha256_hex or hashlib.sha256(body).hexdigest()
        expected_md5 = hashlib.md5(body).hexdigest()
        expected_len = len(body)
        idem_key = f"put:{bucket}:{key}:{expected_sha256}"
        url = f"{self.objectstore_url}/buckets/{quote(bucket, safe='')}/objects/{quote(key, safe='/')}"
        headers = {
            "Idempotency-Key": idem_key,
            "Content-Type": "application/x-ndjson" if key.endswith(".ndjson") else "application/json",
        }

        for attempt in range(1, max_attempts + 1):
            unknown_receipt = False
            sleep_sec = min(2.0, 0.05 * (1.7 ** min(attempt, 8))) + random.uniform(0.0, 0.04)
            try:
                timeout = aiohttp.ClientTimeout(total=6.0, connect=1.5)
                async with self.session.put(url, data=body, headers=headers, timeout=timeout) as resp:
                    if resp.status in (200, 201):
                        info = await resp.json(content_type=None)
                        self.component_status["objectstore"] = "ok"
                        if isinstance(info, dict):
                            r_size = info.get("size")
                            r_etag = str(info.get("etag") or "").strip('"').lower()
                            size_ok = (r_size is None) or (int(r_size) == expected_len)
                            etag_ok = (not r_etag) or (len(r_etag) not in (32, 64)) or (
                                r_etag in (expected_sha256.lower(), expected_md5.lower())
                            )
                            if size_ok and etag_ok:
                                return info
                        # 若返回元数据与预期不符，走内容校验或重试
                        if await self._verify_remote_object_content(
                            bucket, key, expected_len, expected_sha256, expected_md5
                        ):
                            return info if isinstance(info, dict) else {}
                    elif resp.status == 429:
                        self.component_errors["objectstore"] += 1
                        sleep_sec = float(_parse_retry_after(resp.headers, 1))
                    elif resp.status == 504:
                        self.component_errors["objectstore"] += 1
                        unknown_receipt = True
                    else:
                        self.component_status["objectstore"] = "down"
                        self.component_errors["objectstore"] += 1
            except asyncio.TimeoutError:
                self.component_errors["objectstore"] += 1
                unknown_receipt = True
            except asyncio.CancelledError:
                raise
            except Exception:
                self.component_status["objectstore"] = "down"
                self.component_errors["objectstore"] += 1

            if unknown_receipt:
                if await self._verify_remote_object_content(
                    bucket, key, expected_len, expected_sha256, expected_md5
                ):
                    self.component_status["objectstore"] = "ok"
                    return {"bucket": bucket, "key": key, "size": expected_len, "etag": expected_sha256}

            if attempt == max_attempts:
                raise RuntimeError(f"ObjectStore PUT failed after {max_attempts} attempts: {key}")
            await asyncio.sleep(sleep_sec)

        raise RuntimeError(f"ObjectStore PUT exhausted: {key}")

    # ------------------------------------------------------------------
    # Broker (Idempotent DLQ publish + 429 congestion probe & drain)
    # ------------------------------------------------------------------

    async def probe_broker_admission(self, probe_id: str) -> None:
        """在接收新作业时探测 Broker 是否处于 429 拥塞，并在正常时异步排空探测消息。"""
        topic = "hub:admissions"
        url = f"{self.broker_url}/topics/{quote(topic, safe='')}/publish"
        headers = {"Idempotency-Key": f"admit:{probe_id}"}
        timeout = aiohttp.ClientTimeout(total=1.2, connect=0.4)

        for attempt in range(2):
            try:
                async with self.session.post(
                    url,
                    json={"payload": {"probe_id": probe_id, "ts": time.time()}},
                    headers=headers,
                    timeout=timeout,
                ) as resp:
                    if resp.status in (200, 201):
                        self._broker_congested_until = 0.0
                        self.component_status["broker"] = "ok"
                        asyncio.create_task(self._drain_admission_topic(topic))
                        return
                    if resp.status == 429:
                        retry_after = _parse_retry_after(resp.headers, 1)
                        self._broker_congested_until = time.monotonic() + retry_after
                        self.component_errors["broker"] += 1
                        raise BrokerCongestedError(retry_after)
                    self.component_errors["broker"] += 1
            except BrokerCongestedError:
                raise
            except asyncio.CancelledError:
                raise
            except Exception:
                self.component_errors["broker"] += 1
            if attempt == 0:
                await asyncio.sleep(0.05)

        # 若此前刚收到 429 且探测因超时未解除，仍维持剩余拥塞保护
        rem = self.broker_retry_after()
        if rem is not None:
            raise BrokerCongestedError(rem)

    async def _drain_admission_topic(self, topic: str) -> None:
        try:
            enc = quote(topic, safe="")
            timeout = aiohttp.ClientTimeout(total=1.0, connect=0.3)
            async with self.session.post(
                f"{self.broker_url}/topics/{enc}/consume?limit=32", timeout=timeout
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    msgs = data.get("messages", []) if isinstance(data, dict) else []
                    msg_ids = [m["msg_id"] for m in msgs if isinstance(m, dict) and "msg_id" in m]
                    if msg_ids:
                        async with self.session.post(
                            f"{self.broker_url}/topics/{enc}/ack",
                            json={"msg_ids": msg_ids},
                            timeout=timeout,
                        ):
                            pass
        except Exception:
            pass

    async def publish_dlq_record(
        self,
        job_id: str,
        dlq_record: dict[str, Any],
        max_attempts: int = 30,
    ) -> None:
        topic = f"dlq:{job_id}"
        url = f"{self.broker_url}/topics/{quote(topic, safe='')}/publish"
        dlq_id = dlq_record["dlq_id"]
        headers = {"Idempotency-Key": f"dlq:{job_id}:{dlq_id}"}

        for attempt in range(1, max_attempts + 1):
            sleep_sec = min(2.0, 0.05 * (1.7 ** min(attempt, 8))) + random.uniform(0.0, 0.04)
            try:
                timeout = aiohttp.ClientTimeout(total=4.0, connect=1.0)
                async with self.session.post(
                    url,
                    json={"payload": dlq_record},
                    headers=headers,
                    timeout=timeout,
                ) as resp:
                    if resp.status in (200, 201):
                        self._broker_congested_until = 0.0
                        self.component_status["broker"] = "ok"
                        return
                    if resp.status == 429:
                        retry_after = _parse_retry_after(resp.headers, 1)
                        self._broker_congested_until = time.monotonic() + retry_after
                        self.component_errors["broker"] += 1
                        sleep_sec = float(retry_after)
                    else:
                        self.component_status["broker"] = "down"
                        self.component_errors["broker"] += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                self.component_status["broker"] = "down"
                self.component_errors["broker"] += 1

            if attempt == max_attempts:
                raise RuntimeError(f"Broker DLQ publish failed after {max_attempts} attempts: {dlq_id}")
            await asyncio.sleep(sleep_sec)
