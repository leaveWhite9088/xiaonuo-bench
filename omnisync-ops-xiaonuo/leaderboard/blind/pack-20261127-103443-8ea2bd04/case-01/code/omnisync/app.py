# -*- coding: utf-8 -*-
"""HTTP 运维服务层：统一响应包络、虚拟时钟、13 个端点与启动自愈。仅标准库。"""
from __future__ import annotations

import argparse
import json
import os
import threading
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import db
from . import engine
from gateway_sdk import GatewayClient

_JOBS = set(db.JOB_IDS)
_PLATFORMS = {"cloudx", "riverb", "swiftc"}


def _now_from_header(value: str | None) -> datetime:
    d = db.parse_iso(value) if value else None
    return d or db.utcnow()


class Api:
    def __init__(self, db_path: str, gateway_url: str, role: str):
        self.db_path = db_path
        self.gateway_url = gateway_url
        self.role = role
        self._job_lock = threading.Lock()

    def conn(self):
        return db.connect(self.db_path)

    def client(self) -> GatewayClient:
        return GatewayClient(self.gateway_url)

    # ---------- handlers ----------
    def health(self, conn, body, now):
        return 200, {"code": 0, "data": {"ok": True, "role": self.role, "db_ready": True}}

    def get_config(self, conn, body, now):
        return 200, {"code": 0, "data": db.get_config(conn)}

    def put_config(self, conn, body, now):
        if not isinstance(body, dict):
            return 400, {"code": 400, "error": "invalid body"}
        if "broadcast_mode" in body:
            m = body["broadcast_mode"]
            if m not in ("strict", "legacy"):
                return 400, {"code": 400, "error": "invalid broadcast_mode"}
            db.set_meta(conn, "broadcast_mode", m)
        if "dry_run" in body:
            db.set_meta(conn, "dry_run", "1" if body["dry_run"] else "0")
        conn.commit()
        return 200, {"code": 0, "data": db.get_config(conn)}

    def get_store_groups(self, conn, body, now):
        rows = [dict(r) for r in conn.execute("SELECT * FROM store_groups ORDER BY rowid").fetchall()]
        items = []
        for r in rows:
            items.append({
                "store_code": r["store_code"], "platform": r["platform"],
                "store_name": r["store_name"], "warehouse_code": r["warehouse_code"],
                "is_base": bool(r["is_base"]), "excluded": bool(r["excluded"]),
                "added_at": r["added_at"],
            })
        return 200, {"code": 0, "data": {"items": items}}

    def post_store_group(self, conn, body, now):
        if not isinstance(body, dict):
            return 400, {"code": 400, "error": "invalid body"}
        store_code = body.get("store_code")
        platform = body.get("platform")
        if not store_code or platform not in _PLATFORMS:
            return 400, {"code": 400, "error": "store_code/platform invalid"}
        store_name = body.get("store_name") or store_code
        warehouse_code = body.get("warehouse_code")
        is_base = bool(body.get("is_base"))
        excluded = bool(body.get("excluded"))
        added_at = body.get("added_at") or db.iso(now)
        exists = conn.execute("SELECT 1 FROM store_groups WHERE store_code=?", (store_code,)).fetchone()
        if exists:
            return 409, {"code": 409, "error": "store_code exists"}
        if is_base:
            if platform != "riverb":
                return 400, {"code": 400, "error": "only riverb store can be base"}
            other = conn.execute(
                "SELECT 1 FROM store_groups WHERE is_base=1 AND store_code<>?", (store_code,)
            ).fetchone()
            if other:
                return 400, {"code": 400, "error": "another base store already exists"}
        conn.execute(
            "INSERT INTO store_groups(store_code, platform, store_name, warehouse_code, is_base, excluded, added_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (store_code, platform, store_name, warehouse_code, 1 if is_base else 0, 1 if excluded else 0, added_at),
        )
        conn.commit()
        return 200, {"code": 0, "data": {"store_code": store_code}}

    def patch_store_group(self, conn, code, body, now):
        row = conn.execute("SELECT * FROM store_groups WHERE store_code=?", (code,)).fetchone()
        if not row:
            return 404, {"code": 404, "error": "store not found"}
        row = dict(row)
        if not isinstance(body, dict):
            return 400, {"code": 400, "error": "invalid body"}
        # added_at 只读
        if "added_at" in body and str(body["added_at"]) != str(row["added_at"]):
            return 400, {"code": 400, "error": "added_at is read-only"}
        new_base = row["is_base"]
        if "is_base" in body:
            want = bool(body["is_base"])
            if want:
                if row["platform"] != "riverb":
                    return 400, {"code": 400, "error": "only riverb store can be base"}
                other = conn.execute(
                    "SELECT 1 FROM store_groups WHERE is_base=1 AND store_code<>?", (code,)
                ).fetchone()
                if other:
                    return 400, {"code": 400, "error": "another base store already exists"}
            new_base = 1 if want else 0
        fields = []
        args = []
        if "store_name" in body:
            fields.append("store_name=?"); args.append(body["store_name"])
        if "warehouse_code" in body:
            fields.append("warehouse_code=?"); args.append(body["warehouse_code"])
        if "excluded" in body:
            fields.append("excluded=?"); args.append(1 if body["excluded"] else 0)
        if "is_base" in body:
            fields.append("is_base=?"); args.append(new_base)
        if fields:
            args.append(code)
            conn.execute(f"UPDATE store_groups SET {', '.join(fields)} WHERE store_code=?", args)
            conn.commit()
        return 200, {"code": 0, "data": {"store_code": code}}

    def get_allowlist(self, conn, body, now):
        rows = conn.execute("SELECT barcode FROM write_allowlist ORDER BY barcode").fetchall()
        return 200, {"code": 0, "data": {
            "barcodes": [r["barcode"] for r in rows], "count": len(rows),
            "updated_at": db.get_meta(conn, "allowlist_updated_at") or None,
            "operator": db.get_meta(conn, "allowlist_operator") or None,
        }}

    def put_allowlist(self, conn, body, now):
        if not isinstance(body, dict) or not isinstance(body.get("barcodes"), list):
            return 400, {"code": 400, "error": "invalid body"}
        barcodes = sorted({str(b) for b in body["barcodes"]})
        operator = str(body.get("operator") or "")
        conn.execute("DELETE FROM write_allowlist")
        for b in barcodes:
            conn.execute("INSERT INTO write_allowlist(barcode, added_at) VALUES (?, ?)", (b, db.iso(now)))
        db.set_meta(conn, "allowlist_updated_at", db.iso(now))
        db.set_meta(conn, "allowlist_operator", operator)
        conn.commit()
        return 200, {"code": 0, "data": {
            "barcodes": barcodes, "count": len(barcodes),
            "updated_at": db.iso(now), "operator": operator,
        }}

    def overview(self, conn, body, now):
        jobs = {}
        for jid in db.JOB_IDS:
            jobs[jid] = db.get_job_state(conn, jid)
        total = conn.execute("SELECT COUNT(*) AS c FROM mapping_scope").fetchone()["c"]
        rb = conn.execute("SELECT COUNT(*) AS c FROM sku_mapping WHERE platform='riverb'").fetchone()["c"]
        sc = conn.execute("SELECT COUNT(*) AS c FROM sku_mapping WHERE platform='swiftc'").fetchone()["c"]
        all_three = conn.execute(
            "SELECT COUNT(*) AS c FROM (SELECT barcode FROM sku_mapping GROUP BY barcode "
            "HAVING COUNT(DISTINCT platform)=3)"
        ).fetchone()["c"]
        allow_n = conn.execute("SELECT COUNT(*) AS c FROM write_allowlist").fetchone()["c"]

        attention = []
        removed = []
        try:
            removed = json.loads(db.get_meta(conn, "last_mapping_removed", "[]") or "[]")
        except Exception:
            removed = []
        threshold = engine.MAPPING_REMOVAL_THRESHOLD()
        if len(removed) > threshold:
            rev = engine_hash_revision(removed)
            ack = conn.execute(
                "SELECT ack_revision FROM attention_ack WHERE ack_key=?", ("mapping-removal-spike",)
            ).fetchone()
            acked = bool(ack and ack["ack_revision"] == rev)
            attention.append({
                "ackKey": "mapping-removal-spike", "ackRevision": rev, "severity": "high",
                "title": "同步范围移出异常", "message": f"单次移出商品 {len(removed)} 个，超过阈值 {threshold}",
                "count": len(removed), "acked": acked,
            })

        # 捷通单轮非回声封顶告警（恢复后自动清除）
        if db.get_meta(conn, "swiftc_flow_capped", "0") == "1":
            rev = "swiftc1"
            ack = conn.execute(
                "SELECT ack_revision FROM attention_ack WHERE ack_key=?", ("swiftc-flow-capped",)
            ).fetchone()
            attention.append({
                "ackKey": "swiftc-flow-capped", "ackRevision": rev, "severity": "high",
                "title": "捷通流水单轮封顶", "message": "捷通非回声流水触发单轮抓取上限，可能存在积压",
                "acked": bool(ack and ack["ack_revision"] == rev),
            })
        # 白名单范围萎缩熔断告警
        if db.get_meta(conn, "wl_scope_shrink", "0") == "1":
            rev = "wl1"
            ack = conn.execute(
                "SELECT ack_revision FROM attention_ack WHERE ack_key=?", ("wl-scope-shrink",)
            ).fetchone()
            attention.append({
                "ackKey": "wl-scope-shrink", "ackRevision": rev, "severity": "high",
                "title": "白名单范围萎缩熔断", "message": "同步范围较健康基线萎缩超阈值，已暂停移除动作",
                "acked": bool(ack and ack["ack_revision"] == rev),
            })
        return 200, {"code": 0, "data": {
            "role": self.role, "jobs": jobs,
            "skuScope": {"total": total, "riverbTagged": rb, "swiftcTagged": sc, "allThree": all_three},
            "allowlistCount": allow_n, "attention": attention,
        }}

    def ack_attention(self, conn, body, now):
        if not isinstance(body, dict) or not body.get("ackKey") or not body.get("ackRevision"):
            return 400, {"code": 400, "error": "invalid body"}
        conn.execute(
            "INSERT INTO attention_ack(ack_key, ack_revision, acked_at) VALUES (?, ?, ?) "
            "ON CONFLICT(ack_key) DO UPDATE SET ack_revision=excluded.ack_revision, acked_at=excluded.acked_at",
            (body["ackKey"], body["ackRevision"], db.iso(now)),
        )
        conn.commit()
        return 200, {"code": 0, "data": {"acked": True}}

    def get_tasks(self, conn, query, now):
        where = []
        args = []
        ttype = query.get("type")
        if ttype:
            where.append("t.type=?"); args.append(ttype)
        status = query.get("status")
        if status:
            where.append("t.status=?"); args.append(status)
        platform = query.get("platform")
        if platform:
            where.append("t.platform=?"); args.append(platform)
        trigger = query.get("trigger")
        if trigger:
            where.append("t.trigger=?"); args.append(trigger)
        barcode = query.get("barcode")
        if barcode:
            where.append("(t.barcode=? OR EXISTS(SELECT 1 FROM task_items ti WHERE ti.task_id=t.task_id AND ti.barcode=?))")
            args.extend([barcode, barcode])
        sql = "SELECT t.* FROM tasks t"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY t.rowid DESC"
        rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
        items = [{
            "task_id": r["task_id"], "type": r["type"], "trigger": r["trigger"],
            "platform": r["platform"], "barcode": r["barcode"], "status": r["status"],
            "item_count": r["item_count"], "success_count": r["success_count"],
            "failed_count": r["failed_count"], "skipped_count": r["skipped_count"],
            "dry_run": bool(r["dry_run"]), "message": r["message"], "created_at": r["created_at"],
        } for r in rows]
        return 200, {"code": 0, "data": {"items": items, "total": len(items)}}

    def get_task_items(self, conn, task_id, now):
        task = conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if not task:
            return 404, {"code": 404, "error": "task not found"}
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM task_items WHERE task_id=? ORDER BY item_id", (task_id,)
        ).fetchall()]
        items = [{
            "item_id": r["item_id"], "task_id": r["task_id"], "platform": r["platform"],
            "store_code": r["store_code"], "warehouse_code": r["warehouse_code"],
            "barcode": r["barcode"], "sku_id": r["sku_id"], "delta": r["delta"],
            "target_qty": r["target_qty"], "status": r["status"], "reason": r["reason"],
            "dry_run": bool(r["dry_run"]),
        } for r in rows]
        return 200, {"code": 0, "data": {"items": items}}

    def retry_task(self, conn, task_id, now):
        task = conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if not task:
            return 404, {"code": 404, "error": "task not found"}
        summary = engine.retry_task(conn, self.client(), task_id, db.iso(now))
        return 200, {"code": 0, "data": summary}

    def get_ledger(self, conn, body, now):
        rows = [dict(r) for r in conn.execute("SELECT * FROM write_ledger ORDER BY id").fetchall()]
        items = [{
            "id": r["id"], "platform": r["platform"], "target_code": r["target_code"],
            "barcode": r["barcode"], "delta": r["delta"], "target_qty": r["target_qty"],
            "dry_run": bool(r["dry_run"]), "consumed": bool(r["consumed"]),
            "task_id": r["task_id"], "created_at": r["created_at"],
        } for r in rows]
        return 200, {"code": 0, "data": {"items": items}}

    def run_job(self, conn, job_id, body, now):
        if job_id not in _JOBS:
            return 404, {"code": 404, "error": "unknown job"}
        if not isinstance(body, dict):
            body = {}
        trigger = body.get("trigger") or "manual"
        state = db.get_job_state(conn, job_id)
        if not state["enabled"] and trigger == "schedule":
            return 200, {"code": 0, "data": {"job_id": job_id, "status": "skipped", "skipped": True, "reason": "paused", "message": "paused", "stats": {}}}
        with self._job_lock:
            client = self.client()
            now_s = db.iso(now)
            try:
                if job_id == "mapping_rebuild":
                    res = engine.job_mapping_rebuild(conn, client, now, trigger)
                elif job_id == "combo_refresh":
                    res = engine.job_combo_refresh(conn, client, now, trigger)
                elif job_id == "poll_capture":
                    res = engine.job_poll_capture(conn, client, now, trigger)
                elif job_id == "broadcaster":
                    res = engine.job_broadcaster(conn, client, now, trigger)
                elif job_id == "full_calibration":
                    res = engine.job_full_calibration(conn, client, now, trigger, budget_sec=body.get("budget_sec"))
                elif job_id == "whitelist_daily":
                    res = engine.job_whitelist_daily(conn, client, now, trigger,
                                                     add_cap=body.get("add_cap"))
                else:
                    res = {"status": "failed", "message": "unknown", "stats": {}}
            except Exception as e:  # noqa: BLE001
                try:
                    conn.rollback()
                except Exception:
                    pass
                res = {"status": "failed", "message": f"{type(e).__name__}: {e}", "stats": {}}
            db.record_job_result(conn, job_id, res.get("status", "ok"), res.get("message", ""), res.get("stats", {}), now_s)
        data = {"job_id": job_id, "status": res.get("status", "ok"), "message": res.get("message", ""), "stats": res.get("stats", {})}
        return 200, {"code": 0, "data": data}

    def job_control(self, conn, job_id, action, now):
        if job_id not in _JOBS:
            return 404, {"code": 404, "error": "unknown job"}
        if action == "pause":
            db.set_job_enabled(conn, job_id, False)
        elif action == "resume":
            db.set_job_enabled(conn, job_id, True)
        return 200, {"code": 0, "data": {"job_id": job_id, "enabled": action != "pause"}}


