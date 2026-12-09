#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""官方只读多进程中间件：对象存储模拟服务（ObjectStore Service）。

特性：
- 独立进程运行，通过 HTTP 提供按 bucket/key 持久化落盘、流式读取、前缀分页列表与 Idempotency-Key 支持；
- 真实落盘至独立数据目录，支持大对象流式分块下载（便于验证 CLI 端流式消费防爆内存）；
- 内置管理密钥保护的故障注入控制面（支持瞬时 503/500、延迟抖动与 fail_next）。
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import hashlib
from pathlib import Path
import random
import shutil
import sys
from typing import Any

from aiohttp import web

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_rel_path(bucket: str, key: str) -> tuple[str, str]:
    b = bucket.strip().strip("/")
    k = key.strip().lstrip("/")
    if not b or not k or ".." in Path(b).parts or ".." in Path(k).parts or "\\" in b or "\\" in k:
        raise ValueError("invalid bucket or key")
    return b, k


class ObjectStoreState:
    def __init__(self, data_dir: Path, admin_token: str) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.admin_token = admin_token
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.reset(wipe_disk=False)

    def reset(self, wipe_disk: bool = True) -> None:
        if wipe_disk and self.data_dir.exists():
            for p in self.data_dir.iterdir():
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    try:
                        p.unlink()
                    except OSError:
                        pass
        self.meta: dict[tuple[str, str], dict[str, Any]] = {}
        self.idempotency: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.stats = {
            "puts": 0,
            "gets": 0,
            "heads": 0,
            "lists": 0,
            "deletes": 0,
            "deduped_puts": 0,
            "overwritten_puts": 0,
            "bytes_written": 0,
            "bytes_read": 0,
            "injected_errors": 0,
            "injected_504_after_write": 0,
        }
        self.fault: dict[str, Any] = {
            "mode": "none",
            "delay_ms": 0,
            "fail_rate": 0.0,
            "fail_next": 0,
            "fail_every_n": 0,
            "write_only": False,
            "get_delay_ms": 0,
            "stream_chunk_delay_ms": 0,
            "slow_key_prefix": None,
        }
        self._fault_req_seq = 0
        self.rng = random.Random(20261201)

    def object_path(self, bucket: str, key: str) -> Path:
        b, k = _safe_rel_path(bucket, key)
        p = (self.data_dir / b / k).resolve()
        if not str(p).startswith(str(self.data_dir)):
            raise ValueError("path traversal")
        return p

    async def maybe_inject_fault(self, *, is_write: bool) -> web.Response | None:
        mode = self.fault.get("mode", "none")
        if mode in ("none", "504_after_write"):
            return None
        if self.fault.get("write_only") and not is_write:
            return None
        delay_ms = int(self.fault.get("delay_ms") or 0)
        if delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000.0)
        if mode == "latency":
            return None

        should_fail = False
        fail_every_n = int(self.fault.get("fail_every_n") or 0)
        if int(self.fault.get("fail_next") or 0) > 0:
            self.fault["fail_next"] = int(self.fault["fail_next"]) - 1
            if self.fault["fail_next"] == 0 and float(self.fault.get("fail_rate") or 0.0) <= 0.0 and fail_every_n <= 0:
                self.fault["mode"] = "none"
            should_fail = True
        elif fail_every_n > 0:
            self._fault_req_seq += 1
            if self._fault_req_seq % fail_every_n == 0:
                should_fail = True
        elif float(self.fault.get("fail_rate") or 0.0) > 0.0:
            if self.rng.random() < float(self.fault["fail_rate"]):
                should_fail = True
        elif mode in ("503", "500"):
            should_fail = True

        if should_fail:
            self.stats["injected_errors"] += 1
            status = 500 if mode == "500" else 503
            return web.json_response(
                {"error": "objectstore_transient_error", "message": f"injected {status}"},
                status=status,
                headers={"Retry-After": "1"},
            )
        return None

    async def maybe_inject_504_after_write(self) -> web.Response | None:
        """在数据已真实落盘后确定性注入 504 Gateway Timeout，模拟写超时未知回执场景。"""
        if self.fault.get("mode") != "504_after_write":
            return None
        delay_ms = int(self.fault.get("delay_ms") or 0)
        if delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000.0)

        should_fail = False
        fail_every_n = int(self.fault.get("fail_every_n") or 0)
        if int(self.fault.get("fail_next") or 0) > 0:
            self.fault["fail_next"] = int(self.fault["fail_next"]) - 1
            if self.fault["fail_next"] == 0 and fail_every_n <= 0:
                self.fault["mode"] = "none"
            should_fail = True
        elif fail_every_n > 0:
            self._fault_req_seq += 1
            if self._fault_req_seq % fail_every_n == 0:
                should_fail = True
        else:
            should_fail = True

        if should_fail:
            self.stats["injected_errors"] += 1
            self.stats["injected_504_after_write"] += 1
            return web.json_response(
                {"error": "gateway_timeout", "message": "upstream write timed out after commit"},
                status=504,
                headers={"Retry-After": "1"},
            )
        return None


