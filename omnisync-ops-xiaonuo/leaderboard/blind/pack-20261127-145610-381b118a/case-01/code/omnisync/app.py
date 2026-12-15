# -*- coding: utf-8 -*-
"""OmniSync 后端入口与 HTTP 运维接口（omnisync/app.py）。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import urllib.parse
from typing import Any

from gateway_sdk import GatewayClient
from .db import Database, utc_now_iso
from .engine import SyncEngine, VALID_JOBS


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> ThreadingHTTPServer:
    """创建并返回 OmniSync HTTP 服务实例。"""
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    db = Database(db_path)
    gw = GatewayClient(gateway_url)
    engine = SyncEngine(db, gw, role=effective_role)

    class OmniSyncHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _now_iso(self) -> str:
            mock_now = self.headers.get("X-Mock-Now")
            if mock_now and str(mock_now).strip():
                return str(mock_now).strip()
            return utc_now_iso()

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            return json.loads(raw)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _ok(self, data: Any, status: int = 200) -> None:
            self._send_json(status, {"code": 0, "data": data})

        def _err(self, status: int, message: str) -> None:
            self._send_json(status, {"code": status, "error": message})

        # --- GET 路由 ---
        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                cur_role = "dev" if engine.is_dev_role else effective_role
                if path == "/api/health":
                    self._ok({"ok": True, "role": cur_role, "db_ready": True})
                    return

                if path == "/api/config":
                    with db._lock:
                        conn = db.connect()
                        try:
                            cfg = engine.get_config(conn)
                        finally:
                            conn.close()
                    self._ok(cfg)
                    return

                if path == "/api/store-groups":
                    with db._lock:
                        conn = db.connect()
                        try:
                            rows = conn.execute("SELECT * FROM store_groups ORDER BY added_at ASC, store_code ASC").fetchall()
                            items = [
                                {
                                    "store_code": r["store_code"],
                                    "platform": r["platform"],
                                    "store_name": r["store_name"],
                                    "warehouse_code": r["warehouse_code"],
                                    "is_base": bool(r["is_base"]),
                                    "excluded": bool(r["excluded"]),
                                    "added_at": r["added_at"],
                                }
                                for r in rows
                            ]
                        finally:
                            conn.close()
                    self._ok({"items": items})
                    return

                if path == "/api/write-allowlist":
                    with db._lock:
                        conn = db.connect()
                        try:
                            rows = conn.execute("SELECT barcode, added_at, operator FROM write_allowlist ORDER BY barcode ASC").fetchall()
                            barcodes = [r["barcode"] for r in rows]
                            meta_upd = conn.execute("SELECT value FROM sys_meta WHERE key = 'allowlist_updated_at'").fetchone()
                            meta_op = conn.execute("SELECT value FROM sys_meta WHERE key = 'allowlist_operator'").fetchone()
                            updated_at = meta_upd["value"] if meta_upd else (rows[-1]["added_at"] if rows else None)
                            operator = meta_op["value"] if meta_op else (rows[-1]["operator"] if rows else None)
                        finally:
                            conn.close()
                    self._ok(
                        {
                            "barcodes": barcodes,
                            "count": len(barcodes),
                            "updated_at": updated_at,
                            "operator": operator,
                        }
                    )
                    return

                if path == "/api/overview":
                    with db._lock:
                        conn = db.connect()
                        try:
                            j_rows = conn.execute("SELECT * FROM job_states").fetchall()
                            jobs_dict: dict[str, Any] = {}
                            for jr in j_rows:
                                try:
                                    st_obj = json.loads(jr["stats_json"] or "{}")
                                except Exception:
                                    st_obj = {}
                                jobs_dict[jr["job_id"]] = {
                                    "job_id": jr["job_id"],
                                    "enabled": bool(jr["enabled"]),
                                    "last_status": jr["last_status"],
                                    "last_run_at": jr["last_run_at"],
                                    "last_message": jr["last_message"],
                                    "stats": st_obj,
                                }

                            m_rows = conn.execute("SELECT * FROM sku_mapping").fetchall()
                            total_sku = len(m_rows)
                            rb_tagged = sum(1 for r in m_rows if r["riverb_tagged"])
                            sc_tagged = sum(1 for r in m_rows if r["swiftc_tagged"])
                            all_three = sum(
                                1
                                for r in m_rows
                                if r["cloudx_sku"] and r["riverb_sku"] and r["swiftc_sku"]
                            )
                            wl_cnt = conn.execute("SELECT COUNT(*) as c FROM write_allowlist").fetchone()["c"]

                            att_rows = conn.execute(
                                "SELECT * FROM attention_alerts WHERE active = 1 ORDER BY updated_at DESC"
                            ).fetchall()
                            attention_list = []
                            for ar in att_rows:
                                is_acked = (ar["acked_revision"] is not None) and (ar["acked_revision"] == ar["ack_revision"])
                                attention_list.append(
                                    {
                                        "ackKey": ar["ack_key"],
                                        "ackRevision": ar["ack_revision"],
                                        "severity": ar["severity"],
                                        "title": ar["title"],
                                        "message": ar["message"],
                                        "count": int(ar["count"]),
                                        "acked": bool(is_acked),
                                    }
                                )
                        finally:
                            conn.close()
                    self._ok(
                        {
                            "role": cur_role,
                            "jobs": jobs_dict,
                            "skuScope": {
                                "total": total_sku,
                                "riverbTagged": rb_tagged,
                                "swiftcTagged": sc_tagged,
                                "allThree": all_three,
                            },
                            "allowlistCount": int(wl_cnt),
                            "attention": attention_list,
                        }
                    )
                    return

                if path == "/api/tasks":
                    q_type = qs.get("type", [None])[0]
                    q_status = qs.get("status", [None])[0]
                    q_platform = qs.get("platform", [None])[0]
                    q_barcode = qs.get("barcode", [None])[0]
                    q_trigger = qs.get("trigger", [None])[0]

                    clauses: list[str] = ["1=1"]
                    params: list[Any] = []
                    if q_type:
                        clauses.append("t.type = ?")
                        params.append(q_type)
                    if q_status:
                        clauses.append("t.status = ?")
                        params.append(q_status)
                    if q_trigger:
                        clauses.append("t.trigger = ?")
                        params.append(q_trigger)
                    if q_platform:
                        clauses.append(
                            "(t.platform = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.platform = ?))"
                        )
                        params.extend([q_platform, q_platform])
                    if q_barcode:
                        clauses.append(
                            "(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))"
                        )
                        params.extend([q_barcode, q_barcode])

                    sql = f"SELECT t.* FROM tasks t WHERE {' AND '.join(clauses)} ORDER BY t.created_at DESC, t.task_id DESC"
                    with db._lock:
                        conn = db.connect()
                        try:
                            rows = conn.execute(sql, params).fetchall()
                            items = [
                                {
                                    "task_id": r["task_id"],
                                    "type": r["type"],
                                    "trigger": r["trigger"],
                                    "platform": r["platform"],
                                    "barcode": r["barcode"],
                                    "status": r["status"],
                                    "item_count": int(r["item_count"]),
                                    "success_count": int(r["success_count"]),
                                    "failed_count": int(r["failed_count"]),
                                    "skipped_count": int(r["skipped_count"]),
                                    "dry_run": bool(r["dry_run"]),
                                    "message": r["message"],
                                    "created_at": r["created_at"],
                                }
                                for r in rows
                            ]
                        finally:
                            conn.close()
                    self._ok({"items": items, "total": len(items)})
                    return

                m_items = re.match(r"^/api/tasks/([^/]+)/items$", path)
                if m_items:
                    task_id = urllib.parse.unquote(m_items.group(1))
                    with db._lock:
                        conn = db.connect()
                        try:
                            t_row = conn.execute("SELECT task_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                            if t_row is None:
                                self._err(404, f"Task not found: {task_id}")
                                return
                            rows = conn.execute(
                                "SELECT * FROM task_items WHERE task_id = ? ORDER BY item_id ASC",
                                (task_id,),
                            ).fetchall()
                            items = [
                                {
                                    "item_id": r["item_id"],
                                    "task_id": r["task_id"],
                                    "platform": r["platform"],
                                    "store_code": r["store_code"],
                                    "warehouse_code": r["warehouse_code"],
                                    "barcode": r["barcode"],
                                    "sku_id": r["sku_id"],
                                    "delta": int(r["delta"]) if r["delta"] is not None else 0,
                                    "target_qty": int(r["target_qty"]) if r["target_qty"] is not None else None,
                                    "status": r["status"],
                                    "reason": r["reason"],
                                    "dry_run": bool(r["dry_run"]),
                                }
                                for r in rows
                            ]
                        finally:
                            conn.close()
                    self._ok({"items": items})
                    return

                if path == "/api/write-ledger":
                    with db._lock:
                        conn = db.connect()
                        try:
                            rows = conn.execute("SELECT * FROM write_ledger ORDER BY id ASC").fetchall()
                            items = [
                                {
                                    "id": r["id"],
                                    "platform": r["platform"],
                                    "target_code": r["target_code"],
                                    "barcode": r["barcode"],
                                    "delta": int(r["delta"]) if r["delta"] is not None else None,
                                    "target_qty": int(r["target_qty"]) if r["target_qty"] is not None else None,
                                    "dry_run": int(r["dry_run"]),
                                    "consumed": int(r["consumed"]),
                                    "task_id": r["task_id"],
                                    "created_at": r["created_at"],
                                }
                                for r in rows
                            ]
                        finally:
                            conn.close()
                    self._ok({"items": items})
                    return

                self._err(404, f"Not found: {path}")
            except Exception as e:
                self._err(500, f"Internal error: {e}")

        # --- POST 路由 ---
        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            now_iso = self._now_iso()

            try:
                body = self._read_json()
            except Exception as e:
                self._err(400, f"Invalid JSON: {e}")
                return

            try:
                if path == "/api/store-groups":
                    store_code = str(body.get("store_code") or "").strip()
                    platform = str(body.get("platform") or "").strip()
                    store_name = str(body.get("store_name") or "").strip()
                    wh_raw = body.get("warehouse_code")
                    warehouse_code = str(wh_raw).strip() if (wh_raw is not None and str(wh_raw).strip()) else None
                    is_base = bool(body.get("is_base", False))
                    excluded = bool(body.get("excluded", False))
                    added_at = str(body.get("added_at") or "").strip() or now_iso

                    if not store_code or platform not in ("cloudx", "riverb", "swiftc") or not store_name:
                        self._err(400, "Invalid store_code, platform, or store_name")
                        return
                    if is_base and platform != "riverb":
                        self._err(400, "Only riverb store can be set as base store (is_base=true)")
                        return

                    with db._lock:
                        conn = db.connect()
                        try:
                            existing = conn.execute(
                                "SELECT store_code FROM store_groups WHERE store_code = ?",
                                (store_code,),
                            ).fetchone()
                            if existing is not None:
                                self._err(409, f"store_code already exists: {store_code}")
                                return
                            if is_base:
                                base_ex = conn.execute(
                                    "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?",
                                    (store_code,),
                                ).fetchone()
                                if base_ex is not None:
                                    self._err(400, f"Another base store already exists: {base_ex['store_code']}")
                                    return
                            conn.execute(
                                """
                                INSERT INTO store_groups(store_code, platform, store_name, warehouse_code, is_base, excluded, added_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?)
                                """,
                                (store_code, platform, store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, added_at),
                            )
                            conn.commit()
                        finally:
                            conn.close()

                    self._ok(
                        {
                            "store_code": store_code,
                            "platform": platform,
                            "store_name": store_name,
                            "warehouse_code": warehouse_code,
                            "is_base": is_base,
                            "excluded": excluded,
                            "added_at": added_at,
                        },
                        status=201,
                    )
                    return

                if path == "/api/overview/attention/ack":
                    ack_key = str(body.get("ackKey") or "").strip()
                    ack_rev = str(body.get("ackRevision") or "").strip()
                    if not ack_key or not ack_rev:
                        self._err(400, "ackKey and ackRevision are required")
                        return
                    with db._lock:
                        conn = db.connect()
                        try:
                            row = conn.execute("SELECT * FROM attention_alerts WHERE ack_key = ?", (ack_key,)).fetchone()
                            if row is None:
                                self._err(404, f"Alert not found: {ack_key}")
                                return
                            conn.execute(
                                "UPDATE attention_alerts SET acked_revision = ?, updated_at = ? WHERE ack_key = ?",
                                (ack_rev, now_iso, ack_key),
                            )
                            conn.commit()
                        finally:
                            conn.close()
                    self._ok({"ackKey": ack_key, "ackRevision": ack_rev, "acked": True})
                    return

                m_retry = re.match(r"^/api/tasks/([^/]+)/retry$", path)
                if m_retry:
                    task_id = urllib.parse.unquote(m_retry.group(1))
                    try:
                        summary = engine.retry_task(task_id, now_iso=now_iso)
                    except KeyError:
                        self._err(404, f"Task not found: {task_id}")
                        return
                    self._ok(
                        {
                            "task_id": summary["task_id"],
                            "type": summary["type"],
                            "trigger": summary["trigger"],
                            "platform": summary["platform"],
                            "barcode": summary["barcode"],
                            "status": summary["status"],
                            "item_count": int(summary["item_count"]),
                            "success_count": int(summary["success_count"]),
                            "failed_count": int(summary["failed_count"]),
                            "skipped_count": int(summary["skipped_count"]),
                            "dry_run": bool(summary["dry_run"]),
                            "message": summary["message"],
                            "created_at": summary["created_at"],
                        }
                    )
                    return

                m_job = re.match(r"^/api/jobs/([^/]+)/(run|pause|resume)$", path)
                if m_job:
                    job_id = urllib.parse.unquote(m_job.group(1))
                    action = m_job.group(2)
                    if job_id not in VALID_JOBS:
                        self._err(404, f"Unknown job_id: {job_id}")
                        return

                    if action in ("pause", "resume"):
                        enabled_val = 0 if action == "pause" else 1
                        with db._lock:
                            conn = db.connect()
                            try:
                                conn.execute(
                                    "UPDATE job_states SET enabled = ? WHERE job_id = ?",
                                    (enabled_val, job_id),
                                )
                                conn.commit()
                            finally:
                                conn.close()
                        self._ok({"job_id": job_id, "enabled": bool(enabled_val)})
                        return

                    # action == "run"
                    trigger = str(body.get("trigger") or "manual").strip()
                    budget_sec = body.get("budget_sec")
                    force = bool(body.get("force", False))
                    res = engine.run_job(
                        job_id,
                        trigger=trigger,
                        budget_sec=float(budget_sec) if budget_sec is not None else None,
                        force=force,
                        now_iso=now_iso,
                    )
                    self._ok(res)
                    return

                self._err(404, f"Not found: {path}")
            except Exception as e:
                self._err(500, f"Internal error: {e}")

        # --- PUT 路由 ---
        def do_PUT(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            now_iso = self._now_iso()

            try:
                body = self._read_json()
            except Exception as e:
                self._err(400, f"Invalid JSON: {e}")
                return

            try:
                if path == "/api/config":
                    with db._lock:
                        conn = db.connect()
                        try:
                            cur_cfg = engine.get_config(conn)
                            new_mode = cur_cfg["broadcast_mode"]
                            new_dry = cur_cfg["dry_run"]

                            if "broadcast_mode" in body:
                                m_val = str(body["broadcast_mode"]).strip()
                                if m_val not in ("strict", "legacy"):
                                    self._err(400, f"Invalid broadcast_mode: {m_val}")
                                    return
                                new_mode = m_val

                            if "dry_run" in body:
                                if not isinstance(body["dry_run"], bool):
                                    self._err(400, "dry_run must be a boolean")
                                    return
                                new_dry = bool(body["dry_run"])

                            conn.execute(
                                "INSERT OR REPLACE INTO sys_config(key, value) VALUES ('broadcast_mode', ?)",
                                (new_mode,),
                            )
                            conn.execute(
                                "INSERT OR REPLACE INTO sys_config(key, value) VALUES ('dry_run', ?)",
                                ("true" if new_dry else "false",),
                            )
                            conn.commit()
                        finally:
                            conn.close()
                    self._ok({"broadcast_mode": new_mode, "dry_run": new_dry})
                    return

                if path == "/api/write-allowlist":
                    raw_bcs = body.get("barcodes")
                    if not isinstance(raw_bcs, list):
                        self._err(400, "barcodes must be a list")
                        return
                    operator = str(body.get("operator") or "system").strip()
                    clean_bcs = sorted({str(b).strip() for b in raw_bcs if str(b).strip()})

                    with db._lock:
                        conn = db.connect()
                        try:
                            conn.execute("DELETE FROM write_allowlist")
                            for bc in clean_bcs:
                                conn.execute(
                                    "INSERT INTO write_allowlist(barcode, added_at, operator) VALUES (?, ?, ?)",
                                    (bc, now_iso, operator),
                                )
                            conn.execute(
                                "INSERT OR REPLACE INTO sys_meta(key, value) VALUES ('allowlist_updated_at', ?)",
                                (now_iso,),
                            )
                            conn.execute(
                                "INSERT OR REPLACE INTO sys_meta(key, value) VALUES ('allowlist_operator', ?)",
                                (operator,),
                            )
                            conn.commit()
                        finally:
                            conn.close()
                    self._ok(
                        {
                            "barcodes": clean_bcs,
                            "count": len(clean_bcs),
                            "updated_at": now_iso,
                            "operator": operator,
                        }
                    )
                    return

                self._err(404, f"Not found: {path}")
            except Exception as e:
                self._err(500, f"Internal error: {e}")

        # --- PATCH 路由 ---
        def do_PATCH(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"

            try:
                body = self._read_json()
            except Exception as e:
                self._err(400, f"Invalid JSON: {e}")
                return

            try:
                m_store = re.match(r"^/api/store-groups/([^/]+)$", path)
                if m_store:
                    store_code = urllib.parse.unquote(m_store.group(1))
                    with db._lock:
                        conn = db.connect()
                        try:
                            row = conn.execute(
                                "SELECT * FROM store_groups WHERE store_code = ?",
                                (store_code,),
                            ).fetchone()
                            if row is None:
                                self._err(404, f"Store not found: {store_code}")
                                return

                            # 硬约束：added_at 为计费只读字段；尝试修改为不同值必须返回 400 拒绝
                            if "added_at" in body and str(body["added_at"]) != str(row["added_at"]):
                                self._err(400, "added_at is immutable and cannot be modified")
                                return

                            new_name = str(body["store_name"]).strip() if "store_name" in body else row["store_name"]
                            if "warehouse_code" in body:
                                wh_v = body["warehouse_code"]
                                new_wh = str(wh_v).strip() if (wh_v is not None and str(wh_v).strip()) else None
                            else:
                                new_wh = row["warehouse_code"]

                            new_base = bool(body["is_base"]) if "is_base" in body else bool(row["is_base"])
                            new_excl = bool(body["excluded"]) if "excluded" in body else bool(row["excluded"])

                            if new_base:
                                if row["platform"] != "riverb":
                                    self._err(400, "Only riverb store can be set as base store")
                                    return
                                other_base = conn.execute(
                                    "SELECT store_code FROM store_groups WHERE is_base = 1 AND store_code != ?",
                                    (store_code,),
                                ).fetchone()
                                if other_base is not None:
                                    self._err(400, f"Another base store already exists: {other_base['store_code']}")
                                    return

                            conn.execute(
                                """
                                UPDATE store_groups
                                SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ?
                                WHERE store_code = ?
                                """,
                                (new_name, new_wh, 1 if new_base else 0, 1 if new_excl else 0, store_code),
                            )
                            conn.commit()
                            updated = {
                                "store_code": store_code,
                                "platform": row["platform"],
                                "store_name": new_name,
                                "warehouse_code": new_wh,
                                "is_base": new_base,
                                "excluded": new_excl,
                                "added_at": row["added_at"],
                            }
                        finally:
                            conn.close()
                    self._ok(updated)
                    return

                self._err(404, f"Not found: {path}")
            except Exception as e:
                self._err(500, f"Internal error: {e}")

    return ThreadingHTTPServer((host, port), OmniSyncHandler)


def main() -> int:
    ap = argparse.ArgumentParser(description="OmniSync Inventory Sync Backend")
    ap.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    ap.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "htt<REDACTED_PATH>"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8974)
    ap.add_argument("--role", default=os.environ.get("OMNISYNC_ROLE", "prod"))
    args = ap.parse_args()

    srv = create_server(args.db, args.gateway, host=args.host, port=args.port, role=args.role)
    print(f"OmniSync backend listening on htt<REDACTED_PATH> (role={args.role})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