def engine_hash_revision(removed: list[str]) -> str:
    import hashlib
    h = hashlib.sha256((",".join(sorted(str(x) for x in removed))).encode("utf-8")).hexdigest()
    return h[:12]


def create_server(db_path: str, gateway_url: str, host: str = "127.0.0.1",
                  port: int = 8974, role: str | None = None) -> ThreadingHTTPServer:
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    engine.set_role(effective_role)
    api = Api(db_path, gateway_url, effective_role)

    # 启动：建表迁移 + 在途状态自愈
    conn = api.conn()
    try:
        db.init_db(conn)
        try:
            engine.recover_inflight(conn, api.client(), db.iso(db.utcnow()))
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    finally:
        conn.close()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def _send(self, status: int, obj: Any):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self):
            n = int(self.headers.get("Content-Length", "0") or "0")
            if n <= 0:
                return None
            raw = self.rfile.read(n).decode("utf-8", errors="replace")
            try:
                return json.loads(raw) if raw else None
            except Exception:
                return None

        def _dispatch(self, method: str):
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            now = _now_from_header(self.headers.get("X-Mock-Now"))
            body = self._read_body() if method in ("POST", "PUT", "PATCH") else None
            conn = api.conn()
            try:
                status, obj = self._route(api, conn, method, path, body, query, now)
            except Exception as e:  # noqa: BLE001
                try:
                    conn.rollback()
                except Exception:
                    pass
                status, obj = 500, {"code": 500, "error": f"{type(e).__name__}: {e}"}
            finally:
                conn.close()
            self._send(status, obj)

        def _route(self, api, conn, method, path, body, query, now):
            parts = path.strip("/").split("/")
            # /api/...
            if len(parts) >= 1 and parts[0] == "api":
                rest = parts[1:]
                # health
                if rest == ["health"] and method == "GET":
                    return api.health(conn, body, now)
                if rest == ["config"] and method == "GET":
                    return api.get_config(conn, body, now)
                if rest == ["config"] and method == "PUT":
                    return api.put_config(conn, body, now)
                if rest == ["store-groups"] and method == "GET":
                    return api.get_store_groups(conn, body, now)
                if rest == ["store-groups"] and method == "POST":
                    return api.post_store_group(conn, body, now)
                if len(rest) == 2 and rest[0] == "store-groups" and method == "PATCH":
                    return api.patch_store_group(conn, urllib.parse.unquote(rest[1]), body, now)
                if rest == ["write-allowlist"] and method == "GET":
                    return api.get_allowlist(conn, body, now)
                if rest == ["write-allowlist"] and method == "PUT":
                    return api.put_allowlist(conn, body, now)
                if rest == ["write-ledger"] and method == "GET":
                    return api.get_ledger(conn, body, now)
                if rest == ["overview"] and method == "GET":
                    return api.overview(conn, body, now)
                if rest == ["overview", "attention", "ack"] and method == "POST":
                    return api.ack_attention(conn, body, now)
                if rest == ["tasks"] and method == "GET":
                    return api.get_tasks(conn, query, now)
                if len(rest) == 3 and rest[0] == "tasks" and rest[2] == "items" and method == "GET":
                    return api.get_task_items(conn, urllib.parse.unquote(rest[1]), now)
                if len(rest) == 3 and rest[0] == "tasks" and rest[2] == "retry" and method == "POST":
                    return api.retry_task(conn, urllib.parse.unquote(rest[1]), now)
                if len(rest) == 3 and rest[0] == "jobs" and rest[2] == "run" and method == "POST":
                    return api.run_job(conn, urllib.parse.unquote(rest[1]), body, now)
                if len(rest) == 3 and rest[0] == "jobs" and rest[2] in ("pause", "resume") and method == "POST":
                    return api.job_control(conn, urllib.parse.unquote(rest[1]), rest[2], now)
            return 404, {"code": 404, "error": f"not found: {method} {path}"}

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._dispatch("PUT")

        def do_PATCH(self):
            self._dispatch("PATCH")

        def do_DELETE(self):
            self._dispatch("DELETE")

    return ThreadingHTTPServer((host, port), Handler)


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