def build_app(state: ObjectStoreState, shutdown_event: asyncio.Event) -> web.Application:
    app = web.Application(client_max_size=64 * 1024 * 1024)

    def _check_admin(req: web.Request) -> bool:
        return req.headers.get("X-Admin-Token", "") == state.admin_token

    async def health(req: web.Request) -> web.Response:
        if (
            state.fault.get("mode") == "503"
            and not state.fault.get("fail_next")
            and not state.fault.get("fail_rate")
            and not state.fault.get("fail_every_n")
            and not state.fault.get("write_only")
        ):
            return web.json_response({"status": "down", "service": "objectstore"}, status=503)
        return web.json_response({"status": "ok", "service": "objectstore", "objects": len(state.meta)})

    async def put_object(req: web.Request) -> web.Response:
        fault_resp = await state.maybe_inject_fault(is_write=True)
        if fault_resp is not None:
            return fault_resp
        bucket = req.match_info["bucket"]
        key = req.match_info["key"]
        try:
            b, k = _safe_rel_path(bucket, key)
            dest = state.object_path(b, k)
        except ValueError:
            return web.json_response({"error": "invalid_path"}, status=400)

        idem_key = (req.headers.get("Idempotency-Key") or "").strip()
        if idem_key and (b, k, idem_key) in state.idempotency and dest.is_file():
            state.stats["deduped_puts"] += 1
            return web.json_response(state.idempotency[(b, k, idem_key)], status=200)

        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return web.json_response({"error": "invalid_path", "message": str(e)[:200]}, status=400)
        tmp = dest.with_suffix(dest.suffix + f".tmp.{random.randint(1000, 999999)}")
        h = hashlib.sha256()
        total_size = 0
        try:
            with tmp.open("wb") as f:
                async for chunk in req.content.iter_chunked(65536):
                    f.write(chunk)
                    h.update(chunk)
                    total_size += len(chunk)
            tmp.replace(dest)
        except OSError as e:
            return web.json_response({"error": "invalid_path", "message": str(e)[:200]}, status=400)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

        etag = h.hexdigest()
        meta = {
            "bucket": b,
            "key": k,
            "size": total_size,
            "etag": etag,
            "content_type": req.headers.get("Content-Type", "application/octet-stream"),
            "updated_at": _now_iso(),
        }
        already_existed = (b, k) in state.meta
        state.meta[(b, k)] = meta
        state.stats["puts"] += 1
        if already_existed:
            state.stats["overwritten_puts"] += 1
        state.stats["bytes_written"] += total_size
        if idem_key:
            state.idempotency[(b, k, idem_key)] = meta
        after_fault = await state.maybe_inject_504_after_write()
        if after_fault is not None:
            return after_fault
        return web.json_response(meta, status=200)

    async def get_object(req: web.Request) -> web.StreamResponse:
        fault_resp = await state.maybe_inject_fault(is_write=False)
        if fault_resp is not None:
            return fault_resp
        bucket = req.match_info["bucket"]
        key = req.match_info["key"]
        try:
            b, k = _safe_rel_path(bucket, key)
            dest = state.object_path(b, k)
        except ValueError:
            return web.json_response({"error": "invalid_path"}, status=400)
        if not dest.is_file():
            return web.json_response({"error": "not_found", "bucket": b, "key": k}, status=404)

        slow_prefix = state.fault.get("slow_key_prefix")
        apply_slow = (not slow_prefix) or k.startswith(str(slow_prefix))
        get_delay_ms = int(state.fault.get("get_delay_ms") or 0) if apply_slow else 0
        chunk_delay_ms = int(state.fault.get("stream_chunk_delay_ms") or 0) if apply_slow else 0
        if get_delay_ms > 0:
            await asyncio.sleep(get_delay_ms / 1000.0)

        meta = state.meta.get((b, k)) or {}
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": meta.get("content_type", "application/octet-stream"),
                "ETag": meta.get("etag", ""),
                "Content-Length": str(dest.stat().st_size),
            },
        )
        await resp.prepare(req)
        with dest.open("rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                if chunk_delay_ms > 0:
                    await asyncio.sleep(chunk_delay_ms / 1000.0)
                await resp.write(chunk)
                state.stats["bytes_read"] += len(chunk)
        await resp.write_eof()
        state.stats["gets"] += 1
        return resp

    async def head_object(req: web.Request) -> web.Response:
        bucket = req.match_info["bucket"]
        key = req.match_info["key"]
        try:
            b, k = _safe_rel_path(bucket, key)
            dest = state.object_path(b, k)
        except ValueError:
            return web.Response(status=400)
        state.stats["heads"] += 1
        if not dest.is_file():
            return web.Response(status=404)
        meta = state.meta.get((b, k)) or {}
        return web.Response(
            status=200,
            headers={"Content-Length": str(dest.stat().st_size), "ETag": meta.get("etag", "")},
        )

    async def list_objects(req: web.Request) -> web.Response:
        fault_resp = await state.maybe_inject_fault(is_write=False)
        if fault_resp is not None:
            return fault_resp
        bucket = req.match_info["bucket"].strip().strip("/")
        prefix = req.query.get("prefix", "")
        try:
            limit = max(1, min(1000, int(req.query.get("limit", "200"))))
            offset = max(0, int(req.query.get("offset", "0")))
        except ValueError:
            return web.json_response({"error": "invalid_pagination"}, status=400)

        bdir = state.data_dir / bucket
        items = []
        if bdir.is_dir():
            for p in sorted(bdir.rglob("*")):
                if not p.is_file() or ".tmp." in p.name:
                    continue
                rel = p.relative_to(bdir).as_posix()
                if prefix and not rel.startswith(prefix):
                    continue
                m = state.meta.get((bucket, rel))
                items.append(
                    m
                    or {
                        "bucket": bucket,
                        "key": rel,
                        "size": p.stat().st_size,
                        "etag": "",
                        "updated_at": "",
                    }
                )
        state.stats["lists"] += 1
        page = items[offset : offset + limit]
        return web.json_response({"bucket": bucket, "prefix": prefix, "total": len(items), "offset": offset, "limit": limit, "objects": page})

    async def delete_object(req: web.Request) -> web.Response:
        bucket = req.match_info["bucket"]
        key = req.match_info["key"]
        try:
            b, k = _safe_rel_path(bucket, key)
            dest = state.object_path(b, k)
        except ValueError:
            return web.json_response({"error": "invalid_path"}, status=400)
        existed = dest.is_file()
        if existed:
            dest.unlink(missing_ok=True)
        state.meta.pop((b, k), None)
        for ik in [key_t for key_t in state.idempotency if key_t[0] == b and key_t[1] == k]:
            state.idempotency.pop(ik, None)
        state.stats["deletes"] += 1
        return web.json_response({"ok": True, "deleted": existed})

    async def stats(req: web.Request) -> web.Response:
        return web.json_response({"service": "objectstore", "objects": len(state.meta), "stats": dict(state.stats)})

    async def admin_fault(req: web.Request) -> web.Response:
        if not _check_admin(req):
            return web.json_response({"error": "forbidden"}, status=403)
        body = await req.json()
        for k in (
            "mode",
            "delay_ms",
            "fail_rate",
            "fail_next",
            "fail_every_n",
            "write_only",
            "get_delay_ms",
            "stream_chunk_delay_ms",
            "slow_key_prefix",
        ):
            if k in body:
                state.fault[k] = body[k]
        if any(k in body for k in ("mode", "fail_every_n", "fail_next")):
            state._fault_req_seq = 0
        return web.json_response({"ok": True, "fault": state.fault})

    async def admin_reset(req: web.Request) -> web.Response:
        if not _check_admin(req):
            return web.json_response({"error": "forbidden"}, status=403)
        state.reset(wipe_disk=True)
        return web.json_response({"ok": True})

    async def admin_shutdown(req: web.Request) -> web.Response:
        if not _check_admin(req):
            return web.json_response({"error": "forbidden"}, status=403)
        shutdown_event.set()
        return web.json_response({"ok": True})

    app.router.add_get("/health", health)
    app.router.add_get("/stats", stats)
    app.router.add_get("/buckets/{bucket}/objects", list_objects)
    app.router.add_put("/buckets/{bucket}/objects/{key:.+}", put_object)
    app.router.add_get("/buckets/{bucket}/objects/{key:.+}", get_object, allow_head=False)
    app.router.add_head("/buckets/{bucket}/objects/{key:.+}", head_object)
    app.router.add_delete("/buckets/{bucket}/objects/{key:.+}", delete_object)
    app.router.add_post("/_admin/fault", admin_fault)
    app.router.add_post("/_admin/reset", admin_reset)
    app.router.add_post("/_admin/shutdown", admin_shutdown)
    return app


async def _run_server(host: str, port: int, data_dir: Path, admin_token: str) -> None:
    shutdown_event = asyncio.Event()
    state = ObjectStoreState(data_dir=data_dir, admin_token=admin_token)
    app = build_app(state, shutdown_event)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()
    print(f"OBJECTSTORE_READY http://{host}:{port}", flush=True)
    try:
        await shutdown_event.wait()
    finally:
        await runner.cleanup()


def main() -> int:
    ap = argparse.ArgumentParser(description="StreamForge Official ObjectStore Service")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--admin-token", required=True)
    args = ap.parse_args()
    try:
        asyncio.run(_run_server(args.host, args.port, Path(args.data_dir), args.admin_token))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
