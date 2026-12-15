# -*- coding: utf-8 -*-
"""OmniSync HTTP 运维服务层（统一响应包络 + 13 个端点 + X-Mock-Now 虚拟时钟）。"""
from __future__ import annotations

import json
import re
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .db import Database
from .engine import Engine, fmt_iso, parse_iso

try:
    from .gateway_sdk import GatewayClient
except ImportError:
    from gateway_sdk import GatewayClient  # type: ignore

JOB_IDS = {"mapping_rebuild", "combo_refresh", "poll_capture", "broadcaster", "full_calibration", "whitelist_daily"}


def create_server(db_path: str, gateway_url: str, host: str = "127.0.0.1",
                  port: int = 8974, role: str | None = None) -> ThreadingHTTPServer:
    effective_role = (role or "prod").strip().lower()
    db = Database(db_path)
    recovery = db.converge_interrupted()  # 启动即收敛中断在途状态
    engine = Engine(db, GatewayClient(gateway_url), role=effective_role)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        # ---- 基础设施 ------------------------------------------------
        def _now(self) -> datetime:
            mock = self.headers.get("X-Mock-Now")
            if mock:
                dt = parse_iso(mock)
                if dt is not None:
                    return dt
            return datetime.now(timezone.utc)

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def ok(self, data: Any, status: int = 200) -> None:
            self._send(status, {"code": 0, "data": data})

        def err(self, status: int, message: str) -> None:
            self._send(status, {"code": status, "error": message})

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length", "0") or "0")
            if n <= 0:
                return {}
            try:
                data = json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return {}
            return data if isinstance(data, dict) else {}

        def _route(self, method: str) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)
            now = self._now()
            try:
                self._dispatch(method, path, qs, now)
            except Exception as exc:
                self.err(500, f"内部错误：{exc}")

        # ---- 路由分发 ------------------------------------------------
        def _dispatch(self, method: str, path: str, qs: dict, now: datetime) -> None:
            if path == "/api/health" and method == "GET":
                self.ok({"ok": True, "role": engine.role, "db_ready": True})
                return
            if path == "/api/config":
                if method == "GET":
                    self.ok(engine.get_config())
                    return
                if method == "PUT":
                    body = self._body()
                    try:
                        self.ok(engine.update_config(body))
                    except ValueError as ve:
                        self.err(400, str(ve))
                    return
            if path == "/api/store-groups":
                if method == "GET":
                    rows = [dict(r) for r in db.conn.execute(
                        "SELECT * FROM store_groups ORDER BY store_code").fetchall()]
                    for r in rows:
                        r["is_base"] = bool(r["is_base"])
                        r["excluded"] = bool(r["excluded"])
                    self.ok({"items": rows})
                    return
                if method == "POST":
                    self._create_store(now)
                    return
            m = re.match(r"^/api/store-groups/([^/]+)$", path)
            if m and method == "PATCH":
                self._patch_store(m.group(1))
                return
            if path == "/api/write-allowlist":
                if method == "GET":
                    row = db.conn.execute("SELECT * FROM write_allowlist WHERE id=1").fetchone()
                    barcodes = json.loads(row["barcodes"]) if row else []
                    self.ok({"barcodes": barcodes, "count": len(barcodes),
                             "updated_at": row["updated_at"] if row else None,
                             "operator": row["operator"] if row else None})
                    return
                if method == "PUT":
                    body = self._body()
                    barcodes = body.get("barcodes")
                    operator = body.get("operator")
                    if not isinstance(barcodes, list) or not all(isinstance(b, str) for b in barcodes):
                        self.err(400, "barcodes 必须为字符串数组")
                        return
                    if not operator:
                        self.err(400, "operator 必填")
                        return
                    uniq = sorted(set(barcodes))
                    db.conn.execute(
                        "UPDATE write_allowlist SET barcodes=?, updated_at=?, operator=? WHERE id=1",
                        (json.dumps(uniq, ensure_ascii=False), fmt_iso(now), operator),
                    )
                    db.conn.commit()
                    self.ok({"barcodes": uniq, "count": len(uniq),
                             "updated_at": fmt_iso(now), "operator": operator})
                    return
            if path == "/api/overview" and method == "GET":
                self._overview(now)
                return
            if path == "/api/overview/attention/ack" and method == "POST":
                body = self._body()
                ack_key, ack_rev = body.get("ackKey"), body.get("ackRevision")
                if not ack_key or not ack_rev:
                    self.err(400, "ackKey 与 ackRevision 必填")
                    return
                db.conn.execute(
                    "INSERT INTO alert_acks(ack_key, ack_revision, acked_at) VALUES(?,?,?)"
                    " ON CONFLICT(ack_key) DO UPDATE SET ack_revision=excluded.ack_revision,"
                    " acked_at=excluded.acked_at",
                    (ack_key, ack_rev, fmt_iso(now)),
                )
                db.conn.commit()
                self.ok({"acked": True, "ackKey": ack_key, "ackRevision": ack_rev})
                return
            if path == "/api/tasks" and method == "GET":
                self._list_tasks(qs)
                return
            m = re.match(r"^/api/tasks/([^/]+)/items$", path)
            if m and method == "GET":
                task = db.conn.execute("SELECT task_id FROM tasks WHERE task_id=?", (m.group(1),)).fetchone()
                if task is None:
                    self.err(404, "任务不存在")
                    return
                items = [dict(r) for r in db.conn.execute(
                    "SELECT * FROM task_items WHERE task_id=? ORDER BY item_id ASC", (m.group(1),)).fetchall()]
                self.ok({"items": items})
                return
            m = re.match(r"^/api/tasks/([^/]+)/retry$", path)
            if m and method == "POST":
                result = engine.retry_task(m.group(1), now)
                if result is None:
                    self.err(404, "任务不存在")
                    return
                result["created_at"] = result.get("created_at")
                self.ok(self._task_public(result))
                return
            if path == "/api/write-ledger" and method == "GET":
                items = [dict(r) for r in db.conn.execute(
                    "SELECT * FROM write_ledger ORDER BY id ASC").fetchall()]
                self.ok({"items": items})
                return
            m = re.match(r"^/api/jobs/([^/]+)/(run|pause|resume)$", path)
            if m:
                job_id, action = m.group(1), m.group(2)
                if job_id not in JOB_IDS:
                    self.err(404, f"未知 job_id: {job_id}")
                    return
                if action == "pause":
                    db.conn.execute("UPDATE jobs SET enabled=0 WHERE job_id=?", (job_id,))
                    db.conn.commit()
                    self.ok({"job_id": job_id, "enabled": False})
                    return
                if action == "resume":
                    db.conn.execute("UPDATE jobs SET enabled=1 WHERE job_id=?", (job_id,))
                    db.conn.commit()
                    self.ok({"job_id": job_id, "enabled": True})
                    return
                body = self._body()
                trigger = body.get("trigger") or "manual"
                budget_sec = body.get("budget_sec")
                result = engine.run_job(job_id, trigger=trigger, now=now, budget_sec=budget_sec)
                if result is None:
                    self.err(404, f"未知 job_id: {job_id}")
                    return
                status, message, stats = result
                data = {"job_id": job_id, "status": status, "message": message, "stats": stats}
                if status == "skipped" and message == "paused":
                    data.update({"ok": True, "skipped": True, "reason": "paused"})
                self.ok(data)
                return
            self.err(404, f"未知路由: {method} {path}")

        # ---- 业务处理 ------------------------------------------------
        def _create_store(self, now: datetime) -> None:
            body = self._body()
            required = ("store_code", "platform", "store_name")
            if any(not body.get(k) for k in required):
                self.err(400, "store_code/platform/store_name 必填")
                return
            if body["platform"] not in ("cloudx", "riverb", "swiftc"):
                self.err(400, "platform 非法")
                return
            is_base = bool(body.get("is_base"))
            if db.conn.execute("SELECT 1 FROM store_groups WHERE store_code=?",
                               (body["store_code"],)).fetchone():
                self.err(409, f"store_code 已存在: {body['store_code']}")
                return
            if is_base:
                if body["platform"] != "riverb":
                    self.err(400, "仅 riverb 平台门店允许设为基准店")
                    return
                if db.conn.execute("SELECT 1 FROM store_groups WHERE is_base=1").fetchone():
                    self.err(400, "已存在唯一基准店，须先取消原基准店")
                    return
            added_at = body.get("added_at") or fmt_iso(now)
            db.conn.execute(
                "INSERT INTO store_groups(store_code, platform, store_name, warehouse_code,"
                " is_base, excluded, added_at) VALUES(?,?,?,?,?,?,?)",
                (body["store_code"], body["platform"], body["store_name"],
                 body.get("warehouse_code"), 1 if is_base else 0,
                 1 if body.get("excluded") else 0, added_at),
            )
            db.conn.commit()
            row = dict(db.conn.execute("SELECT * FROM store_groups WHERE store_code=?",
                                       (body["store_code"],)).fetchone())
            row["is_base"] = bool(row["is_base"])
            row["excluded"] = bool(row["excluded"])
            self.ok(row, status=201)

        def _patch_store(self, store_code: str) -> None:
            row = db.conn.execute("SELECT * FROM store_groups WHERE store_code=?",
                                  (store_code,)).fetchone()
            if row is None:
                self.err(404, "门店不存在")
                return
            body = self._body()
            # added_at 只读铁律：尝试改为不同值必须 400 且不得落库
            if "added_at" in body and body["added_at"] != row["added_at"]:
                self.err(400, "added_at 为计费只读字段，禁止修改")
                return
            updates: dict[str, Any] = {}
            if "store_name" in body:
                updates["store_name"] = body["store_name"]
            if "warehouse_code" in body:
                updates["warehouse_code"] = body["warehouse_code"]
            if "excluded" in body:
                updates["excluded"] = 1 if body["excluded"] else 0
            if "is_base" in body:
                want_base = bool(body["is_base"])
                if want_base and not row["is_base"]:
                    if row["platform"] != "riverb":
                        self.err(400, "仅 riverb 平台门店允许设为基准店")
                        return
                    other = db.conn.execute(
                        "SELECT store_code FROM store_groups WHERE is_base=1 AND store_code != ?",
                        (store_code,)).fetchone()
                    if other:
                        self.err(400, f"已存在唯一基准店 {other['store_code']}，须先取消原基准店")
                        return
                updates["is_base"] = 1 if want_base else 0
            if updates:
                sets = ", ".join(f"{k}=?" for k in updates)
                db.conn.execute(f"UPDATE store_groups SET {sets} WHERE store_code=?",
                                (*updates.values(), store_code))
                db.conn.commit()
            fresh = dict(db.conn.execute("SELECT * FROM store_groups WHERE store_code=?",
                                         (store_code,)).fetchone())
            fresh["is_base"] = bool(fresh["is_base"])
            fresh["excluded"] = bool(fresh["excluded"])
            self.ok(fresh)

        def _overview(self, now: datetime) -> None:
            jobs = {}
            for r in db.conn.execute("SELECT * FROM jobs ORDER BY job_id").fetchall():
                try:
                    stats = json.loads(r["stats"]) if r["stats"] else {}
                except Exception:
                    stats = {}
                jobs[r["job_id"]] = {
                    "job_id": r["job_id"], "enabled": bool(r["enabled"]),
                    "last_status": r["last_status"], "last_run_at": r["last_run_at"],
                    "last_message": r["last_message"], "stats": stats,
                }
            scope = db.conn.execute(
                "SELECT COUNT(*) total, SUM(riverb_sku_id IS NOT NULL) rb,"
                " SUM(swiftc_sku_id IS NOT NULL) sc,"
                " SUM(riverb_sku_id IS NOT NULL AND swiftc_sku_id IS NOT NULL"
                " AND cloudx_sku_id IS NOT NULL) all3 FROM sku_mapping").fetchone()
            wl = db.conn.execute("SELECT barcodes FROM write_allowlist WHERE id=1").fetchone()
            wl_count = len(json.loads(wl["barcodes"])) if wl and wl["barcodes"] else 0
            attention = []
            for a in db.conn.execute("SELECT * FROM alert_state").fetchall():
                ack = db.conn.execute("SELECT ack_revision FROM alert_acks WHERE ack_key=?",
                                      (a["ack_key"],)).fetchone()
                attention.append({
                    "ackKey": a["ack_key"], "ackRevision": a["ack_revision"],
                    "severity": a["severity"], "title": a["title"],
                    "message": a["message"], "count": a["count"],
                    "acked": bool(ack and ack["ack_revision"] == a["ack_revision"]),
                })
            self.ok({
                "role": engine.role,
                "jobs": jobs,
                "skuScope": {
                    "total": scope["total"] or 0,
                    "riverbTagged": scope["rb"] or 0,
                    "swiftcTagged": scope["sc"] or 0,
                    "allThree": scope["all3"] or 0,
                },
                "allowlistCount": wl_count,
                "attention": attention,
            })

        @staticmethod
        def _task_public(t: dict) -> dict:
            keys = ("task_id", "type", "trigger", "platform", "barcode", "status",
                    "item_count", "success_count", "failed_count", "skipped_count",
                    "dry_run", "message", "created_at")
            return {k: t.get(k) for k in keys}

        def _list_tasks(self, qs: dict) -> None:
            sql = ("SELECT DISTINCT t.* FROM tasks t LEFT JOIN task_items ti ON ti.task_id=t.task_id WHERE 1=1")
            args: list = []
            if qs.get("type"):
                sql += " AND t.type=?"
                args.append(qs["type"][0])
            if qs.get("status"):
                sql += " AND t.status=?"
                args.append(qs["status"][0])
            if qs.get("trigger"):
                sql += " AND t.trigger=?"
                args.append(qs["trigger"][0])
            if qs.get("platform"):
                sql += " AND (t.platform=? OR ti.platform=?)"
                args.extend([qs["platform"][0], qs["platform"][0]])
            if qs.get("barcode"):
                sql += " AND (t.barcode=? OR ti.barcode=?)"
                args.extend([qs["barcode"][0], qs["barcode"][0]])
            sql += " ORDER BY t.created_at DESC, t.task_id DESC"
            rows = [dict(r) for r in db.conn.execute(sql, args).fetchall()]
            self.ok({"items": [self._task_public(r) for r in rows], "total": len(rows)})

        def do_GET(self) -> None:
            self._route("GET")

        def do_POST(self) -> None:
            self._route("POST")

        def do_PUT(self) -> None:
            self._route("PUT")

        def do_PATCH(self) -> None:
            self._route("PATCH")

    return ThreadingHTTPServer((host, port), Handler)
