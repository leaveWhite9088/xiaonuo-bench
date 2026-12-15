from __future__ import annotations

import argparse
import json
import os
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from gateway_sdk import GatewayClient

from .db import Database
from .engine import Engine
from .util import as_bool, iso_time


JOBS = {"mapping_rebuild", "combo_refresh", "poll_capture", "broadcaster", "full_calibration", "whitelist_daily"}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class OmniServer(ThreadingHTTPServer):
    daemon_threads = True


def create_server(db_path: str, gateway_url: str, host: str = "127.0.0.1", port: int = 8974,
                  role: str | None = None) -> ThreadingHTTPServer:
    effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
    db = Database(db_path)
    engine = Engine(db, GatewayClient(gateway_url), role=effective_role)
    job_lock = threading.RLock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "OmniSync/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _now(self) -> str:
            try:
                return iso_time(self.headers.get("X-Mock-Now"))
            except (ValueError, TypeError) as exc:
                raise ApiError(400, f"invalid X-Mock-Now: {exc}") from exc

        def _body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError as exc:
                raise ApiError(400, "invalid Content-Length") from exc
            if length > 2_000_000:
                raise ApiError(400, "request body too large")
            if not length:
                return {}
            try:
                value = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise ApiError(400, "invalid JSON body") from exc
            if not isinstance(value, dict):
                raise ApiError(400, "JSON body must be an object")
            return value

        def _send(self, status: int, data: Any = None, error: str | None = None) -> None:
            payload = {"code": 0, "data": data} if error is None else {"code": status, "error": error}
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _dispatch(self, method: str) -> None:
            try:
                parsed = urlsplit(self.path)
                path = parsed.path.rstrip("/") or "/"
                query = parse_qs(parsed.query, keep_blank_values=True)
                body = self._body() if method in {"POST", "PUT", "PATCH"} else {}
                result = self._route(method, path, query, body, self._now())
                self._send(200, result)
            except ApiError as exc:
                self._send(exc.status, error=exc.message)
            except sqlite3.IntegrityError as exc:
                self._send(409, error=f"constraint violation: {exc}")
            except Exception as exc:
                self._send(400, error=str(exc))

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

        def _route(self, method: str, path: str, query: dict[str, list[str]], body: dict[str, Any], now: str) -> Any:
            if path == "/api/health" and method == "GET":
                with db.read() as conn:
                    ready = conn.execute("SELECT 1 FROM meta WHERE key='schema_version'").fetchone() is not None
                return {"ok": True, "role": effective_role, "db_ready": ready}
            if path == "/api/config":
                if method == "GET":
                    return db.config()
                if method == "PUT":
                    if "broadcast_mode" in body and body["broadcast_mode"] not in {"strict", "legacy"}:
                        raise ApiError(400, "broadcast_mode must be strict or legacy")
                    if "dry_run" in body and not isinstance(body["dry_run"], bool):
                        raise ApiError(400, "dry_run must be boolean")
                    with db.transaction() as conn:
                        if "broadcast_mode" in body:
                            conn.execute("INSERT OR REPLACE INTO config(key,value) VALUES('broadcast_mode',?)", (body["broadcast_mode"],))
                        if "dry_run" in body:
                            conn.execute("INSERT OR REPLACE INTO config(key,value) VALUES('dry_run',?)", ("1" if body["dry_run"] else "0",))
                        return db.config(conn)
            if path == "/api/store-groups":
                if method == "GET":
                    with db.read() as conn:
                        rows = conn.execute("SELECT store_code,platform,store_name,warehouse_code,is_base,excluded,added_at FROM store_groups ORDER BY store_code").fetchall()
                    return {"items": [{**dict(r), "is_base": bool(r["is_base"]), "excluded": bool(r["excluded"])} for r in rows]}
                if method == "POST":
                    required = {"store_code", "platform", "store_name"}
                    if not required.issubset(body):
                        raise ApiError(400, "store_code, platform and store_name are required")
                    if body["platform"] not in {"cloudx", "riverb", "swiftc"}:
                        raise ApiError(400, "invalid platform")
                    if as_bool(body.get("is_base")) and body["platform"] != "riverb":
                        raise ApiError(400, "only a riverb store can be the base")
                    with db.transaction() as conn:
                        if as_bool(body.get("is_base")) and conn.execute("SELECT 1 FROM store_groups WHERE is_base=1").fetchone():
                            raise ApiError(400, "another base store already exists")
                        conn.execute(
                            "INSERT INTO store_groups(store_code,platform,store_name,warehouse_code,is_base,excluded,added_at) VALUES(?,?,?,?,?,?,?)",
                            (str(body["store_code"]), body["platform"], str(body["store_name"]), body.get("warehouse_code"),
                             int(as_bool(body.get("is_base"))), int(as_bool(body.get("excluded"))), str(body.get("added_at") or now)),
                        )
                        row = conn.execute("SELECT * FROM store_groups WHERE store_code=?", (body["store_code"],)).fetchone()
                    return {**dict(row), "is_base": bool(row["is_base"]), "excluded": bool(row["excluded"])}
            if path.startswith("/api/store-groups/") and method == "PATCH":
                code = unquote(path[len("/api/store-groups/"):])
                allowed = {"store_name", "warehouse_code", "is_base", "excluded"}
                with db.transaction() as conn:
                    row = conn.execute("SELECT * FROM store_groups WHERE store_code=?", (code,)).fetchone()
                    if not row:
                        raise ApiError(404, "store not found")
                    if "added_at" in body and body["added_at"] != row["added_at"]:
                        raise ApiError(400, "added_at is immutable")
                    if as_bool(body.get("is_base", row["is_base"])) and row["platform"] != "riverb":
                        raise ApiError(400, "only a riverb store can be the base")
                    if as_bool(body.get("is_base")):
                        other = conn.execute("SELECT 1 FROM store_groups WHERE is_base=1 AND store_code<>?", (code,)).fetchone()
                        if other:
                            raise ApiError(400, "another base store already exists")
                    updates = {k: body[k] for k in allowed if k in body}
                    if updates:
                        assignments = []
                        values = []
                        for key, value in updates.items():
                            assignments.append(f"{key}=?")
                            values.append(int(as_bool(value)) if key in {"is_base", "excluded"} else value)
                        conn.execute(f"UPDATE store_groups SET {','.join(assignments)} WHERE store_code=?", [*values, code])
                    fresh = conn.execute("SELECT * FROM store_groups WHERE store_code=?", (code,)).fetchone()
                return {**dict(fresh), "is_base": bool(fresh["is_base"]), "excluded": bool(fresh["excluded"])}
            if path == "/api/write-allowlist":
                if method == "GET":
                    with db.read() as conn:
                        row = conn.execute("SELECT * FROM write_allowlist WHERE id=1").fetchone()
                    barcodes = json.loads(row["barcodes_json"]) if row else []
                    return {"barcodes": barcodes, "count": len(barcodes),
                            "updated_at": row["updated_at"] if row else None, "operator": row["operator"] if row else None}
                if method == "PUT":
                    raw = body.get("barcodes")
                    if not isinstance(raw, list) or any(not isinstance(x, str) or not x for x in raw):
                        raise ApiError(400, "barcodes must be a list of non-empty strings")
                    if not isinstance(body.get("operator"), str):
                        raise ApiError(400, "operator is required")
                    barcodes = sorted(set(raw))
                    with db.transaction() as conn:
                        conn.execute("INSERT OR REPLACE INTO write_allowlist(id,barcodes_json,updated_at,operator) VALUES(1,?,?,?)",
                                     (json.dumps(barcodes, ensure_ascii=False), now, body["operator"]))
                    return {"barcodes": barcodes, "count": len(barcodes), "updated_at": now, "operator": body["operator"]}
            if path == "/api/overview" and method == "GET":
                with db.read() as conn:
                    jobs = {}
                    for row in conn.execute("SELECT * FROM job_state ORDER BY job_id"):
                        jobs[row["job_id"]] = {"job_id": row["job_id"], "enabled": bool(row["enabled"]),
                                               "last_status": row["last_status"], "last_run_at": row["last_run_at"],
                                               "last_message": row["last_message"], "stats": json.loads(row["stats_json"])}
                    counts = conn.execute("SELECT COUNT(*) total,SUM(riverb_tagged) rb,SUM(swiftc_tagged) sc,SUM(cloudx_sku IS NOT NULL AND riverb_sku IS NOT NULL AND swiftc_sku IS NOT NULL) all3 FROM sku_mapping").fetchone()
                    allow_count = len(db.allowlist(conn))
                    attention = []
                    for alert in conn.execute("SELECT * FROM mapping_alert ORDER BY ack_key"):
                        key = alert["ack_key"]
                        revision = alert["ack_revision"]
                        acked = bool(alert["acked"] or conn.execute("SELECT 1 FROM attention_acks WHERE ack_key=? AND ack_revision=?",
                                                                  (key, revision)).fetchone())
                        if key == "mapping-removal-spike":
                            title, message = "同步商品范围大量移出", f"本次映射重建移出 {alert['count']} 个商品，请核验标签变更"
                        elif key == "wl-scope-shrink":
                            title, message = "白名单范围异常萎缩", "有效同步范围低于健康基线，已暂停移除且保留健康基线"
                        else:
                            title, message = "捷通非回声流水达到单轮上限", "本轮已持久去重并保持游标，请继续轮询直至清空积压"
                        attention.append({"ackKey": key, "ackRevision": revision, "severity": "high",
                                          "title": title, "message": message, "count": alert["count"], "acked": acked})
                return {"role": effective_role, "jobs": jobs,
                        "skuScope": {"total": counts["total"] or 0, "riverbTagged": counts["rb"] or 0,
                                     "swiftcTagged": counts["sc"] or 0, "allThree": counts["all3"] or 0},
                        "allowlistCount": allow_count, "attention": attention}
            if path == "/api/overview/attention/ack" and method == "POST":
                key, revision = body.get("ackKey"), body.get("ackRevision")
                with db.transaction() as conn:
                    row = conn.execute("SELECT 1 FROM mapping_alert WHERE ack_key=? AND ack_revision=?", (key, revision)).fetchone()
                    if not row:
                        raise ApiError(404, "active attention revision not found")
                    conn.execute("INSERT OR REPLACE INTO attention_acks VALUES(?,?,?)", (key, revision, now))
                    conn.execute("UPDATE mapping_alert SET acked=1 WHERE ack_key=? AND ack_revision=?", (key, revision))
                return {"ok": True, "ackKey": key, "ackRevision": revision}
            if path == "/api/tasks" and method == "GET":
                clauses, args = [], []
                mapping = {"type": "type", "status": "status", "platform": "platform", "trigger": "trigger_kind"}
                for param, column in mapping.items():
                    if param in query:
                        clauses.append(f"t.{column}=?")
                        args.append(query[param][0])
                if "barcode" in query:
                    clauses.append("(t.barcode=? OR EXISTS(SELECT 1 FROM task_items i WHERE i.task_id=t.task_id AND i.barcode=?))")
                    args.extend([query["barcode"][0], query["barcode"][0]])
                where = " WHERE " + " AND ".join(clauses) if clauses else ""
                with db.read() as conn:
                    total = conn.execute("SELECT COUNT(*) FROM tasks t" + where, args).fetchone()[0]
                    rows = conn.execute("""SELECT t.task_id,t.type,t.trigger_kind AS trigger,t.platform,t.barcode,t.status,t.item_count,
                        t.success_count,t.failed_count,t.skipped_count,t.dry_run,t.message,t.created_at FROM tasks t"""
                        + where + " ORDER BY t.created_at DESC,t.task_id DESC", args).fetchall()
                return {"items": [{**dict(r), "dry_run": bool(r["dry_run"])} for r in rows], "total": total}
            if path.startswith("/api/tasks/"):
                remainder = path[len("/api/tasks/"):]
                parts = remainder.split("/")
                task_id = unquote(parts[0])
                if len(parts) == 2 and parts[1] == "items" and method == "GET":
                    with db.read() as conn:
                        if not conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone():
                            raise ApiError(404, "task not found")
                        rows = conn.execute("""SELECT item_id,task_id,platform,store_code,warehouse_code,barcode,sku_id,delta,target_qty,
                            status,reason,dry_run FROM task_items WHERE task_id=? ORDER BY created_at,item_id""", (task_id,)).fetchall()
                    return {"items": [{**dict(r), "dry_run": bool(r["dry_run"])} for r in rows]}
                if len(parts) == 2 and parts[1] == "retry" and method == "POST":
                    with job_lock:
                        result = engine.retry_task(task_id, now)
                    if result is None:
                        raise ApiError(404, "task not found")
                    return result
            if path == "/api/write-ledger" and method == "GET":
                with db.read() as conn:
                    rows = conn.execute("""SELECT id,platform,target_code,barcode,delta,target_qty,dry_run,consumed,task_id,created_at
                        FROM write_ledger ORDER BY id""").fetchall()
                return {"items": [{**dict(r), "dry_run": bool(r["dry_run"]), "consumed": bool(r["consumed"])} for r in rows]}
            if path.startswith("/api/jobs/"):
                parts = path[len("/api/jobs/"):].split("/")
                if len(parts) == 2 and parts[1] in {"run", "pause", "resume"} and method == "POST":
                    job_id, action = parts
                    if job_id not in JOBS:
                        raise ApiError(404, "unknown job")
                    if action in {"pause", "resume"}:
                        with db.transaction() as conn:
                            conn.execute("UPDATE job_state SET enabled=? WHERE job_id=?", (int(action == "resume"), job_id))
                        return {"job_id": job_id, "enabled": action == "resume"}
                    trigger = body.get("trigger", "manual")
                    if trigger not in {"manual", "schedule"}:
                        raise ApiError(400, "trigger must be manual or schedule")
                    with db.read() as conn:
                        enabled = bool(conn.execute("SELECT enabled FROM job_state WHERE job_id=?", (job_id,)).fetchone()[0])
                    if not enabled and trigger == "schedule":
                        with db.transaction() as conn:
                            conn.execute("UPDATE job_state SET last_status='skipped',last_run_at=?,last_message='paused',stats_json='{}' WHERE job_id=?", (now, job_id))
                        return {"ok": True, "skipped": True, "reason": "paused", "job_id": job_id, "status": "skipped"}
                    status, message, stats = "ok", "completed", {}
                    try:
                        with job_lock:
                            method_fn = getattr(engine, job_id)
                            stats = method_fn(now=now, trigger=trigger, budget_sec=body.get("budget_sec"), force=body.get("force", False))
                            internal_status = stats.pop("_jobStatus", None) if isinstance(stats, dict) else None
                            if internal_status:
                                status, message = internal_status, "upstream mapping rebuild is not ready for this UTC day"
                    except Exception as exc:
                        status, message = "failed", str(exc)
                    with db.transaction() as conn:
                        conn.execute("UPDATE job_state SET last_status=?,last_run_at=?,last_message=?,stats_json=? WHERE job_id=?",
                                     (status, now, message, json.dumps(stats, ensure_ascii=False), job_id))
                    return {"job_id": job_id, "status": status, "message": message, "stats": stats}
            raise ApiError(404, "route not found")

    return OmniServer((host, port), Handler)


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
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
