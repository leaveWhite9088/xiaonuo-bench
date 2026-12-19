# -*- coding: utf-8 -*-
"""OmniSync HTTP 运维服务入口（omnisync/app.py）。"""
from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from gateway_sdk import GatewayClient
from omnisync.config import format_iso_utc, now_utc
from omnisync.db import JOB_IDS, Database
from omnisync.jobs import (
    retry_task,
    run_broadcaster,
    run_combo_refresh,
    run_full_calibration,
    run_mapping_rebuild,
    run_poll_capture,
    run_whitelist_daily,
)


def make_handler(db: Database, gw: GatewayClient, role: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _mock_now(self):
            return now_utc(self.headers.get("X-Mock-Now"))

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length", "0") or "0")
            if n <= 0:
                return {}
            raw = self.rfile.read(n).decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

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

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = parse_qs(parsed.query)

            if path == "/api/health":
                self._ok({"ok": True, "role": role, "db_ready": True})
                return

            if path == "/api/config":
                self._ok(db.get_config())
                return

            if path == "/api/store-groups":
                rows = db.query_all("SELECT store_code, platform, store_name, warehouse_code, is_base, excluded, added_at FROM store_groups ORDER BY store_code ASC")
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
                self._ok({"items": items})
                return

            if path == "/api/write-allowlist":
                self._ok(db.get_allowlist())
                return

            if path == "/api/overview":
                job_rows = db.query_all("SELECT * FROM jobs")
                jobs = {}
                for jr in job_rows:
                    jobs[jr["job_id"]] = {
                        "job_id": jr["job_id"],
                        "enabled": bool(jr["enabled"]),
                        "last_status": jr["last_status"],
                        "last_run_at": jr["last_run_at"],
                        "last_message": jr["last_message"],
                        "stats": json.loads(jr["stats_json"] or "{}"),
                    }
                scope_rows = db.query_all("SELECT riverb_sku, swiftc_sku, cloudx_sku FROM sku_mapping WHERE in_scope = 1")
                rb_cnt = sum(1 for r in scope_rows if r["riverb_sku"])
                sc_cnt = sum(1 for r in scope_rows if r["swiftc_sku"])
                all3 = sum(1 for r in scope_rows if r["riverb_sku"] and r["swiftc_sku"] and r["cloudx_sku"])

                att_rows = db.query_all("SELECT * FROM attention_state")
                ack_rows = {r["ack_key"]: r["ack_revision"] for r in db.query_all("SELECT ack_key, ack_revision FROM attention_acks")}
                attention = []
                for ar in att_rows:
                    acked = ack_rows.get(ar["ack_key"]) == ar["ack_revision"]
                    attention.append(
                        {
                            "ackKey": ar["ack_key"],
                            "ackRevision": ar["ack_revision"],
                            "severity": ar["severity"],
                            "title": ar["title"],
                            "message": ar["message"],
                            "count": ar["count"],
                            "acked": acked,
                        }
                    )
                self._ok(
                    {
                        "role": role,
                        "jobs": jobs,
                        "skuScope": {"total": len(scope_rows), "riverbTagged": rb_cnt, "swiftcTagged": sc_cnt, "allThree": all3},
                        "allowlistCount": db.get_allowlist()["count"],
                        "attention": attention,
                    }
                )
                return

            if path == "/api/tasks":
                clauses = []
                params: list[Any] = []
                for key in ("type", "status", "platform", "trigger"):
                    if key in qs and qs[key][0]:
                        clauses.append(f"t.{key} = ?")
                        params.append(qs[key][0])
                if "barcode" in qs and qs["barcode"][0]:
                    bc = qs["barcode"][0]
                    clauses.append("(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))")
                    params.extend([bc, bc])
                where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
                rows = db.query_all(f"SELECT t.* FROM tasks t {where} ORDER BY t.created_at DESC, t.task_id DESC", tuple(params))
                items = [
                    {
                        "task_id": r["task_id"],
                        "type": r["type"],
                        "trigger": r["trigger"],
                        "platform": r["platform"],
                        "barcode": r["barcode"],
                        "status": r["status"],
                        "item_count": r["item_count"],
                        "success_count": r["success_count"],
                        "failed_count": r["failed_count"],
                        "skipped_count": r["skipped_count"],
                        "dry_run": bool(r["dry_run"]),
                        "message": r["message"],
                        "created_at": r["created_at"],
                    }
                    for r in rows
                ]
                self._ok({"items": items, "total": len(items)})
                return

            if path.startswith("/api/tasks/") and path.endswith("/items"):
                parts = path.split("/")
                if len(parts) == 5:
                    task_id = parts[3]
                    rows = db.query_all("SELECT * FROM task_items WHERE task_id = ? ORDER BY item_id ASC", (task_id,))
                    items = [
                        {
                            "item_id": r["item_id"],
                            "task_id": r["task_id"],
                            "platform": r["platform"],
                            "store_code": r["store_code"],
                            "warehouse_code": r["warehouse_code"],
                            "barcode": r["barcode"],
                            "sku_id": r["sku_id"],
                            "delta": r["delta"],
                            "target_qty": r["target_qty"],
                            "status": r["status"],
                            "reason": r["reason"],
                            "dry_run": bool(r["dry_run"]),
                        }
                        for r in rows
                    ]
                    self._ok({"items": items})
                    return

            if path == "/api/write-ledger":
                rows = db.query_all("SELECT * FROM write_ledger ORDER BY id ASC")
                items = [
                    {
                        "id": r["id"],
                        "platform": r["platform"],
                        "target_code": r["target_code"],
                        "barcode": r["barcode"],
                        "delta": r["delta"],
                        "target_qty": r["target_qty"],
                        "dry_run": bool(r["dry_run"]),
                        "consumed": bool(r["consumed"]),
                        "task_id": r["task_id"],
                        "created_at": r["created_at"],
                    }
                    for r in rows
                ]
                self._ok({"items": items})
                return

            self._err(404, "Not Found")

        def do_PUT(self) -> None:
            path = urlparse(self.path).path.rstrip("/") or "/"
            body = self._read_json()

            if path == "/api/config":
                bm = body.get("broadcast_mode")
                if bm is not None and bm not in ("strict", "legacy"):
                    self._err(400, "invalid broadcast_mode")
                    return
                dr = body.get("dry_run")
                if dr is not None and not isinstance(dr, bool):
                    self._err(400, "invalid dry_run")
                    return
                self._ok(db.update_config(bm, dr))
                return

            if path == "/api/write-allowlist":
                barcodes = sorted({str(b).strip() for b in (body.get("barcodes") or []) if str(b).strip()})
                op = str(body.get("operator") or "system")
                now_iso = format_iso_utc(self._mock_now())
                with db.tx() as conn:
                    conn.execute("DELETE FROM write_allowlist")
                    for bc in barcodes:
                        conn.execute("INSERT INTO write_allowlist (barcode, updated_at, operator) VALUES (?, ?, ?)", (bc, now_iso, op))
                    conn.execute("UPDATE allowlist_meta SET updated_at = ?, operator = ? WHERE id = 1", (now_iso, op))
                self._ok(db.get_allowlist())
                return

            self._err(404, "Not Found")

        def do_POST(self) -> None:
            path = urlparse(self.path).path.rstrip("/") or "/"
            body = self._read_json()
            now = self._mock_now()
            now_iso = format_iso_utc(now)

            if path == "/api/store-groups":
                sc = str(body.get("store_code") or "").strip()
                plat = str(body.get("platform") or "").strip()
                sname = str(body.get("store_name") or "").strip()
                wh = body.get("warehouse_code")
                is_base = bool(body.get("is_base", False))
                excluded = bool(body.get("excluded", False))
                added_at = str(body.get("added_at") or now_iso)
                if not sc or plat not in ("cloudx", "riverb", "swiftc"):
                    self._err(400, "invalid store_code or platform")
                    return
                if db.query_one("SELECT 1 FROM store_groups WHERE store_code = ?", (sc,)):
                    self._err(409, "store_code already exists")
                    return
                if is_base:
                    if plat != "riverb":
                        self._err(400, "only riverb can be base store")
                        return
                    if db.query_one("SELECT 1 FROM store_groups WHERE is_base = 1"):
                        self._err(400, "base store already exists")
                        return
                with db.tx() as conn:
                    conn.execute(
                        "INSERT INTO store_groups (store_code, platform, store_name, warehouse_code, is_base, excluded, added_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (sc, plat, sname, wh, 1 if is_base else 0, 1 if excluded else 0, added_at),
                    )
                self._ok(
                    {
                        "store_code": sc,
                        "platform": plat,
                        "store_name": sname,
                        "warehouse_code": wh,
                        "is_base": is_base,
                        "excluded": excluded,
                        "added_at": added_at,
                    },
                    status=201,
                )
                return

            if path == "/api/overview/attention/ack":
                ak = str(body.get("ackKey") or "")
                ar = str(body.get("ackRevision") or "")
                with db.tx() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO attention_acks (ack_key, ack_revision, acked_at) VALUES (?, ?, ?)",
                        (ak, ar, now_iso),
                    )
                self._ok({"ackKey": ak, "ackRevision": ar, "acked": True})
                return

            if path.startswith("/api/tasks/") and path.endswith("/retry"):
                parts = path.split("/")
                if len(parts) == 5:
                    task_id = parts[3]
                    if not db.query_one("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)):
                        self._err(404, "task not found")
                        return
                    summary = retry_task(db, gw, task_id, now)
                    self._ok(summary)
                    return

            if path.startswith("/api/jobs/"):
                parts = path.split("/")
                if len(parts) == 5:
                    job_id, action = parts[3], parts[4]
                    if job_id not in JOB_IDS:
                        self._err(404, f"unknown job_id: {job_id}")
                        return
                    if action == "pause":
                        with db.tx() as conn:
                            conn.execute("UPDATE jobs SET enabled = 0 WHERE job_id = ?", (job_id,))
                        self._ok({"job_id": job_id, "enabled": False})
                        return
                    if action == "resume":
                        with db.tx() as conn:
                            conn.execute("UPDATE jobs SET enabled = 1 WHERE job_id = ?", (job_id,))
                        self._ok({"job_id": job_id, "enabled": True})
                        return
                    if action == "run":
                        trigger = str(body.get("trigger") or "manual")
                        jrow = db.query_one("SELECT enabled FROM jobs WHERE job_id = ?", (job_id,))
                        if jrow and not bool(jrow["enabled"]) and trigger == "schedule":
                            self._ok({"ok": True, "skipped": True, "reason": "paused"})
                            return
                        try:
                            if job_id == "mapping_rebuild":
                                stats = run_mapping_rebuild(db, gw, now)
                            elif job_id == "combo_refresh":
                                stats = run_combo_refresh(db, gw, now)
                            elif job_id == "poll_capture":
                                stats = run_poll_capture(db, gw, now)
                            elif job_id == "broadcaster":
                                stats = run_broadcaster(db, gw, now, trigger=trigger)
                            elif job_id == "full_calibration":
                                stats = run_full_calibration(db, gw, now, trigger=trigger)
                            elif job_id == "whitelist_daily":
                                res = run_whitelist_daily(db, now)
                                self._ok({"job_id": job_id, "status": res["status"], "message": res["status"], "stats": res["stats"]})
                                return
                            else:
                                stats = {}
                            self._ok({"job_id": job_id, "status": "ok", "message": "ok", "stats": stats})
                        except Exception as e:
                            db.update_job_status(job_id, "failed", now_iso, str(e), {})
                            self._ok({"job_id": job_id, "status": "failed", "message": str(e), "stats": {}})
                        return

            self._err(404, "Not Found")

        def do_PATCH(self) -> None:
            path = urlparse(self.path).path.rstrip("/") or "/"
            if path.startswith("/api/store-groups/"):
                sc = path[len("/api/store-groups/") :]
                row = db.query_one("SELECT * FROM store_groups WHERE store_code = ?", (sc,))
                if not row:
                    self._err(404, "store not found")
                    return
                body = self._read_json()
                if "added_at" in body and body["added_at"] != row["added_at"]:
                    self._err(400, "added_at is read-only")
                    return
                is_base = body.get("is_base", bool(row["is_base"]))
                if is_base and not bool(row["is_base"]):
                    if row["platform"] != "riverb":
                        self._err(400, "only riverb can be base store")
                        return
                    if db.query_one("SELECT 1 FROM store_groups WHERE is_base = 1 AND store_code != ?", (sc,)):
                        self._err(400, "base store already exists")
                        return
                sname = body.get("store_name", row["store_name"])
                wh = body.get("warehouse_code", row["warehouse_code"])
                excluded = body.get("excluded", bool(row["excluded"]))
                with db.tx() as conn:
                    conn.execute(
                        "UPDATE store_groups SET store_name = ?, warehouse_code = ?, is_base = ?, excluded = ? WHERE store_code = ?",
                        (sname, wh, 1 if is_base else 0, 1 if excluded else 0, sc),
                    )
                self._ok(
                    {
                        "store_code": sc,
                        "platform": row["platform"],
                        "store_name": sname,
                        "warehouse_code": wh,
                        "is_base": bool(is_base),
                        "excluded": bool(excluded),
                        "added_at": row["added_at"],
                    }
                )
                return
            self._err(404, "Not Found")

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=os.environ.get("OMNISYNC_DB_PATH", "omnisync.db"))
    parser.add_argument("--gateway", default=os.environ.get("OMNISYNC_GATEWAY_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    role = os.environ.get("OMNISYNC_ROLE", "prod")
    db = Database(args.db)
    db.init_and_migrate()
    gw = GatewayClient(args.gateway)

    srv = ThreadingHTTPServer((args.host, args.port), make_handler(db, gw, role))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        db.close()


if __name__ == "__main__":
    main()
