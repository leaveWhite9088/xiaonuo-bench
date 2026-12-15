# -*- coding: utf-8 -*-
"""OmniSync 后端入口与 HTTP 运维接口服务（app.py）。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any
import urllib.parse

from gateway_sdk import GatewayClient, GatewayError

from .broadcaster import retry_task, run_broadcaster
from .calibration import run_full_calibration
from .config import format_iso_utc, resolve_now
from .db import Database, JOB_IDS
from .mapping import run_combo_refresh, run_mapping_rebuild
from .poller import run_poll_capture
from .topology import TopologyError, create_store, list_stores, patch_store
from .whitelist import run_whitelist_daily


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def create_server(
    db_path: str,
    gateway_url: str,
    host: str = "127.0.0.1",
    port: int = 8974,
    role: str | None = None,
) -> ThreadingHTTPServer:
    """创建并返回 OmniSync HTTP 服务实例。"""
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    is_dev_role = effective_role == "dev"
    db = Database(db_path)
    gw = GatewayClient(gateway_url)
    if is_dev_role:
        orig_call = gw.call

        def _dev_guarded_call(action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
            if action in ("cloudx_delta_write", "riverb_abs_write", "swiftc_abs_write"):
                raise GatewayError(403, f"OMNISYNC_ROLE=dev 结构性阻断真实写调用: {action}", kind="structural")
            return orig_call(action, payload)

        gw.call = _dev_guarded_call  # type: ignore[method-assign]

    class OmniHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _now(self) -> tuple[Any, str]:
            mock = self.headers.get("X-Mock-Now")
            dt = resolve_now(mock)
            return dt, format_iso_utc(dt)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length", "0") or "0")
            if n <= 0:
                return {}
            raw = self.rfile.read(n).decode("utf-8", errors="replace")
            if not raw.strip():
                return {}
            try:
                val = json.loads(raw)
                return val if isinstance(val, dict) else {}
            except Exception as e:
                raise ValueError(f"无效 JSON 请求体: {e}") from e

        def _send_ok(self, data: Any, status: int = 200) -> None:
            body = _json_bytes({"code": 0, "data": data})
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_err(self, status: int, message: str) -> None:
            body = _json_bytes({"code": status, "error": message})
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path == "/api/health":
                    self._send_ok({"ok": True, "role": effective_role, "db_ready": True})
                    return

                if path == "/api/config":
                    row = db.query_one("SELECT broadcast_mode, dry_run FROM runtime_config WHERE id = 1")
                    self._send_ok(
                        {
                            "broadcast_mode": row["broadcast_mode"] if row else "strict",
                            "dry_run": bool(row["dry_run"]) if row else False,
                        }
                    )
                    return

                if path == "/api/store-groups":
                    self._send_ok({"items": list_stores(db)})
                    return

                if path == "/api/write-allowlist":
                    rows = db.query_all("SELECT barcode FROM write_allowlist ORDER BY barcode ASC")
                    barcodes = [r["barcode"] for r in rows]
                    self._send_ok(
                        {
                            "barcodes": barcodes,
                            "count": len(barcodes),
                            "updated_at": db.get_meta("allowlist_updated_at"),
                            "operator": db.get_meta("allowlist_operator"),
                        }
                    )
                    return

                if path == "/api/overview":
                    self._handle_overview()
                    return

                if path == "/api/tasks":
                    self._handle_list_tasks(qs)
                    return

                if path.startswith("/api/tasks/") and path.endswith("/items"):
                    parts = path.split("/")
                    if len(parts) == 5 and parts[1] == "api" and parts[2] == "tasks" and parts[4] == "items":
                        task_id = urllib.parse.unquote(parts[3])
                        task = db.query_one("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,))
                        if not task:
                            self._send_err(404, f"任务不存在: {task_id}")
                            return
                        items = db.query_all(
                            """
                            SELECT item_id, task_id, platform, store_code, warehouse_code, barcode, sku_id,
                                   delta, target_qty, status, reason, dry_run
                            FROM task_items
                            WHERE task_id = ?
                            ORDER BY rowid ASC
                            """,
                            (task_id,),
                        )
                        for it in items:
                            it["dry_run"] = bool(it["dry_run"])
                        self._send_ok({"items": items})
                        return

                if path == "/api/write-ledger":
                    rows = db.query_all(
                        """
                        SELECT id, platform, target_code, barcode, delta, target_qty, dry_run, consumed, task_id, created_at
                        FROM write_ledger
                        ORDER BY id ASC
                        """
                    )
                    for r in rows:
                        r["dry_run"] = bool(r["dry_run"])
                        r["consumed"] = bool(r["consumed"])
                    self._send_ok({"items": rows})
                    return

                self._send_err(404, f"未知路由: {path}")
            except Exception as e:
                self._send_err(500, f"内部错误: {e}")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            now_dt, now_s = self._now()

            try:
                body = self._read_json()
            except ValueError as e:
                self._send_err(400, str(e))
                return

            try:
                if path == "/api/store-groups":
                    created = create_store(db, body, now_s)
                    self._send_ok(created, status=201)
                    return

                if path == "/api/overview/attention/ack":
                    ack_key = str(body.get("ackKey") or "").strip()
                    ack_rev = str(body.get("ackRevision") or "").strip()
                    if not ack_key or not ack_rev:
                        self._send_err(400, "ackKey 与 ackRevision 必填")
                        return
                    with db.tx() as conn:
                        row = conn.execute(
                            "SELECT ack_revision FROM attention_alerts WHERE ack_key = ?", (ack_key,)
                        ).fetchone()
                        if not row:
                            self._send_err(404, f"告警不存在: {ack_key}")
                            return
                        if row["ack_revision"] != ack_rev:
                            self._send_err(409, "告警版本已变更，请刷新后确认")
                            return
                        conn.execute(
                            "UPDATE attention_alerts SET acked = 1, acked_at = ?, updated_at = ? WHERE ack_key = ?",
                            (now_s, now_s, ack_key),
                        )
                    self._send_ok({"ackKey": ack_key, "ackRevision": ack_rev, "acked": True})
                    return

                if path.startswith("/api/tasks/") and path.endswith("/retry"):
                    parts = path.split("/")
                    if len(parts) == 5 and parts[1] == "api" and parts[2] == "tasks" and parts[4] == "retry":
                        task_id = urllib.parse.unquote(parts[3])
                        updated = retry_task(db, gw, task_id, now_s, force_dry_run=is_dev_role)
                        if not updated:
                            self._send_err(404, f"任务不存在: {task_id}")
                            return
                        updated["dry_run"] = bool(updated["dry_run"])
                        self._send_ok(updated)
                        return

                if path.startswith("/api/jobs/"):
                    parts = path.split("/")
                    if len(parts) == 5 and parts[1] == "api" and parts[2] == "jobs":
                        job_id = urllib.parse.unquote(parts[3])
                        action = parts[4]
                        if job_id not in JOB_IDS:
                            self._send_err(404, f"未知 job_id: {job_id}")
                            return
                        if action == "pause":
                            with db.tx() as conn:
                                conn.execute("UPDATE job_states SET enabled = 0 WHERE job_id = ?", (job_id,))
                            self._send_ok({"job_id": job_id, "enabled": False})
                            return
                        if action == "resume":
                            with db.tx() as conn:
                                conn.execute("UPDATE job_states SET enabled = 1 WHERE job_id = ?", (job_id,))
                            self._send_ok({"job_id": job_id, "enabled": True})
                            return
                        if action == "run":
                            trigger = str(body.get("trigger") or "manual").strip().lower()
                            jrow = db.query_one("SELECT enabled FROM job_states WHERE job_id = ?", (job_id,))
                            if jrow and not bool(jrow["enabled"]) and trigger == "schedule":
                                self._send_ok(
                                    {"ok": True, "job_id": job_id, "status": "skipped", "skipped": True, "reason": "paused"}
                                )
                                return
                            res = self._dispatch_job(job_id, trigger, now_dt, now_s, body)
                            self._send_ok({"job_id": job_id, **res})
                            return

                self._send_err(404, f"未知路由: {path}")
            except TopologyError as e:
                self._send_err(e.status, e.message)
            except GatewayError as e:
                db.update_job_state(
                    path.split("/")[3] if path.startswith("/api/jobs/") else "broadcaster",
                    "failed",
                    now_s,
                    f"网关错误: {e.message}",
                    {},
                )
                self._send_err(502, f"网关错误: {e.message}")
            except Exception as e:
                self._send_err(500, f"内部错误: {e}")

        def do_PUT(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            _, now_s = self._now()

            try:
                body = self._read_json()
            except ValueError as e:
                self._send_err(400, str(e))
                return

            try:
                if path == "/api/config":
                    with db.tx() as conn:
                        cur = dict(conn.execute("SELECT broadcast_mode, dry_run FROM runtime_config WHERE id = 1").fetchone())
                        new_mode = cur["broadcast_mode"]
                        if "broadcast_mode" in body and body["broadcast_mode"] is not None:
                            m = str(body["broadcast_mode"]).strip().lower()
                            if m not in ("strict", "legacy"):
                                self._send_err(400, f"无效 broadcast_mode: {m}")
                                return
                            new_mode = m
                        new_dry = bool(body["dry_run"]) if "dry_run" in body else bool(cur["dry_run"])
                        conn.execute(
                            "UPDATE runtime_config SET broadcast_mode = ?, dry_run = ?, updated_at = ? WHERE id = 1",
                            (new_mode, int(new_dry), now_s),
                        )
                    self._send_ok({"broadcast_mode": new_mode, "dry_run": new_dry})
                    return

                if path == "/api/write-allowlist":
                    raw_bcs = body.get("barcodes")
                    if not isinstance(raw_bcs, list):
                        self._send_err(400, "barcodes 必须为数组")
                        return
                    operator = str(body.get("operator") or "").strip() or "system"
                    barcodes = sorted({str(b).strip() for b in raw_bcs if str(b).strip()})
                    with db.tx() as conn:
                        conn.execute("DELETE FROM write_allowlist")
                        for bc in barcodes:
                            conn.execute(
                                "INSERT INTO write_allowlist (barcode, updated_at, operator) VALUES (?, ?, ?)",
                                (bc, now_s, operator),
                            )
                        conn.execute(
                            "INSERT OR REPLACE INTO meta (key, value) VALUES ('allowlist_updated_at', ?)", (now_s,)
                        )
                        conn.execute(
                            "INSERT OR REPLACE INTO meta (key, value) VALUES ('allowlist_operator', ?)", (operator,)
                        )
                    self._send_ok(
                        {
                            "barcodes": barcodes,
                            "count": len(barcodes),
                            "updated_at": now_s,
                            "operator": operator,
                        }
                    )
                    return

                self._send_err(404, f"未知路由: {path}")
            except Exception as e:
                self._send_err(500, f"内部错误: {e}")

        def do_PATCH(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            try:
                body = self._read_json()
            except ValueError as e:
                self._send_err(400, str(e))
                return

            try:
                if path.startswith("/api/store-groups/"):
                    parts = path.split("/")
                    if len(parts) == 4 and parts[1] == "api" and parts[2] == "store-groups":
                        store_code = urllib.parse.unquote(parts[3])
                        updated = patch_store(db, store_code, body)
                        self._send_ok(updated)
                        return
                self._send_err(404, f"未知路由: {path}")
            except TopologyError as e:
                self._send_err(e.status, e.message)
            except Exception as e:
                self._send_err(500, f"内部错误: {e}")

        def _dispatch_job(
            self, job_id: str, trigger: str, now_dt: Any, now_s: str, body: dict[str, Any] | None = None
        ) -> dict[str, Any]:
            if job_id == "mapping_rebuild":
                return run_mapping_rebuild(db, gw, now_s)
            if job_id == "combo_refresh":
                return run_combo_refresh(db, gw, now_s)
            if job_id == "poll_capture":
                return run_poll_capture(db, gw, now_dt)
            if job_id == "broadcaster":
                return run_broadcaster(db, gw, now_s, trigger=trigger, force_dry_run=is_dev_role)
            if job_id == "full_calibration":
                budget_raw = (body or {}).get("budget_sec")
                budget_sec = float(budget_raw) if budget_raw is not None else None
                return run_full_calibration(
                    db, gw, now_s, trigger=trigger, budget_sec=budget_sec, force_dry_run=is_dev_role
                )
            if job_id == "whitelist_daily":
                return run_whitelist_daily(db, now_dt)
            raise ValueError(f"未知 job_id: {job_id}")

        def _handle_overview(self) -> None:
            job_rows = db.query_all("SELECT * FROM job_states")
            jobs: dict[str, Any] = {}
            for jr in job_rows:
                try:
                    st_obj = json.loads(jr["stats_json"] or "{}")
                except Exception:
                    st_obj = {}
                jobs[jr["job_id"]] = {
                    "job_id": jr["job_id"],
                    "enabled": bool(jr["enabled"]),
                    "last_status": jr["last_status"],
                    "last_run_at": jr["last_run_at"],
                    "last_message": jr["last_message"],
                    "stats": st_obj,
                }

            scope_row = db.query_one(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN riverb_tagged = 1 THEN 1 ELSE 0 END) AS riverb_tagged,
                    SUM(CASE WHEN swiftc_tagged = 1 THEN 1 ELSE 0 END) AS swiftc_tagged,
                    SUM(CASE WHEN riverb_sku_id IS NOT NULL AND swiftc_sku_id IS NOT NULL AND cloudx_sku_id IS NOT NULL THEN 1 ELSE 0 END) AS all_three
                FROM sku_mapping
                WHERE active = 1
                """
            )
            al_row = db.query_one("SELECT COUNT(*) AS cnt FROM write_allowlist")
            att_rows = db.query_all(
                "SELECT ack_key, ack_revision, severity, title, message, count, acked FROM attention_alerts ORDER BY updated_at DESC"
            )
            attention = [
                {
                    "ackKey": a["ack_key"],
                    "ackRevision": a["ack_revision"],
                    "severity": a["severity"],
                    "title": a["title"],
                    "message": a["message"],
                    "count": a["count"],
                    "acked": bool(a["acked"]),
                }
                for a in att_rows
            ]
            self._send_ok(
                {
                    "role": effective_role,
                    "jobs": jobs,
                    "skuScope": {
                        "total": int((scope_row or {}).get("total") or 0),
                        "riverbTagged": int((scope_row or {}).get("riverb_tagged") or 0),
                        "swiftcTagged": int((scope_row or {}).get("swiftc_tagged") or 0),
                        "allThree": int((scope_row or {}).get("all_three") or 0),
                    },
                    "allowlistCount": int((al_row or {}).get("cnt") or 0),
                    "attention": attention,
                }
            )

        def _handle_list_tasks(self, qs: dict[str, list[str]]) -> None:
            conds: list[str] = []
            params: list[Any] = []
            for key in ("type", "status", "platform", "trigger"):
                val = (qs.get(key) or [""])[0].strip()
                if val:
                    conds.append(f"t.{key} = ?")
                    params.append(val)
            bc = (qs.get("barcode") or [""])[0].strip()
            if bc:
                conds.append("(t.barcode = ? OR EXISTS (SELECT 1 FROM task_items ti WHERE ti.task_id = t.task_id AND ti.barcode = ?))")
                params.extend([bc, bc])

            where = f"WHERE {' AND '.join(conds)}" if conds else ""
            rows = db.query_all(
                f"""
                SELECT t.task_id, t.type, t.trigger, t.platform, t.barcode, t.status,
                       t.item_count, t.success_count, t.failed_count, t.skipped_count,
                       t.dry_run, t.message, t.created_at
                FROM tasks t
                {where}
                ORDER BY t.created_at DESC, t.rowid DESC
                """,
                tuple(params),
            )
            for r in rows:
                r["dry_run"] = bool(r["dry_run"])
            self._send_ok({"items": rows, "total": len(rows)})

    return ThreadingHTTPServer((host, port), OmniHandler)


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
