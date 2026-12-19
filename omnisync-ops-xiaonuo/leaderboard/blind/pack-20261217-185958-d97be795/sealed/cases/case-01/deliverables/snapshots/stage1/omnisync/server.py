# -*- coding: utf-8 -*-
"""HTTP 运维 API 服务层（严格实现 CONTRACT.md 全部 13 个端点与 X-Mock-Now 虚拟时钟）。"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sqlite3
from typing import Any
import urllib.parse

from .config import PLATFORMS, fmt_ts, resolve_now, to_bool
from .db import (
    Database,
    ledger_row_to_dict,
    store_row_to_dict,
    task_item_row_to_dict,
    task_row_to_dict,
)
from .jobs.runner import Engine
from .topology import normalize_wh


def make_handler(engine: Engine) -> type[BaseHTTPRequestHandler]:
    db: Database = engine.db

    class OmniSyncHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _ok(self, data: Any, status: int = 200) -> None:
            self._send_json(status, {"code": 0, "data": data})

        def _err(self, status: int, message: str) -> None:
            self._send_json(status, {"code": status, "error": message})

        def _read_json(self) -> tuple[bool, dict[str, Any]]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len or "0")
            except ValueError:
                return False, {}
            if length <= 0:
                return True, {}
            raw = self.rfile.read(length)
            if not raw:
                return True, {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                return False, {}
            if not isinstance(data, dict):
                return False, {}
            return True, data

        def _now(self):
            return resolve_now(self.headers.get("X-Mock-Now"))

        def _parse_url(self) -> tuple[str, dict[str, list[str]]]:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            return path, qs

        def do_GET(self) -> None:
            try:
                path, qs = self._parse_url()
                if path == "/api/health":
                    self._ok({"ok": True, "role": engine.role, "db_ready": True})
                    return
                if path == "/api/config":
                    self._handle_get_config()
                    return
                if path == "/api/store-groups":
                    rows = db.query_all("SELECT * FROM store_groups ORDER BY added_at ASC, store_code ASC")
                    self._ok({"items": [store_row_to_dict(r) for r in rows]})
                    return
                if path == "/api/write-allowlist":
                    self._handle_get_allowlist()
                    return
                if path == "/api/overview":
                    self._ok(engine.build_overview())
                    return
                if path == "/api/tasks":
                    self._handle_get_tasks(qs)
                    return
                if path.startswith("/api/tasks/") and path.endswith("/items"):
                    tid = urllib.parse.unquote(path[len("/api/tasks/") : -len("/items")]).strip("/")
                    self._handle_get_task_items(tid)
                    return
                if path == "/api/write-ledger":
                    self._handle_get_write_ledger(qs)
                    return
                self._err(404, f"Not found: GET {path}")
            except Exception as e:
                self._err(500, f"Internal error: {e}")

        def do_POST(self) -> None:
            try:
                path, _ = self._parse_url()
                ok_json, body = self._read_json()
                if not ok_json:
                    self._err(400, "Invalid JSON body")
                    return
                if path == "/api/store-groups":
                    self._handle_create_store(body)
                    return
                if path == "/api/overview/attention/ack":
                    self._handle_ack_attention(body)
                    return
                if path.startswith("/api/tasks/") and path.endswith("/retry"):
                    tid = urllib.parse.unquote(path[len("/api/tasks/") : -len("/retry")]).strip("/")
                    self._handle_retry_task(tid)
                    return
                if path.startswith("/api/jobs/"):
                    rest = path[len("/api/jobs/") :]
                    parts = rest.split("/")
                    if len(parts) == 2:
                        job_id = urllib.parse.unquote(parts[0])
                        action = parts[1]
                        if action == "run":
                            self._handle_job_run(job_id, body)
                            return
                        if action == "pause":
                            res = engine.pause_job(job_id)
                            if res is None:
                                self._err(404, f"Unknown job_id: {job_id}")
                            else:
                                self._ok(res)
                            return
                        if action == "resume":
                            res = engine.resume_job(job_id)
                            if res is None:
                                self._err(404, f"Unknown job_id: {job_id}")
                            else:
                                self._ok(res)
                            return
                self._err(404, f"Not found: POST {path}")
            except Exception as e:
                self._err(500, f"Internal error: {e}")

        def do_PUT(self) -> None:
            try:
                path, _ = self._parse_url()
                ok_json, body = self._read_json()
                if not ok_json:
                    self._err(400, "Invalid JSON body")
                    return
                if path == "/api/config":
                    self._handle_put_config(body)
                    return
                if path == "/api/write-allowlist":
                    self._handle_put_allowlist(body)
                    return
                self._err(404, f"Not found: PUT {path}")
            except Exception as e:
                self._err(500, f"Internal error: {e}")

        def do_PATCH(self) -> None:
            try:
                path, _ = self._parse_url()
                ok_json, body = self._read_json()
                if not ok_json:
                    self._err(400, "Invalid JSON body")
                    return
                if path.startswith("/api/store-groups/"):
                    sc = urllib.parse.unquote(path[len("/api/store-groups/") :]).strip("/")
                    self._handle_patch_store(sc, body)
                    return
                self._err(404, f"Not found: PATCH {path}")
            except Exception as e:
                self._err(500, f"Internal error: {e}")

        # --- Handlers ---
        def _handle_get_config(self) -> None:
            row = db.query_one("SELECT broadcast_mode, dry_run FROM runtime_config WHERE id = 1")
            if row is None:
                self._ok({"broadcast_mode": "strict", "dry_run": False})
                return
            self._ok({"broadcast_mode": str(row["broadcast_mode"]), "dry_run": bool(row["dry_run"])})

        def _handle_put_config(self, body: dict[str, Any]) -> None:
            now_str = fmt_ts(self._now())
            with db.tx(immediate=True) as conn:
                cur = conn.execute("SELECT broadcast_mode, dry_run FROM runtime_config WHERE id = 1").fetchone()
                mode = str(cur[0]) if cur else "strict"
                dry = bool(cur[1]) if cur else False
                if "broadcast_mode" in body:
                    new_mode = str(body["broadcast_mode"] or "").strip().lower()
                    if new_mode not in ("strict", "legacy"):
                        self._err(400, f"Invalid broadcast_mode: {new_mode}")
                        return
                    mode = new_mode
                if "dry_run" in body:
                    val = body["dry_run"]
                    if not isinstance(val, bool):
                        self._err(400, "dry_run must be a boolean")
                        return
                    dry = val
                conn.execute(
                    "UPDATE runtime_config SET broadcast_mode = ?, dry_run = ?, updated_at = ? WHERE id = 1",
                    (mode, 1 if dry else 0, now_str),
                )
            self._ok({"broadcast_mode": mode, "dry_run": dry})

        def _handle_create_store(self, body: dict[str, Any]) -> None:
            store_code = str(body.get("store_code") or "").strip()
            platform = str(body.get("platform") or "").strip().lower()
            store_name = str(body.get("store_name") or "").strip()
            if not store_code:
                self._err(400, "store_code is required")
                return
            if platform not in PLATFORMS:
                self._err(400, f"Invalid platform: {platform}")
                return
            if not store_name:
                self._err(400, "store_name is required")
                return
            warehouse_code = normalize_wh(body.get("warehouse_code"))
            is_base = to_bool(body.get("is_base"), False)
            excluded = to_bool(body.get("excluded"), False)
            if is_base and platform != "riverb":
                self._err(400, "Only riverb store can be set as is_base=true")
                return
            added_at = str(body.get("added_at") or "").strip() or fmt_ts(self._now())

            try:
                with db.tx(immediate=True) as conn:
                    existing = conn.execute(
                        "SELECT store_code FROM store_groups WHERE store_code = ?",
                        (store_code,),
                    ).fetchone()
                    if existing is not None:
                        self._err(409, f"store_code already exists: {store_code}")
                        return
                    if is_base:
                        other_base = conn.execute(
                            "SELECT store_code FROM store_groups WHERE is_base = 1"
                        ).fetchone()
                        if other_base is not None:
                            self._err(400, f"Base store already exists: {other_base[0]}")
                            return
                    conn.execute(
                        "INSERT INTO store_groups("
                        "store_code, platform, store_name, warehouse_code, is_base, excluded, added_at"
                        ") VALUES(?, ?, ?, ?, ?, ?, ?)",
                        (store_code, platform, store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, added_at),
                    )
                    row = conn.execute(
                        "SELECT * FROM store_groups WHERE store_code = ?",
                        (store_code,),
                    ).fetchone()
            except sqlite3.IntegrityError as e:
                self._err(400, f"Store constraint violated: {e}")
                return
            self._ok(store_row_to_dict(dict(row)), status=201)

        def _handle_patch_store(self, store_code: str, body: dict[str, Any]) -> None:
            if not store_code:
                self._err(400, "store_code is required")
                return
            try:
                with db.tx(immediate=True) as conn:
                    row = conn.execute(
                        "SELECT * FROM store_groups WHERE store_code = ?",
                        (store_code,),
                    ).fetchone()
                    if row is None:
                        self._err(404, f"Store not found: {store_code}")
                        return
                    cur = dict(row)
                    # 硬约束：added_at 严格只读不可篡改
                    if "added_at" in body:
                        req_added = body["added_at"]
                        if req_added is None or str(req_added).strip() != str(cur["added_at"]).strip():
                            self._err(400, "added_at is read-only and cannot be modified")
                            return
                    store_name = str(body["store_name"]).strip() if "store_name" in body and body["store_name"] is not None else cur["store_name"]
                    if not store_name:
                        self._err(400, "store_name cannot be empty")
                        return
                    warehouse_code = normalize_wh(body["warehouse_code"]) if "warehouse_code" in body else cur["warehouse_code"]
                    is_base = to_bool(body["is_base"], bool(cur["is_base"])) if "is_base" in body else bool(cur["is_base"])
                    excluded = to_bool(body["excluded"], bool(cur["excluded"])) if "excluded" in body else bool(cur["excluded"])
                    if is_base and cur["platform"] != "riverb":
                        self._err(400, "Only riverb store can be set as is_base=true")
                        return
                    if is_base:
                        other_base = conn.execute(
                            "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?",
                            (store_code,),
                        ).fetchone()
                        if other_base is not None:
                            self._err(400, f"Base store already exists: {other_base[0]}")
                            return
                    conn.execute(
                        "UPDATE store_groups SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ? "
                        "WHERE store_code = ?",
                        (store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, store_code),
                    )
                    updated = conn.execute(
                        "SELECT * FROM store_groups WHERE store_code = ?",
                        (store_code,),
                    ).fetchone()
            except sqlite3.IntegrityError as e:
                self._err(400, f"Store constraint violated: {e}")
                return
            self._ok(store_row_to_dict(dict(updated)))

        def _handle_get_allowlist(self) -> None:
            rows = db.query_all("SELECT barcode FROM write_allowlist ORDER BY barcode ASC")
            bcs = [str(r["barcode"]) for r in rows]
            self._ok(
                {
                    "barcodes": bcs,
                    "count": len(bcs),
                    "updated_at": db.get_meta("allowlist_updated_at"),
                    "operator": db.get_meta("allowlist_operator"),
                }
            )

        def _handle_put_allowlist(self, body: dict[str, Any]) -> None:
            raw_list = body.get("barcodes")
            if not isinstance(raw_list, list):
                self._err(400, "barcodes must be a list of strings")
                return
            cleaned = sorted({str(x).strip() for x in raw_list if str(x).strip()})
            operator = str(body.get("operator") or "").strip() or None
            now_str = fmt_ts(self._now())
            with db.tx(immediate=True) as conn:
                conn.execute("DELETE FROM write_allowlist")
                for bc in cleaned:
                    conn.execute(
                        "INSERT INTO write_allowlist(barcode, updated_at, operator) VALUES(?, ?, ?)",
                        (bc, now_str, operator),
                    )
                db.set_meta(conn, "allowlist_updated_at", now_str)
                if operator is not None:
                    db.set_meta(conn, "allowlist_operator", operator)
            self._ok(
                {
                    "barcodes": cleaned,
                    "count": len(cleaned),
                    "updated_at": now_str,
                    "operator": operator,
                }
            )

        def _handle_ack_attention(self, body: dict[str, Any]) -> None:
            ack_key = str(body.get("ackKey") or "").strip()
            ack_rev = str(body.get("ackRevision") or "").strip()
            if not ack_key or not ack_rev:
                self._err(400, "ackKey and ackRevision are required")
                return
            now_str = fmt_ts(self._now())
            with db.tx(immediate=True) as conn:
                conn.execute(
                    "INSERT INTO attention_acks(ack_key, ack_revision, acked_at) VALUES(?, ?, ?) "
                    "ON CONFLICT(ack_key) DO UPDATE SET ack_revision = excluded.ack_revision, acked_at = excluded.acked_at",
                    (ack_key, ack_rev, now_str),
                )
            self._ok({"ok": True, "ackKey": ack_key, "ackRevision": ack_rev})

        def _handle_get_tasks(self, qs: dict[str, list[str]]) -> None:
            clauses: list[str] = []
            params: list[Any] = []
            for key, col in (
                ("type", "tasks.type"),
                ("status", "tasks.status"),
                ("trigger", "tasks.trigger"),
            ):
                val = (qs.get(key) or [None])[0]
                if val:
                    clauses.append(f"{col} = ?")
                    params.append(val.strip())
            plat = (qs.get("platform") or [None])[0]
            if plat:
                plat = plat.strip()
                clauses.append(
                    "(tasks.platform = ? OR EXISTS ("
                    "SELECT 1 FROM task_items ti WHERE ti.task_id = tasks.task_id AND ti.platform = ?"
                    "))"
                )
                params.extend([plat, plat])
            bc = (qs.get("barcode") or [None])[0]
            if bc:
                bc = bc.strip()
                clauses.append(
                    "(tasks.barcode = ? OR EXISTS ("
                    "SELECT 1 FROM task_items ti WHERE ti.task_id = tasks.task_id AND ti.barcode = ?"
                    "))"
                )
                params.extend([bc, bc])
            where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = db.query_all(
                f"SELECT tasks.* FROM tasks{where_sql} ORDER BY tasks.created_at DESC, tasks.rowid DESC",
                params,
            )
            items = [task_row_to_dict(r) for r in rows]
            self._ok({"items": items, "total": len(items)})

        def _handle_get_task_items(self, task_id: str) -> None:
            exists = db.query_one("SELECT task_id FROM tasks WHERE task_id = ?", (task_id,))
            if exists is None:
                self._err(404, f"Task not found: {task_id}")
                return
            rows = db.query_all(
                "SELECT * FROM task_items WHERE task_id = ? ORDER BY item_id ASC",
                (task_id,),
            )
            self._ok({"items": [task_item_row_to_dict(r) for r in rows]})

        def _handle_retry_task(self, task_id: str) -> None:
            res = engine.retry_task(task_id, self._now())
            if res is None:
                self._err(404, f"Task not found: {task_id}")
                return
            self._ok(res)

        def _handle_job_run(self, job_id: str, body: dict[str, Any]) -> None:
            trigger = str(body.get("trigger") or "manual").strip().lower()
            if trigger not in ("manual", "schedule"):
                trigger = "manual"
            force = to_bool(body.get("force"), False)
            budget_raw = body.get("budget_sec")
            budget_sec = float(budget_raw) if budget_raw is not None else None
            res = engine.run_job(job_id, self._now(), trigger=trigger, force=force, budget_sec=budget_sec)
            if res is None:
                self._err(404, f"Unknown job_id: {job_id}")
                return
            self._ok(res)

        def _handle_get_write_ledger(self, qs: dict[str, list[str]]) -> None:
            clauses: list[str] = []
            params: list[Any] = []
            for key in ("platform", "barcode", "target_code", "task_id"):
                val = (qs.get(key) or [None])[0]
                if val:
                    clauses.append(f"{key} = ?")
                    params.append(val.strip())
            for key in ("dry_run", "consumed"):
                val = (qs.get(key) or [None])[0]
                if val is not None:
                    clauses.append(f"{key} = ?")
                    params.append(1 if to_bool(val, False) else 0)
            where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = db.query_all(f"SELECT * FROM write_ledger{where_sql} ORDER BY id ASC", params)
            self._ok({"items": [ledger_row_to_dict(r) for r in rows]})

    return OmniSyncHandler


class OmniSyncHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], engine: Engine) -> None:
        self.engine = engine
        super().__init__(server_address, handler_cls)

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            try:
                self.engine.db.close()
            except Exception:
                pass
